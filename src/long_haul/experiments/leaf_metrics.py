"""Pure rebuildable cohort metrics reducer over anchored ``coding-leaf-v1`` EventStore prefixes.

Replays a hash-chained :class:`EventStore` up to an optional :class:`ChainCheckpoint` anchor, validates every
``source="coding-leaf-v1"`` observation (both imported historical receipts from :mod:`.leaf_history` and live operational
signals from :mod:`..work.leaf_signals`), and produces a deterministic, stratified cohort report.

Stratification preserves exact technical identities (``model``, ``runtime``, ``vessel``, ``profile``, ``protocol``,
``task_family``) as well as historical ``stage`` and experimental ``arm`` boundaries. Offline ``E2.1-replay``
observations are accounted separately under ``replays`` and never count as independent assignments. Counterfactual
frontier savings preserve negative values and remain ``null`` whenever no versioned matched baseline is present.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..events.integrity import ChainCheckpoint, ReplayDiagnostic, ReplayError
from ..events.store import Event, EventStore
from ..models import canonical_json
from .leaf_history import (
    FAILURE_TAGS,
    SIGNAL_VERSION,
    SOURCE,
    Counterfactual,
    Digest,
    Execution,
    Historical,
    Identifier,
    NonNegative,
    Observation,
    SourceRef,
    Status,
    Tag,
    Task,
    Usage,
    Verification,
    canonical_digest,
    parse_observation,
    sha256_bytes,
)

METRICS_SCHEMA = "long-haul-leaf-cohort-metrics/v1"
METRICS_VERSION = 1
UNKNOWN_LABEL = "unknown"

_STRICT = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class _LiveUsage(BaseModel):
    """Live ``attempt_summary`` usage payload (with optional extended resource fields)."""

    model_config = _STRICT
    scope: Literal["attempt", "run_total", "unattributed"] = "attempt"
    wall_ms: NonNegative | None
    evaluated_prompt_tokens: NonNegative | None = None
    cached_prompt_tokens: NonNegative | None = None
    generation_tokens: NonNegative | None = None
    peak_vram_mib_by_device: list[NonNegative] = Field(default_factory=list)
    incremental_energy_wh: float | None = None
    min_free_vram_mib: NonNegative | None = None
    min_free_ram_mib: NonNegative | None = None
    allocation_failure: bool | None = None
    context_exhausted: bool | None = None
    usage_complete: bool | None = None


class _LiveAttempt(BaseModel):
    """Live ``attempt_summary`` observation without ``historical`` wrapper."""

    model_config = _STRICT
    signal_version: Literal[1] = SIGNAL_VERSION  # type: ignore[assignment]
    kind: Literal["attempt_summary"]
    run_id: Identifier
    attempt_id: Identifier
    contract_fingerprint: Digest
    candidate_fingerprint: Digest | None
    task: Task
    execution: Execution
    verification: Verification
    usage: _LiveUsage
    counterfactual: Counterfactual = Field(default_factory=Counterfactual)
    evidence_digest: Digest


class _PassOutcome(BaseModel):
    model_config = _STRICT
    public: Status
    independent: Status


class _FinalOutcome(BaseModel):
    model_config = _STRICT
    disposition: Literal["ACCEPTED", "REJECTED", "INCOMPLETE"]
    terminal: Literal["accepted", "handed_back"]
    failure_tags: list[Tag]
    receipt_digest: Digest


class _EscalationOutcome(BaseModel):
    model_config = _STRICT
    escalated: bool
    reason: Literal[
        "policy_refusal",
        "infrastructure",
        "verifier_unavailable",
        "stale_candidate",
        "ambiguous_edit",
        "budget_exhausted",
        "acceptance_failed",
    ] | None
    caller: Identifier | None
    eventual_outcome: Literal["pending", "not_applicable"]


class _RunUsage(BaseModel):
    model_config = _STRICT
    wall_ms: NonNegative
    attempts: int = Field(ge=0, le=2)
    generation_tokens: NonNegative | None


class _LeafOutcome(BaseModel):
    model_config = _STRICT
    signal_version: Literal[1] = SIGNAL_VERSION  # type: ignore[assignment]
    kind: Literal["leaf_outcome"]
    run_id: Identifier
    contract_fingerprint: Digest
    candidate_fingerprint: Digest | None
    first_pass: _PassOutcome
    repair: _PassOutcome | None
    final: _FinalOutcome
    escalation: _EscalationOutcome
    usage: _RunUsage
    counterfactual: Counterfactual = Field(default_factory=Counterfactual)
    evidence_digest: Digest


class _EscalationResolution(BaseModel):
    model_config = _STRICT
    signal_version: Literal[1] = SIGNAL_VERSION  # type: ignore[assignment]
    kind: Literal["escalation_resolution"]
    run_id: Identifier
    caller: Identifier
    eventual_outcome: Literal["frontier_accepted", "frontier_rejected", "abandoned"]
    frontier_tokens: NonNegative | None
    frontier_usd: float | None
    counterfactual: Counterfactual = Field(default_factory=Counterfactual)
    evidence_digest: Digest


ParsedRecord = Observation | _LiveAttempt | _LeafOutcome | _EscalationResolution


@dataclass(frozen=True, order=True)
class CohortKey:
    """Exact stratified cohort identity preserving model/runtime/vessel/profile/protocol/task_family and stage/arm."""

    stage: str
    arm: str
    model: str
    runtime: str
    vessel: str
    profile: str
    protocol: str
    task_family: str

    @classmethod
    def from_parts(
        cls,
        execution: Execution,
        task: Task,
        historical: Historical | None,
    ) -> CohortKey:
        return cls(
            stage=historical.stage if historical is not None else "live",
            arm=historical.arm if historical is not None else "default",
            model=execution.model_digest or UNKNOWN_LABEL,
            runtime=execution.runtime_digest or UNKNOWN_LABEL,
            vessel=execution.vessel_snapshot or UNKNOWN_LABEL,
            profile=execution.profile,
            protocol=execution.protocol_digest or UNKNOWN_LABEL,
            task_family=task.family,
        )

    def technical_stratum(self) -> dict[str, str]:
        return {
            "model": self.model,
            "runtime": self.runtime,
            "vessel": self.vessel,
            "profile": self.profile,
            "protocol": self.protocol,
            "task_family": self.task_family,
        }

    def as_dict(self) -> dict[str, str]:
        return {
            "stage": self.stage,
            "arm": self.arm,
            "model": self.model,
            "runtime": self.runtime,
            "vessel": self.vessel,
            "profile": self.profile,
            "protocol": self.protocol,
            "task_family": self.task_family,
        }

    @property
    def cohort_id(self) -> str:
        return canonical_digest(self.as_dict())


@dataclass
class AttemptRecord:
    run_id: str
    attempt_id: str
    pass_num: Literal[1, 2]
    contract_fingerprint: str
    candidate_fingerprint: str | None
    task: Task
    execution: Execution
    verification: Verification
    usage: Usage
    counterfactual: Counterfactual
    evidence_digest: str
    historical: Historical | None

    @property
    def is_replay(self) -> bool:
        return self.historical is not None and not self.historical.counts_as_assignment


@dataclass
class RunRecord:
    """Complete reconciled record of one assigned coding-leaf run."""

    run_id: str
    key: CohortKey
    contract_fingerprint: str
    attempts: dict[int, AttemptRecord] = field(default_factory=dict)
    outcome: _LeafOutcome | None = None
    resolution: _EscalationResolution | None = None

    @property
    def first_attempt(self) -> AttemptRecord | None:
        return self.attempts.get(1)

    @property
    def repair_attempt(self) -> AttemptRecord | None:
        return self.attempts.get(2)

    @property
    def terminal_attempt(self) -> AttemptRecord | None:
        if 2 in self.attempts:
            return self.attempts[2]
        return self.attempts.get(1)

    @property
    def model_id(self) -> str | None:
        term = self.terminal_attempt
        if term is not None and term.historical is not None:
            return term.historical.model_id
        return None

    @property
    def fixture(self) -> str | None:
        term = self.terminal_attempt
        if term is not None and term.historical is not None:
            return term.historical.fixture
        return None

    @property
    def source_refs(self) -> list[SourceRef]:
        refs: dict[tuple[str, str, str], SourceRef] = {}
        for att in self.attempts.values():
            if att.historical is not None:
                for ref in att.historical.sources:
                    refs[(ref.role, ref.name, ref.sha256)] = ref
            else:
                ref = SourceRef(role="attempt-evidence", name=att.attempt_id, sha256=att.evidence_digest)
                refs[(ref.role, ref.name, ref.sha256)] = ref
        if self.outcome is not None:
            ref = SourceRef(role="outcome-evidence", name=self.run_id, sha256=self.outcome.evidence_digest)
            refs[(ref.role, ref.name, ref.sha256)] = ref
        if self.resolution is not None:
            ref = SourceRef(role="resolution-evidence", name=self.run_id, sha256=self.resolution.evidence_digest)
            refs[(ref.role, ref.name, ref.sha256)] = ref
        return [refs[k] for k in sorted(refs)]

    @property
    def first_public(self) -> Status:
        if self.first_attempt is not None:
            return self.first_attempt.verification.public
        if self.outcome is not None:
            return self.outcome.first_pass.public
        return "NOT_RUN"

    @property
    def first_independent(self) -> Status:
        if self.first_attempt is not None:
            return self.first_attempt.verification.independent
        if self.outcome is not None:
            return self.outcome.first_pass.independent
        return "NOT_RUN"

    @property
    def final_public(self) -> Status:
        if self.terminal_attempt is not None:
            return self.terminal_attempt.verification.public
        if self.outcome is not None:
            return (self.outcome.repair or self.outcome.first_pass).public
        return "NOT_RUN"

    @property
    def final_independent(self) -> Status:
        if self.terminal_attempt is not None:
            return self.terminal_attempt.verification.independent
        if self.outcome is not None:
            return (self.outcome.repair or self.outcome.first_pass).independent
        return "NOT_RUN"

    @property
    def accepted(self) -> bool:
        if self.outcome is not None:
            return self.outcome.final.terminal == "accepted"
        term = self.terminal_attempt
        if term is None or term.verification.escalated:
            return False
        if term.historical is not None and term.historical.outcome != "settled":
            return False
        return term.verification.independent == "PASS" and term.verification.public in {"PASS", "SKIPPED"}

    @property
    def disposition(self) -> Literal["ACCEPTED", "REJECTED", "INCOMPLETE"]:
        if self.outcome is not None:
            return self.outcome.final.disposition
        if self.accepted:
            return "ACCEPTED"
        term = self.terminal_attempt
        if term is None:
            return "INCOMPLETE"
        if term.historical is not None and term.historical.outcome in {"stalled", "capped"}:
            return "INCOMPLETE"
        if term.verification.independent in {"NOT_RUN", "UNKNOWN"}:
            return "INCOMPLETE"
        return "REJECTED"

    @property
    def escalated(self) -> bool:
        if self.outcome is not None:
            return self.outcome.escalation.escalated
        return any(a.verification.escalated for a in self.attempts.values())

    @property
    def escalation_reason(self) -> str | None:
        if self.outcome is not None:
            return self.outcome.escalation.reason
        return "acceptance_failed" if self.escalated else None

    @property
    def terminal_failure_tags(self) -> list[Tag]:
        if self.outcome is not None:
            return list(self.outcome.final.failure_tags)
        term = self.terminal_attempt
        return list(term.verification.failure_tags) if term is not None else []

    @property
    def counterfactual(self) -> Counterfactual:
        if self.resolution is not None and self.resolution.counterfactual.baseline_digest is not None:
            return self.resolution.counterfactual
        if self.outcome is not None and self.outcome.counterfactual.baseline_digest is not None:
            return self.outcome.counterfactual
        if self.resolution is not None:
            return self.resolution.counterfactual
        if self.outcome is not None:
            return self.outcome.counterfactual
        term = self.terminal_attempt
        return term.counterfactual if term is not None else Counterfactual()

    @property
    def wall_ms(self) -> int | None:
        if self.outcome is not None:
            return self.outcome.usage.wall_ms
        term = self.terminal_attempt
        if term is not None and term.usage.scope == "run_total":
            return term.usage.wall_ms
        values = [a.usage.wall_ms for a in self.attempts.values() if a.usage.scope == "attempt" and a.usage.wall_ms is not None]
        if values:
            return sum(values)
        return term.usage.wall_ms if term is not None else None

    def _sum_usage_int(self, attr: str) -> int | None:
        if attr == "generation_tokens" and self.outcome is not None and self.outcome.usage.generation_tokens is not None:
            return self.outcome.usage.generation_tokens
        term = self.terminal_attempt
        if term is not None and term.usage.scope == "run_total":
            return getattr(term.usage, attr)
        atts = [a for a in self.attempts.values() if a.usage.scope == "attempt"]
        if not atts:
            return getattr(term.usage, attr) if term is not None else None
        vals = [getattr(a.usage, attr) for a in atts]
        if any(v is None for v in vals):
            return None
        return sum(v for v in vals if v is not None)

    @property
    def evaluated_prompt_tokens(self) -> int | None:
        return self._sum_usage_int("evaluated_prompt_tokens")

    @property
    def cached_prompt_tokens(self) -> int | None:
        return self._sum_usage_int("cached_prompt_tokens")

    @property
    def generation_tokens(self) -> int | None:
        return self._sum_usage_int("generation_tokens")

    @property
    def incremental_energy_wh(self) -> float | None:
        term = self.terminal_attempt
        if term is not None and term.usage.scope == "run_total":
            return term.usage.incremental_energy_wh
        vals = [a.usage.incremental_energy_wh for a in self.attempts.values() if a.usage.incremental_energy_wh is not None]
        return round(sum(vals), 6) if vals else None

    @property
    def context_exhausted(self) -> bool | None:
        flags = [a.usage.context_exhausted for a in self.attempts.values() if a.usage.context_exhausted is not None]
        if not flags:
            return None
        return any(flags)

    @property
    def allocation_failure(self) -> bool | None:
        flags = [a.usage.allocation_failure for a in self.attempts.values() if a.usage.allocation_failure is not None]
        if not flags:
            return None
        return any(flags)

    @property
    def min_free_vram_mib(self) -> int | None:
        vals = [a.usage.min_free_vram_mib for a in self.attempts.values() if a.usage.min_free_vram_mib is not None]
        return min(vals) if vals else None

    @property
    def min_free_ram_mib(self) -> int | None:
        vals = [a.usage.min_free_ram_mib for a in self.attempts.values() if a.usage.min_free_ram_mib is not None]
        return min(vals) if vals else None

    @property
    def peak_vram_mib_by_device(self) -> list[int]:
        vectors = [a.usage.peak_vram_mib_by_device for a in self.attempts.values() if a.usage.peak_vram_mib_by_device]
        if not vectors:
            return []
        width = max(len(v) for v in vectors)
        return [max(v[i] for v in vectors if i < len(v)) for i in range(width)]

    @property
    def usage_complete(self) -> bool:
        for att in self.attempts.values():
            if att.usage.usage_complete is False:
                return False
        return True


@dataclass(frozen=True)
class ReplayedDataset:
    """Validated ``coding-leaf-v1`` records from an anchored EventStore prefix."""

    cutoff: dict[str, Any]
    runs: tuple[RunRecord, ...]
    replays: tuple[AttemptRecord, ...]


def _parse_record(payload: Any) -> ParsedRecord:
    if not isinstance(payload, dict) or payload.get("signal_version") != SIGNAL_VERSION:
        raise ValueError("unsupported coding-leaf signal_version")
    for key, val in _walk_floats(payload):
        if not math.isfinite(val):
            raise ValueError(f"non-finite float at {key}")
    kind = payload.get("kind")
    if "historical" in payload or kind == "replay_observation":
        return parse_observation(payload)
    if kind == "attempt_summary":
        rec = _LiveAttempt.model_validate(payload)
        if rec.attempt_id != f"{rec.run_id}-{rec.verification.pass_}":
            raise ValueError("attempt_id must be <run_id>-<pass>")
        return rec
    if kind == "leaf_outcome":
        out = _LeafOutcome.model_validate(payload)
        if (out.final.disposition == "ACCEPTED") != (out.final.terminal == "accepted"):
            raise ValueError("only ACCEPTED disposition is accepted terminal")
        if out.escalation.escalated == (out.final.terminal == "accepted"):
            raise ValueError("accepted leaves are not escalated; handed-back leaves are")
        return out
    if kind == "escalation_resolution":
        return _EscalationResolution.model_validate(payload)
    raise ValueError(f"unknown coding-leaf observation kind: {kind!r}")


def _walk_floats(value: Any, path: str = "payload") -> Iterable[tuple[str, float]]:
    if isinstance(value, float):
        yield path, value
    elif isinstance(value, dict):
        for k, item in value.items():
            yield from _walk_floats(item, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            yield from _walk_floats(item, f"{path}[{idx}]")


def _to_attempt_record(rec: Observation | _LiveAttempt) -> AttemptRecord:
    if isinstance(rec, Observation):
        return AttemptRecord(
            run_id=rec.run_id,
            attempt_id=rec.attempt_id,
            pass_num=rec.verification.pass_,
            contract_fingerprint=rec.contract_fingerprint,
            candidate_fingerprint=rec.candidate_fingerprint,
            task=rec.task,
            execution=rec.execution,
            verification=rec.verification,
            usage=rec.usage,
            counterfactual=rec.counterfactual,
            evidence_digest=rec.evidence_digest,
            historical=rec.historical,
        )
    usage = Usage(**rec.usage.model_dump())
    return AttemptRecord(
        run_id=rec.run_id,
        attempt_id=rec.attempt_id,
        pass_num=rec.verification.pass_,
        contract_fingerprint=rec.contract_fingerprint,
        candidate_fingerprint=rec.candidate_fingerprint,
        task=rec.task,
        execution=rec.execution,
        verification=rec.verification,
        usage=usage,
        counterfactual=rec.counterfactual,
        evidence_digest=rec.evidence_digest,
        historical=None,
    )


def replay_dataset(
    store: EventStore,
    *,
    anchor: ChainCheckpoint | None = None,
) -> ReplayedDataset:
    """Replay and reconcile an anchored ``EventStore`` prefix into validated runs and separated replays."""
    effective_anchor = anchor
    if effective_anchor is None and store.anchor_sink is not None:
        effective_anchor = store.anchor_sink.latest()

    if not store.path.exists():
        if effective_anchor is not None and effective_anchor.seq > 0:
            raise ReplayError(ReplayDiagnostic(str(store.path), 0, 0, "log missing while anchor requires records"))
        cutoff = {
            "log_id": effective_anchor.log_id if effective_anchor else None,
            "seq": 0,
            "head_hash": effective_anchor.head_hash if effective_anchor else None,
            "integrity_status": "verified_against_anchor" if effective_anchor else "empty",
        }
        return ReplayedDataset(cutoff=cutoff, runs=(), replays=())

    result = store.read_replay(strict=True, anchor=effective_anchor)
    if result.quarantined:
        q = result.quarantined[0]
        raise ReplayError(ReplayDiagnostic(str(store.path), q.line, q.offset, q.reason))
    if effective_anchor is not None and result.integrity_status != "verified_against_anchor":
        raise ReplayError(
            ReplayDiagnostic(str(store.path), 0, 0, f"expected anchored replay, got {result.integrity_status}")
        )
    if result.events and result.integrity_status not in {"verified_against_anchor", "locally_consistent_unanchored"}:
        raise ReplayError(
            ReplayDiagnostic(str(store.path), 0, 0, f"hash-chained log required, got {result.integrity_status}")
        )

    events = result.events
    if effective_anchor is not None:
        events = [e for e in events if (e.seq or 0) <= effective_anchor.seq]
        cutoff = {
            "log_id": effective_anchor.log_id,
            "seq": effective_anchor.seq,
            "head_hash": effective_anchor.head_hash,
            "integrity_status": "verified_against_anchor",
        }
    else:
        cp = result.checkpoint
        cutoff = {
            "log_id": cp.log_id if cp else None,
            "seq": cp.seq if cp else 0,
            "head_hash": cp.head_hash if cp else None,
            "integrity_status": result.integrity_status,
        }

    return assemble_dataset(events, cutoff=cutoff, store_path=str(store.path))


def assemble_dataset(
    events: Iterable[Event],
    *,
    cutoff: dict[str, Any] | None = None,
    store_path: str = "<memory>",
) -> ReplayedDataset:
    """Validate and reconcile ordered ``Event`` records into assigned runs and non-assignment replays."""
    runs: dict[str, RunRecord] = {}
    replays: list[AttemptRecord] = []
    seen_replays: set[str] = set()

    for event in events:
        if event.event_type != "observation" or event.source != SOURCE:
            continue
        try:
            parsed = _parse_record(event.payload)
        except (ValidationError, ValueError) as exc:
            raise ReplayError(
                ReplayDiagnostic(store_path, event.seq or 0, 0, f"invalid coding-leaf-v1 observation: {exc}", event.id)
            ) from exc

        if isinstance(parsed, (Observation, _LiveAttempt)):
            att = _to_attempt_record(parsed)
            if att.is_replay:
                assert att.historical is not None and att.historical.replay_of_run_id is not None
                if att.attempt_id in seen_replays:
                    raise ReplayError(
                        ReplayDiagnostic(store_path, event.seq or 0, 0, f"duplicate replay {att.attempt_id}", event.id)
                    )
                if att.historical.replay_of_run_id not in runs:
                    raise ReplayError(
                        ReplayDiagnostic(
                            store_path,
                            event.seq or 0,
                            0,
                            f"replay of unknown assignment {att.historical.replay_of_run_id}",
                            event.id,
                        )
                    )
                seen_replays.add(att.attempt_id)
                replays.append(att)
                continue

            key = CohortKey.from_parts(att.execution, att.task, att.historical)
            run = runs.get(att.run_id)
            if run is None:
                if att.pass_num == 2:
                    raise ReplayError(
                        ReplayDiagnostic(
                            store_path, event.seq or 0, 0, f"repair without first pass for {att.run_id}", event.id
                        )
                    )
                run = RunRecord(run_id=att.run_id, key=key, contract_fingerprint=att.contract_fingerprint)
                runs[att.run_id] = run
            else:
                if run.outcome is not None:
                    raise ReplayError(
                        ReplayDiagnostic(
                            store_path, event.seq or 0, 0, f"attempt after leaf_outcome for {att.run_id}", event.id
                        )
                    )
                if att.pass_num in run.attempts:
                    raise ReplayError(
                        ReplayDiagnostic(
                            store_path, event.seq or 0, 0, f"duplicate attempt {att.attempt_id}", event.id
                        )
                    )
                if run.contract_fingerprint != att.contract_fingerprint:
                    raise ReplayError(
                        ReplayDiagnostic(
                            store_path, event.seq or 0, 0, f"contract changed within {att.run_id}", event.id
                        )
                    )
                if run.key != key:
                    raise ReplayError(
                        ReplayDiagnostic(
                            store_path, event.seq or 0, 0, f"cohort identity changed within {att.run_id}", event.id
                        )
                    )
            run.attempts[att.pass_num] = att

        elif isinstance(parsed, _LeafOutcome):
            run = runs.get(parsed.run_id)
            if run is None:
                if parsed.usage.attempts != 0 or not parsed.escalation.escalated:
                    raise ReplayError(
                        ReplayDiagnostic(
                            store_path,
                            event.seq or 0,
                            0,
                            f"leaf_outcome for {parsed.run_id} lacks recorded attempts",
                            event.id,
                        )
                    )
                unknown_key = CohortKey(
                    stage="live",
                    arm="default",
                    model=UNKNOWN_LABEL,
                    runtime=UNKNOWN_LABEL,
                    vessel=UNKNOWN_LABEL,
                    profile=UNKNOWN_LABEL,
                    protocol=UNKNOWN_LABEL,
                    task_family=UNKNOWN_LABEL,
                )
                run = RunRecord(run_id=parsed.run_id, key=unknown_key, contract_fingerprint=parsed.contract_fingerprint)
                runs[parsed.run_id] = run
            if run.outcome is not None:
                raise ReplayError(
                    ReplayDiagnostic(store_path, event.seq or 0, 0, f"duplicate leaf_outcome {parsed.run_id}", event.id)
                )
            if run.contract_fingerprint != parsed.contract_fingerprint:
                raise ReplayError(
                    ReplayDiagnostic(store_path, event.seq or 0, 0, f"contract mismatch on {parsed.run_id}", event.id)
                )
            if len(run.attempts) != parsed.usage.attempts:
                raise ReplayError(
                    ReplayDiagnostic(
                        store_path, event.seq or 0, 0, f"attempt count mismatch on {parsed.run_id}", event.id
                    )
                )
            run.outcome = parsed

        elif isinstance(parsed, _EscalationResolution):
            run = runs.get(parsed.run_id)
            if run is None or run.outcome is None or not run.outcome.escalation.escalated:
                raise ReplayError(
                    ReplayDiagnostic(
                        store_path,
                        event.seq or 0,
                        0,
                        f"resolution requires an escalated leaf_outcome for {parsed.run_id}",
                        event.id,
                    )
                )
            if run.resolution is not None:
                raise ReplayError(
                    ReplayDiagnostic(store_path, event.seq or 0, 0, f"duplicate resolution {parsed.run_id}", event.id)
                )
            if run.outcome.escalation.caller != parsed.caller:
                raise ReplayError(
                    ReplayDiagnostic(store_path, event.seq or 0, 0, f"caller mismatch on {parsed.run_id}", event.id)
                )
            run.resolution = parsed

    ordered_runs = tuple(runs[rid] for rid in sorted(runs))
    ordered_replays = tuple(sorted(replays, key=lambda r: r.attempt_id))
    effective_cutoff = cutoff or {
        "log_id": None,
        "seq": 0,
        "head_hash": None,
        "integrity_status": "in_memory",
    }
    return ReplayedDataset(cutoff=effective_cutoff, runs=ordered_runs, replays=ordered_replays)


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return round(numerator / denominator, 6)


def _sum_optional_ints(values: Sequence[int | None]) -> int | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def summarize_runs(runs: Sequence[RunRecord]) -> dict[str, Any]:
    """Compute complete attempt, outcome, stop-rule, failure, usage, and counterfactual accounting."""
    ordered = sorted(runs, key=lambda r: r.run_id)
    all_attempts = [att for run in ordered for _, att in sorted(run.attempts.items())]
    n_runs = len(ordered)

    # First-pass accounting
    first_submitted = sum(
        1
        for r in ordered
        if r.first_public not in {"SKIPPED", "NOT_RUN"} or (r.first_attempt is not None and r.first_attempt.candidate_fingerprint is not None)
    )
    first_pub_pass = sum(1 for r in ordered if r.first_public == "PASS")
    first_ind_pass = sum(1 for r in ordered if r.first_independent == "PASS")
    first_both_pass = sum(
        1 for r in ordered if r.first_independent == "PASS" and r.first_public in {"PASS", "SKIPPED"}
    )

    # Repair accounting
    repaired_runs = [r for r in ordered if r.repair_attempt is not None or (r.outcome is not None and r.outcome.repair is not None)]
    repair_pub_pass = sum(
        1
        for r in repaired_runs
        if (r.repair_attempt.verification.public if r.repair_attempt is not None else r.outcome.repair.public) == "PASS"  # type: ignore[union-attr]
    )
    repair_ind_pass = sum(
        1
        for r in repaired_runs
        if (r.repair_attempt.verification.independent if r.repair_attempt is not None else r.outcome.repair.independent) == "PASS"  # type: ignore[union-attr]
    )
    rescued = sum(1 for r in repaired_runs if r.first_independent != "PASS" and r.accepted)
    regressed = sum(1 for r in repaired_runs if r.first_independent == "PASS" and not r.accepted)

    # Final accounting
    accepted_runs = sum(1 for r in ordered if r.accepted)
    dispositions = Counter(r.disposition for r in ordered)
    final_pub_pass = sum(1 for r in ordered if r.final_public == "PASS")
    final_ind_pass = sum(1 for r in ordered if r.final_independent == "PASS")
    no_submission_runs = sum(
        1 for r in ordered if r.final_public in {"SKIPPED", "NOT_RUN"} and r.final_independent == "NOT_RUN"
    )

    # Public-green, independent-red accounting
    pg_ir_attempts = [a for a in all_attempts if a.verification.public == "PASS" and a.verification.independent == "FAIL"]
    pg_ir_terminal_runs = [r for r in ordered if r.final_public == "PASS" and r.final_independent == "FAIL"]
    pg_ir_first_runs = [r for r in ordered if r.first_public == "PASS" and r.first_independent == "FAIL"]
    pg_ir_tags = Counter(t for r in pg_ir_terminal_runs for t in r.terminal_failure_tags)

    # Stop-rule waste & triggers across assigned attempts
    shadow_triggered = [a for a in all_attempts if a.verification.stop_mode == "shadow" and a.verification.triggered]
    enabled_triggered = [a for a in all_attempts if a.verification.stop_mode == "enabled" and a.verification.triggered]
    any_triggered = [a for a in all_attempts if a.verification.triggered]
    stop_modes = Counter(
        (r.terminal_attempt.verification.stop_mode if r.terminal_attempt is not None else "off") for r in ordered
    )
    dup_green = _sum_optional_ints([a.verification.duplicate_green_checks for a in all_attempts])

    # Escalation accounting
    escalated_runs = [r for r in ordered if r.escalated]
    esc_reasons = Counter(r.escalation_reason for r in escalated_runs if r.escalation_reason is not None)
    esc_resolutions = Counter(r.resolution.eventual_outcome for r in ordered if r.resolution is not None)

    # Failure tags (validate against FAILURE_TAGS taxonomy)
    attempt_tags = Counter(tag for a in all_attempts for tag in a.verification.failure_tags if tag in FAILURE_TAGS)
    terminal_tags = Counter(tag for r in ordered for tag in r.terminal_failure_tags if tag in FAILURE_TAGS)

    # Usage & resource accounting
    wall_values = [r.wall_ms for r in ordered if r.wall_ms is not None]
    total_wall_ms = sum(wall_values) if wall_values else 0
    eval_tok = _sum_optional_ints([r.evaluated_prompt_tokens for r in ordered])
    cache_tok = _sum_optional_ints([r.cached_prompt_tokens for r in ordered])
    gen_tok = _sum_optional_ints([r.generation_tokens for r in ordered])
    energy_vals = [r.incremental_energy_wh for r in ordered if r.incremental_energy_wh is not None]
    free_vram_vals = [r.min_free_vram_mib for r in ordered if r.min_free_vram_mib is not None]
    free_ram_vals = [r.min_free_ram_mib for r in ordered if r.min_free_ram_mib is not None]
    ctx_known = [r for r in ordered if r.context_exhausted is not None]
    ctx_exhausted = sum(1 for r in ctx_known if r.context_exhausted)
    alloc_known = [r for r in ordered if r.allocation_failure is not None]
    alloc_failed = sum(1 for r in alloc_known if r.allocation_failure)
    peak_vectors = [r.peak_vram_mib_by_device for r in ordered if r.peak_vram_mib_by_device]
    peak_by_device = (
        [max(v[i] for v in peak_vectors if i < len(v)) for i in range(max(len(v) for v in peak_vectors))]
        if peak_vectors
        else []
    )

    wall_per_accepted = round(total_wall_ms / accepted_runs, 3) if accepted_runs > 0 else None
    eval_plus_gen = (
        (eval_tok or 0) + (gen_tok or 0)
        if (eval_tok is not None or gen_tok is not None)
        else None
    )
    tokens_per_accepted = (
        round(eval_plus_gen / accepted_runs, 3)
        if (accepted_runs > 0 and eval_plus_gen is not None)
        else None
    )

    # Counterfactual frontier savings (preserve negative savings; null when baseline absent)
    cfs = [r.counterfactual for r in ordered]
    with_baseline = [c for c in cfs if c.baseline_digest is not None]
    tok_saved_vals = [c.frontier_tokens_saved for c in with_baseline if c.frontier_tokens_saved is not None]
    usd_saved_vals = [c.frontier_usd_saved for c in with_baseline if c.frontier_usd_saved is not None]
    known_cf_runs = sum(
        1 for c in with_baseline if c.frontier_tokens_saved is not None or c.frontier_usd_saved is not None
    )
    neg_cf_runs = sum(
        1
        for c in with_baseline
        if (c.frontier_tokens_saved is not None and c.frontier_tokens_saved < 0)
        or (c.frontier_usd_saved is not None and c.frontier_usd_saved < 0)
    )

    model_ids = sorted({r.model_id for r in ordered if r.model_id is not None})
    fixtures = sorted({r.fixture for r in ordered if r.fixture is not None})

    return {
        "assignments": {
            "runs": n_runs,
            "attempts": len(all_attempts),
            "no_submission_runs": no_submission_runs,
            "run_ids": [r.run_id for r in ordered],
            "model_ids": model_ids,
            "fixtures": fixtures,
        },
        "first_pass": {
            "assignments": n_runs,
            "submitted": first_submitted,
            "public_pass": first_pub_pass,
            "independent_pass": first_ind_pass,
            "accepted": first_both_pass,
            "independent_pass_rate": _rate(first_ind_pass, n_runs),
        },
        "repair": {
            "attempts": len(repaired_runs),
            "public_pass": repair_pub_pass,
            "independent_pass": repair_ind_pass,
            "rescued": rescued,
            "regressed": regressed,
        },
        "final": {
            "public_pass": final_pub_pass,
            "independent_pass": final_ind_pass,
            "accepted": accepted_runs,
            "handed_back": len(escalated_runs),
            "acceptance_rate": _rate(accepted_runs, n_runs),
            "dispositions": {
                "ACCEPTED": dispositions.get("ACCEPTED", 0),
                "REJECTED": dispositions.get("REJECTED", 0),
                "INCOMPLETE": dispositions.get("INCOMPLETE", 0),
            },
        },
        "public_green_independent_red": {
            "attempts": len(pg_ir_attempts),
            "first_pass_runs": len(pg_ir_first_runs),
            "terminal_runs": len(pg_ir_terminal_runs),
            "rate": _rate(len(pg_ir_terminal_runs), n_runs),
            "run_ids": [r.run_id for r in pg_ir_terminal_runs],
            "by_failure_tag": dict(sorted(pg_ir_tags.items())),
        },
        "stop_rule": {
            "modes": {
                "off": stop_modes.get("off", 0),
                "shadow": stop_modes.get("shadow", 0),
                "enabled": stop_modes.get("enabled", 0),
            },
            "triggered_attempts": len(any_triggered),
            "triggered_independent_pass": sum(1 for a in any_triggered if a.verification.independent == "PASS"),
            "duplicate_green_checks": dup_green,
            "shadow_waste": {
                "triggered_attempts": len(shadow_triggered),
                "post_trigger_requests": _sum_optional_ints([a.verification.post_trigger_requests for a in shadow_triggered]),
                "post_trigger_wall_ms": _sum_optional_ints([a.verification.post_trigger_wall_ms for a in shadow_triggered]),
                "post_trigger_generation_tokens": _sum_optional_ints(
                    [a.verification.post_trigger_generation_tokens for a in shadow_triggered]
                ),
            },
            "enabled_settlement": {
                "triggered_attempts": len(enabled_triggered),
                "post_trigger_requests": _sum_optional_ints([a.verification.post_trigger_requests for a in enabled_triggered]),
                "post_trigger_wall_ms": _sum_optional_ints([a.verification.post_trigger_wall_ms for a in enabled_triggered]),
                "post_trigger_generation_tokens": _sum_optional_ints(
                    [a.verification.post_trigger_generation_tokens for a in enabled_triggered]
                ),
            },
        },
        "escalation": {
            "escalated_runs": len(escalated_runs),
            "escalation_rate": _rate(len(escalated_runs), n_runs),
            "reasons": dict(sorted(esc_reasons.items())),
            "resolutions": dict(sorted(esc_resolutions.items())),
        },
        "failure_tags": {
            "by_attempt": dict(sorted(attempt_tags.items())),
            "by_terminal_run": dict(sorted(terminal_tags.items())),
        },
        "usage": {
            "complete_runs": sum(1 for r in ordered if r.usage_complete),
            "incomplete_runs": sum(1 for r in ordered if not r.usage_complete),
            "wall_ms": total_wall_ms,
            "evaluated_prompt_tokens": eval_tok,
            "cached_prompt_tokens": cache_tok,
            "generation_tokens": gen_tok,
            "incremental_energy_wh": round(sum(energy_vals), 6) if energy_vals else None,
            "peak_vram_mib_by_device": peak_by_device,
            "min_free_vram_mib": min(free_vram_vals) if free_vram_vals else None,
            "min_free_ram_mib": min(free_ram_vals) if free_ram_vals else None,
            "context_known_runs": len(ctx_known),
            "context_exhausted_runs": ctx_exhausted,
            "allocation_known_runs": len(alloc_known),
            "allocation_failure_runs": alloc_failed,
            "wall_ms_per_accepted": wall_per_accepted,
            "evaluated_plus_generation_tokens_per_accepted": tokens_per_accepted,
        },
        "counterfactual": {
            "known_runs": known_cf_runs,
            "unknown_runs": n_runs - known_cf_runs,
            "negative_savings_runs": neg_cf_runs,
            "baseline_digests": sorted({c.baseline_digest for c in with_baseline if c.baseline_digest is not None}),
            "frontier_tokens_saved": sum(tok_saved_vals) if tok_saved_vals else None,
            "frontier_usd_saved": round(sum(usd_saved_vals), 6) if usd_saved_vals else None,
        },
    }


def summarize_replays(replays: Sequence[AttemptRecord]) -> dict[str, Any]:
    """Summarize ``replay_observation`` records strictly outside assignment denominators."""
    ordered = sorted(replays, key=lambda r: r.attempt_id)
    triggered = [r for r in ordered if r.verification.triggered]
    later_tools: list[int] = []
    eligible = 0
    for rec in ordered:
        detail = rec.historical.detail if rec.historical is not None else {}
        if detail.get("eligible") is True:
            eligible += 1
        tools_val = detail.get("later_tool_calls")
        if isinstance(tools_val, int) and not isinstance(tools_val, bool):
            later_tools.append(tools_val)
    return {
        "counts_as_assignment": False,
        "observations": len(ordered),
        "eligible_observations": eligible,
        "triggered": len(triggered),
        "triggered_independent_pass": sum(1 for r in triggered if r.verification.independent == "PASS"),
        "triggered_independent_fail": sum(1 for r in triggered if r.verification.independent == "FAIL"),
        "post_trigger_wall_ms": _sum_optional_ints([r.verification.post_trigger_wall_ms for r in triggered]),
        "later_tool_calls": sum(later_tools) if later_tools else None,
        "replay_run_ids": [r.run_id for r in triggered],
    }


def build_cohort_metrics(dataset: ReplayedDataset) -> dict[str, Any]:
    """Build the full deterministic cohort metrics report from a validated :class:`ReplayedDataset`."""
    by_key: dict[CohortKey, list[RunRecord]] = defaultdict(list)
    for run in dataset.runs:
        by_key[run.key].append(run)

    cohorts: list[dict[str, Any]] = []
    for key in sorted(by_key):
        cohort_runs = by_key[key]
        refs: dict[tuple[str, str, str], SourceRef] = {}
        for r in cohort_runs:
            for ref in r.source_refs:
                refs[(ref.role, ref.name, ref.sha256)] = ref
        cohorts.append(
            {
                "cohort_id": key.cohort_id,
                "stratum": key.as_dict(),
                "technical_stratum": key.technical_stratum(),
                "metrics": summarize_runs(cohort_runs),
                "sources": [refs[k].model_dump(mode="json") for k in sorted(refs)],
            }
        )

    by_tech: dict[tuple[str, str, str, str, str, str], list[RunRecord]] = defaultdict(list)
    for run in dataset.runs:
        k = run.key
        by_tech[(k.model, k.runtime, k.vessel, k.profile, k.protocol, k.task_family)].append(run)

    technical_strata: list[dict[str, Any]] = []
    for tech_key in sorted(by_tech):
        model, runtime, vessel, profile, protocol, task_family = tech_key
        stratum_dict = {
            "model": model,
            "runtime": runtime,
            "vessel": vessel,
            "profile": profile,
            "protocol": protocol,
            "task_family": task_family,
        }
        technical_strata.append(
            {
                "stratum_id": canonical_digest(stratum_dict),
                "technical_stratum": stratum_dict,
                "arms": sorted({f"{r.key.stage}:{r.key.arm}" for r in by_tech[tech_key]}),
                "metrics": summarize_runs(by_tech[tech_key]),
            }
        )

    replays_by_key: dict[CohortKey, list[AttemptRecord]] = defaultdict(list)
    for rep in dataset.replays:
        replays_by_key[CohortKey.from_parts(rep.execution, rep.task, rep.historical)].append(rep)

    replay_cohorts = [
        {
            "cohort_id": key.cohort_id,
            "stratum": key.as_dict(),
            "summary": summarize_replays(replays_by_key[key]),
        }
        for key in sorted(replays_by_key)
    ]

    report: dict[str, Any] = {
        "schema": METRICS_SCHEMA,
        "metrics_version": METRICS_VERSION,
        "source": SOURCE,
        "cutoff": dataset.cutoff,
        "overall": summarize_runs(dataset.runs),
        "cohorts": cohorts,
        "technical_strata": technical_strata,
        "replays": {
            "overall": summarize_replays(dataset.replays),
            "cohorts": replay_cohorts,
        },
    }
    report["report_digest"] = canonical_digest(report)
    return report


def reduce_leaf_metrics(
    store: EventStore,
    *,
    anchor: ChainCheckpoint | None = None,
) -> dict[str, Any]:
    """Pure rebuildable reducer from an anchored ``EventStore`` prefix to stratified cohort metrics."""
    return build_cohort_metrics(replay_dataset(store, anchor=anchor))


def canonical_metrics_bytes(report: dict[str, Any]) -> bytes:
    """Deterministic UTF-8 canonical JSON serialization for byte-for-byte replay checks."""
    return (canonical_json(report) + "\n").encode("utf-8")


def metrics_report_digest(report: dict[str, Any]) -> str:
    return sha256_bytes(canonical_metrics_bytes(report))
