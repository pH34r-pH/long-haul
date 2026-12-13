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
from collections.abc import Callable, Iterable, Sequence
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


def _empty_log_dataset(store: EventStore, anchor: ChainCheckpoint | None) -> ReplayedDataset:
    if anchor is not None and anchor.seq > 0:
        raise ReplayError(ReplayDiagnostic(str(store.path), 0, 0, "log missing while anchor requires records"))
    cutoff = {
        "log_id": anchor.log_id if anchor else None,
        "seq": 0,
        "head_hash": anchor.head_hash if anchor else None,
        "integrity_status": "verified_against_anchor" if anchor else "empty",
    }
    return ReplayedDataset(cutoff=cutoff, runs=(), replays=())


def _check_replay_integrity(store: EventStore, result: Any, anchor: ChainCheckpoint | None) -> None:
    if result.quarantined:
        q = result.quarantined[0]
        raise ReplayError(ReplayDiagnostic(str(store.path), q.line, q.offset, q.reason))
    if anchor is not None and result.integrity_status != "verified_against_anchor":
        raise ReplayError(
            ReplayDiagnostic(str(store.path), 0, 0, f"expected anchored replay, got {result.integrity_status}")
        )
    if result.events and result.integrity_status not in {"verified_against_anchor", "locally_consistent_unanchored"}:
        raise ReplayError(
            ReplayDiagnostic(str(store.path), 0, 0, f"hash-chained log required, got {result.integrity_status}")
        )


def _replay_cutoff(result: Any, anchor: ChainCheckpoint | None) -> dict[str, Any]:
    if anchor is not None:
        return {
            "log_id": anchor.log_id,
            "seq": anchor.seq,
            "head_hash": anchor.head_hash,
            "integrity_status": "verified_against_anchor",
        }
    cp = result.checkpoint
    return {
        "log_id": cp.log_id if cp else None,
        "seq": cp.seq if cp else 0,
        "head_hash": cp.head_hash if cp else None,
        "integrity_status": result.integrity_status,
    }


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
        return _empty_log_dataset(store, effective_anchor)

    result = store.read_replay(strict=True, anchor=effective_anchor)
    _check_replay_integrity(store, result, effective_anchor)
    events = result.events
    if effective_anchor is not None:
        events = [e for e in events if (e.seq or 0) <= effective_anchor.seq]
    cutoff = _replay_cutoff(result, effective_anchor)
    return assemble_dataset(events, cutoff=cutoff, store_path=str(store.path))


def _replay_error(store_path: str, event: Event, message: str) -> ReplayError:
    return ReplayError(ReplayDiagnostic(store_path, event.seq or 0, 0, message, event.id))


def _ingest_replay(
    att: AttemptRecord,
    runs: dict[str, RunRecord],
    replays: list[AttemptRecord],
    seen_replays: set[str],
    fail: Callable[[str], ReplayError],
) -> None:
    assert att.historical is not None and att.historical.replay_of_run_id is not None
    if att.attempt_id in seen_replays:
        raise fail(f"duplicate replay {att.attempt_id}")
    if att.historical.replay_of_run_id not in runs:
        raise fail(f"replay of unknown assignment {att.historical.replay_of_run_id}")
    seen_replays.add(att.attempt_id)
    replays.append(att)


def _check_attempt_continuity(
    run: RunRecord, att: AttemptRecord, key: CohortKey, fail: Callable[[str], ReplayError]
) -> None:
    if run.outcome is not None:
        raise fail(f"attempt after leaf_outcome for {att.run_id}")
    if att.pass_num in run.attempts:
        raise fail(f"duplicate attempt {att.attempt_id}")
    if run.contract_fingerprint != att.contract_fingerprint:
        raise fail(f"contract changed within {att.run_id}")
    if run.key != key:
        raise fail(f"cohort identity changed within {att.run_id}")


def _ingest_attempt(att: AttemptRecord, runs: dict[str, RunRecord], fail: Callable[[str], ReplayError]) -> None:
    key = CohortKey.from_parts(att.execution, att.task, att.historical)
    run = runs.get(att.run_id)
    if run is None:
        if att.pass_num == 2:
            raise fail(f"repair without first pass for {att.run_id}")
        run = RunRecord(run_id=att.run_id, key=key, contract_fingerprint=att.contract_fingerprint)
        runs[att.run_id] = run
    else:
        _check_attempt_continuity(run, att, key, fail)
    run.attempts[att.pass_num] = att


def _unknown_cohort_key() -> CohortKey:
    return CohortKey(
        stage="live",
        arm="default",
        model=UNKNOWN_LABEL,
        runtime=UNKNOWN_LABEL,
        vessel=UNKNOWN_LABEL,
        profile=UNKNOWN_LABEL,
        protocol=UNKNOWN_LABEL,
        task_family=UNKNOWN_LABEL,
    )


def _ingest_outcome(
    parsed: _LeafOutcome, runs: dict[str, RunRecord], fail: Callable[[str], ReplayError]
) -> None:
    run = runs.get(parsed.run_id)
    if run is None:
        if parsed.usage.attempts != 0 or not parsed.escalation.escalated:
            raise fail(f"leaf_outcome for {parsed.run_id} lacks recorded attempts")
        run = RunRecord(
            run_id=parsed.run_id, key=_unknown_cohort_key(), contract_fingerprint=parsed.contract_fingerprint
        )
        runs[parsed.run_id] = run
    if run.outcome is not None:
        raise fail(f"duplicate leaf_outcome {parsed.run_id}")
    if run.contract_fingerprint != parsed.contract_fingerprint:
        raise fail(f"contract mismatch on {parsed.run_id}")
    if len(run.attempts) != parsed.usage.attempts:
        raise fail(f"attempt count mismatch on {parsed.run_id}")
    run.outcome = parsed


def _ingest_resolution(
    parsed: _EscalationResolution, runs: dict[str, RunRecord], fail: Callable[[str], ReplayError]
) -> None:
    run = runs.get(parsed.run_id)
    if run is None or run.outcome is None or not run.outcome.escalation.escalated:
        raise fail(f"resolution requires an escalated leaf_outcome for {parsed.run_id}")
    if run.resolution is not None:
        raise fail(f"duplicate resolution {parsed.run_id}")
    if run.outcome.escalation.caller != parsed.caller:
        raise fail(f"caller mismatch on {parsed.run_id}")
    run.resolution = parsed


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

        def fail(message: str, event: Event = event) -> ReplayError:
            return _replay_error(store_path, event, message)

        try:
            parsed = _parse_record(event.payload)
        except (ValidationError, ValueError) as exc:
            raise fail(f"invalid coding-leaf-v1 observation: {exc}") from exc

        if isinstance(parsed, (Observation, _LiveAttempt)):
            att = _to_attempt_record(parsed)
            if att.is_replay:
                _ingest_replay(att, runs, replays, seen_replays, fail)
            else:
                _ingest_attempt(att, runs, fail)
        elif isinstance(parsed, _LeafOutcome):
            _ingest_outcome(parsed, runs, fail)
        elif isinstance(parsed, _EscalationResolution):
            _ingest_resolution(parsed, runs, fail)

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


def _first_pass_section(ordered: Sequence[RunRecord]) -> dict[str, Any]:
    n_runs = len(ordered)
    submitted = sum(
        1
        for r in ordered
        if r.first_public not in {"SKIPPED", "NOT_RUN"} or (r.first_attempt is not None and r.first_attempt.candidate_fingerprint is not None)
    )
    public_pass = sum(1 for r in ordered if r.first_public == "PASS")
    independent_pass = sum(1 for r in ordered if r.first_independent == "PASS")
    accepted = sum(
        1 for r in ordered if r.first_independent == "PASS" and r.first_public in {"PASS", "SKIPPED"}
    )
    return {
        "assignments": n_runs,
        "submitted": submitted,
        "public_pass": public_pass,
        "independent_pass": independent_pass,
        "accepted": accepted,
        "independent_pass_rate": _rate(independent_pass, n_runs),
    }


def _repair_verification(r: RunRecord) -> Any:
    """The verification of the repair pass: its attempt when recorded, else the outcome's summary."""
    return r.repair_attempt.verification if r.repair_attempt is not None else r.outcome.repair  # type: ignore[union-attr]


def _repair_section(ordered: Sequence[RunRecord]) -> dict[str, Any]:
    repaired_runs = [r for r in ordered if r.repair_attempt is not None or (r.outcome is not None and r.outcome.repair is not None)]
    return {
        "attempts": len(repaired_runs),
        "public_pass": sum(1 for r in repaired_runs if _repair_verification(r).public == "PASS"),
        "independent_pass": sum(1 for r in repaired_runs if _repair_verification(r).independent == "PASS"),
        "rescued": sum(1 for r in repaired_runs if r.first_independent != "PASS" and r.accepted),
        "regressed": sum(1 for r in repaired_runs if r.first_independent == "PASS" and not r.accepted),
    }


def _final_section(ordered: Sequence[RunRecord], handed_back: int) -> dict[str, Any]:
    accepted_runs = sum(1 for r in ordered if r.accepted)
    dispositions = Counter(r.disposition for r in ordered)
    return {
        "public_pass": sum(1 for r in ordered if r.final_public == "PASS"),
        "independent_pass": sum(1 for r in ordered if r.final_independent == "PASS"),
        "accepted": accepted_runs,
        "handed_back": handed_back,
        "acceptance_rate": _rate(accepted_runs, len(ordered)),
        "dispositions": {
            "ACCEPTED": dispositions.get("ACCEPTED", 0),
            "REJECTED": dispositions.get("REJECTED", 0),
            "INCOMPLETE": dispositions.get("INCOMPLETE", 0),
        },
    }


def _public_green_independent_red_section(
    ordered: Sequence[RunRecord], all_attempts: Sequence[AttemptRecord]
) -> dict[str, Any]:
    pg_ir_attempts = [a for a in all_attempts if a.verification.public == "PASS" and a.verification.independent == "FAIL"]
    pg_ir_terminal_runs = [r for r in ordered if r.final_public == "PASS" and r.final_independent == "FAIL"]
    pg_ir_first_runs = [r for r in ordered if r.first_public == "PASS" and r.first_independent == "FAIL"]
    pg_ir_tags = Counter(t for r in pg_ir_terminal_runs for t in r.terminal_failure_tags)
    return {
        "attempts": len(pg_ir_attempts),
        "first_pass_runs": len(pg_ir_first_runs),
        "terminal_runs": len(pg_ir_terminal_runs),
        "rate": _rate(len(pg_ir_terminal_runs), len(ordered)),
        "run_ids": [r.run_id for r in pg_ir_terminal_runs],
        "by_failure_tag": dict(sorted(pg_ir_tags.items())),
    }


def _post_trigger_totals(attempts: Sequence[AttemptRecord]) -> dict[str, Any]:
    return {
        "triggered_attempts": len(attempts),
        "post_trigger_requests": _sum_optional_ints([a.verification.post_trigger_requests for a in attempts]),
        "post_trigger_wall_ms": _sum_optional_ints([a.verification.post_trigger_wall_ms for a in attempts]),
        "post_trigger_generation_tokens": _sum_optional_ints(
            [a.verification.post_trigger_generation_tokens for a in attempts]
        ),
    }


def _stop_rule_section(ordered: Sequence[RunRecord], all_attempts: Sequence[AttemptRecord]) -> dict[str, Any]:
    shadow_triggered = [a for a in all_attempts if a.verification.stop_mode == "shadow" and a.verification.triggered]
    enabled_triggered = [a for a in all_attempts if a.verification.stop_mode == "enabled" and a.verification.triggered]
    any_triggered = [a for a in all_attempts if a.verification.triggered]
    stop_modes = Counter(
        (r.terminal_attempt.verification.stop_mode if r.terminal_attempt is not None else "off") for r in ordered
    )
    return {
        "modes": {
            "off": stop_modes.get("off", 0),
            "shadow": stop_modes.get("shadow", 0),
            "enabled": stop_modes.get("enabled", 0),
        },
        "triggered_attempts": len(any_triggered),
        "triggered_independent_pass": sum(1 for a in any_triggered if a.verification.independent == "PASS"),
        "duplicate_green_checks": _sum_optional_ints([a.verification.duplicate_green_checks for a in all_attempts]),
        "shadow_waste": _post_trigger_totals(shadow_triggered),
        "enabled_settlement": _post_trigger_totals(enabled_triggered),
    }


def _escalation_section(ordered: Sequence[RunRecord], escalated_runs: Sequence[RunRecord]) -> dict[str, Any]:
    esc_reasons = Counter(r.escalation_reason for r in escalated_runs if r.escalation_reason is not None)
    esc_resolutions = Counter(r.resolution.eventual_outcome for r in ordered if r.resolution is not None)
    return {
        "escalated_runs": len(escalated_runs),
        "escalation_rate": _rate(len(escalated_runs), len(ordered)),
        "reasons": dict(sorted(esc_reasons.items())),
        "resolutions": dict(sorted(esc_resolutions.items())),
    }


def _failure_tags_section(ordered: Sequence[RunRecord], all_attempts: Sequence[AttemptRecord]) -> dict[str, Any]:
    # Validate against the FAILURE_TAGS taxonomy.
    attempt_tags = Counter(tag for a in all_attempts for tag in a.verification.failure_tags if tag in FAILURE_TAGS)
    terminal_tags = Counter(tag for r in ordered for tag in r.terminal_failure_tags if tag in FAILURE_TAGS)
    return {
        "by_attempt": dict(sorted(attempt_tags.items())),
        "by_terminal_run": dict(sorted(terminal_tags.items())),
    }


def _peak_vram_by_device(ordered: Sequence[RunRecord]) -> list[int]:
    peak_vectors = [r.peak_vram_mib_by_device for r in ordered if r.peak_vram_mib_by_device]
    if not peak_vectors:
        return []
    return [max(v[i] for v in peak_vectors if i < len(v)) for i in range(max(len(v) for v in peak_vectors))]


def _per_accepted(total: float | None, accepted_runs: int) -> float | None:
    return round(total / accepted_runs, 3) if accepted_runs > 0 and total is not None else None


def _token_usage(ordered: Sequence[RunRecord]) -> dict[str, Any]:
    eval_tok = _sum_optional_ints([r.evaluated_prompt_tokens for r in ordered])
    gen_tok = _sum_optional_ints([r.generation_tokens for r in ordered])
    return {
        "evaluated_prompt_tokens": eval_tok,
        "cached_prompt_tokens": _sum_optional_ints([r.cached_prompt_tokens for r in ordered]),
        "generation_tokens": gen_tok,
    }


def _known_values(ordered: Sequence[RunRecord], attr: str) -> list[Any]:
    return [value for value in (getattr(r, attr) for r in ordered) if value is not None]


def _min_or_none(values: Sequence[Any]) -> Any:
    return min(values) if values else None


def _resource_floor_usage(ordered: Sequence[RunRecord]) -> dict[str, Any]:
    energy_vals = _known_values(ordered, "incremental_energy_wh")
    ctx_known = _known_values(ordered, "context_exhausted")
    alloc_known = _known_values(ordered, "allocation_failure")
    return {
        "incremental_energy_wh": round(sum(energy_vals), 6) if energy_vals else None,
        "peak_vram_mib_by_device": _peak_vram_by_device(ordered),
        "min_free_vram_mib": _min_or_none(_known_values(ordered, "min_free_vram_mib")),
        "min_free_ram_mib": _min_or_none(_known_values(ordered, "min_free_ram_mib")),
        "context_known_runs": len(ctx_known),
        "context_exhausted_runs": ctx_known.count(True),
        "allocation_known_runs": len(alloc_known),
        "allocation_failure_runs": alloc_known.count(True),
    }


def _usage_section(ordered: Sequence[RunRecord]) -> dict[str, Any]:
    accepted_runs = sum(1 for r in ordered if r.accepted)
    total_wall_ms = sum(r.wall_ms for r in ordered if r.wall_ms is not None)
    tokens = _token_usage(ordered)
    eval_tok, gen_tok = tokens["evaluated_prompt_tokens"], tokens["generation_tokens"]
    eval_plus_gen = (eval_tok or 0) + (gen_tok or 0) if (eval_tok is not None or gen_tok is not None) else None
    floors = _resource_floor_usage(ordered)
    return {
        "complete_runs": sum(1 for r in ordered if r.usage_complete),
        "incomplete_runs": sum(1 for r in ordered if not r.usage_complete),
        "wall_ms": total_wall_ms,
        **tokens,
        **floors,
        "wall_ms_per_accepted": _per_accepted(total_wall_ms, accepted_runs),
        "evaluated_plus_generation_tokens_per_accepted": _per_accepted(eval_plus_gen, accepted_runs),
    }


def _is_negative(value: float | None) -> bool:
    return value is not None and value < 0


def _has_known_savings(c: Counterfactual) -> bool:
    return c.frontier_tokens_saved is not None or c.frontier_usd_saved is not None


def _has_negative_savings(c: Counterfactual) -> bool:
    return _is_negative(c.frontier_tokens_saved) or _is_negative(c.frontier_usd_saved)


def _saved_values(counterfactuals: Sequence[Counterfactual], attr: str) -> list[Any]:
    return [value for value in (getattr(c, attr) for c in counterfactuals) if value is not None]


def _counterfactual_section(ordered: Sequence[RunRecord]) -> dict[str, Any]:
    """Frontier savings: preserve negative savings; null when the baseline is absent."""
    with_baseline = [c for c in (r.counterfactual for r in ordered) if c.baseline_digest is not None]
    tok_saved_vals = _saved_values(with_baseline, "frontier_tokens_saved")
    usd_saved_vals = _saved_values(with_baseline, "frontier_usd_saved")
    known_cf_runs = sum(1 for c in with_baseline if _has_known_savings(c))
    return {
        "known_runs": known_cf_runs,
        "unknown_runs": len(ordered) - known_cf_runs,
        "negative_savings_runs": sum(1 for c in with_baseline if _has_negative_savings(c)),
        "baseline_digests": sorted({c.baseline_digest for c in with_baseline}),
        "frontier_tokens_saved": sum(tok_saved_vals) if tok_saved_vals else None,
        "frontier_usd_saved": round(sum(usd_saved_vals), 6) if usd_saved_vals else None,
    }


def summarize_runs(runs: Sequence[RunRecord]) -> dict[str, Any]:
    """Compute complete attempt, outcome, stop-rule, failure, usage, and counterfactual accounting."""
    ordered = sorted(runs, key=lambda r: r.run_id)
    all_attempts = [att for run in ordered for _, att in sorted(run.attempts.items())]
    escalated_runs = [r for r in ordered if r.escalated]
    no_submission_runs = sum(
        1 for r in ordered if r.final_public in {"SKIPPED", "NOT_RUN"} and r.final_independent == "NOT_RUN"
    )
    return {
        "assignments": {
            "runs": len(ordered),
            "attempts": len(all_attempts),
            "no_submission_runs": no_submission_runs,
            "run_ids": [r.run_id for r in ordered],
            "model_ids": sorted({r.model_id for r in ordered if r.model_id is not None}),
            "fixtures": sorted({r.fixture for r in ordered if r.fixture is not None}),
        },
        "first_pass": _first_pass_section(ordered),
        "repair": _repair_section(ordered),
        "final": _final_section(ordered, len(escalated_runs)),
        "public_green_independent_red": _public_green_independent_red_section(ordered, all_attempts),
        "stop_rule": _stop_rule_section(ordered, all_attempts),
        "escalation": _escalation_section(ordered, escalated_runs),
        "failure_tags": _failure_tags_section(ordered, all_attempts),
        "usage": _usage_section(ordered),
        "counterfactual": _counterfactual_section(ordered),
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


def _cohort_entries(runs: Sequence[RunRecord]) -> list[dict[str, Any]]:
    by_key: dict[CohortKey, list[RunRecord]] = defaultdict(list)
    for run in runs:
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
    return cohorts


def _technical_strata(runs: Sequence[RunRecord]) -> list[dict[str, Any]]:
    by_tech: dict[tuple[str, str, str, str, str, str], list[RunRecord]] = defaultdict(list)
    for run in runs:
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
    return technical_strata


def _replay_cohorts(replays: Sequence[AttemptRecord]) -> list[dict[str, Any]]:
    replays_by_key: dict[CohortKey, list[AttemptRecord]] = defaultdict(list)
    for rep in replays:
        replays_by_key[CohortKey.from_parts(rep.execution, rep.task, rep.historical)].append(rep)
    return [
        {
            "cohort_id": key.cohort_id,
            "stratum": key.as_dict(),
            "summary": summarize_replays(replays_by_key[key]),
        }
        for key in sorted(replays_by_key)
    ]


def build_cohort_metrics(dataset: ReplayedDataset) -> dict[str, Any]:
    """Build the full deterministic cohort metrics report from a validated :class:`ReplayedDataset`."""
    report: dict[str, Any] = {
        "schema": METRICS_SCHEMA,
        "metrics_version": METRICS_VERSION,
        "source": SOURCE,
        "cutoff": dataset.cutoff,
        "overall": summarize_runs(dataset.runs),
        "cohorts": _cohort_entries(dataset.runs),
        "technical_strata": _technical_strata(dataset.runs),
        "replays": {
            "overall": summarize_replays(dataset.replays),
            "cohorts": _replay_cohorts(dataset.replays),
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
