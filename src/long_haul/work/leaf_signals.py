"""Versioned coding-leaf observations in the one authoritative EventStore history.

Payloads are strictly validated ``observation`` events with ``source="coding-leaf-v1"`` and ``signal_version=1``.
The store supplies ``id``, ``timestamp``, ``schema_version``, ``log_id``, ``seq``, ``prev_hash`` and ``event_hash``.

* ``append_validated`` enforces identity constraints against the full verified history under the writer lock.
* ``append_if`` commits decisions that depend on a previously observed head (compare-and-append).
* ``replay_signals`` performs a strict, anchored replay before any analysis.

First-pass, repair, final and escalation outcomes are separate records. Counterfactual frontier savings require a
versioned matched baseline: missing baselines stay ``null`` and negative savings are preserved.
"""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from ..events.integrity import ChainCheckpoint, ReplayDiagnostic, ReplayError
from ..events.store import Event, EventStore
from ..resource_policy_models import canonical_json
from .leaf_verification import FAILURE_TAGS
from .repository_models import content_digest

SIGNAL_SOURCE = "coding-leaf-v1"
SIGNAL_VERSION = 1
SIGNAL_ACTOR = "long-haul-leaf"

Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:-]+$")]
NonNegative = Annotated[int, Field(ge=0)]
Tag = Literal["boundary", "ordering", "syntax", "timeout", "hallucinated-symbol", "scope", "delivery", "stall",
              "resource", "infrastructure", "unknown"]
assert set(Tag.__args__) == set(FAILURE_TAGS)  # type: ignore[attr-defined]

_STRICT = ConfigDict(extra="forbid", strict=True, frozen=True, populate_by_name=True)


def _finite(value: float | None, name: str) -> None:
    if value is not None and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")


class TaskSignal(BaseModel):
    model_config = _STRICT
    family: Identifier
    files: NonNegative
    context_mode: Literal["direct", "deterministic", "rlm", "unknown"]
    core_tokens: NonNegative | None
    evidence_tokens: NonNegative | None


class ExecutionSignal(BaseModel):
    model_config = _STRICT
    model_digest: Digest
    runtime_digest: Digest
    profile: Identifier
    vessel_snapshot: Digest | None
    protocol_digest: Digest


class VerificationSignal(BaseModel):
    model_config = _STRICT
    pass_: Literal[1, 2] = Field(alias="pass")
    public: Literal["PASS", "FAIL", "UNKNOWN", "SKIPPED"]
    independent: Literal["PASS", "FAIL", "UNKNOWN", "NOT_RUN"]
    failure_tags: list[Tag]
    stop_mode: Literal["off", "shadow", "enabled"]
    triggered: bool
    post_trigger_requests: NonNegative | None
    escalated: bool

    @model_validator(mode="after")
    def _tags(self) -> VerificationSignal:
        if self.failure_tags != sorted(set(self.failure_tags)):
            raise ValueError("failure_tags must be sorted and unique")
        if self.stop_mode == "off" and (self.triggered or self.post_trigger_requests is not None):
            raise ValueError("a stop rule that is off cannot trigger")
        return self


class UsageSignal(BaseModel):
    model_config = _STRICT
    wall_ms: NonNegative
    evaluated_prompt_tokens: NonNegative | None
    cached_prompt_tokens: NonNegative | None
    generation_tokens: NonNegative | None
    peak_vram_mib_by_device: list[NonNegative]
    incremental_energy_wh: float | None

    @model_validator(mode="after")
    def _finite(self) -> UsageSignal:
        _finite(self.incremental_energy_wh, "incremental_energy_wh")
        if self.incremental_energy_wh is not None and self.incremental_energy_wh < 0:
            raise ValueError("incremental energy cannot be negative")
        return self


class CounterfactualSignal(BaseModel):
    """Savings versus a matched frontier-only baseline. Negative values are kept; absent baselines are null."""

    model_config = _STRICT
    baseline_digest: Digest | None
    frontier_tokens_saved: int | None
    frontier_usd_saved: float | None

    @model_validator(mode="after")
    def _baseline(self) -> CounterfactualSignal:
        _finite(self.frontier_usd_saved, "frontier_usd_saved")
        if self.baseline_digest is None and (self.frontier_tokens_saved is not None or self.frontier_usd_saved is not None):
            raise ValueError("savings without a versioned baseline are not evidence")
        return self


UNKNOWN_COUNTERFACTUAL = CounterfactualSignal(baseline_digest=None, frontier_tokens_saved=None, frontier_usd_saved=None)


class AttemptSummary(BaseModel):
    """Blueprint ``attempt_summary`` payload; pass 1 is first-pass, pass 2 the single repair."""

    model_config = _STRICT
    signal_version: Literal[1]
    kind: Literal["attempt_summary"]
    run_id: Identifier
    attempt_id: Identifier
    contract_fingerprint: Digest
    candidate_fingerprint: Digest | None
    task: TaskSignal
    execution: ExecutionSignal
    verification: VerificationSignal
    usage: UsageSignal
    counterfactual: CounterfactualSignal
    evidence_digest: Digest

    @model_validator(mode="after")
    def _identity(self) -> AttemptSummary:
        if self.attempt_id != f"{self.run_id}-{self.verification.pass_}":
            raise ValueError("attempt_id must be <run_id>-<pass>")
        return self


class PassOutcome(BaseModel):
    model_config = _STRICT
    public: Literal["PASS", "FAIL", "UNKNOWN", "SKIPPED", "NOT_RUN"]
    independent: Literal["PASS", "FAIL", "UNKNOWN", "NOT_RUN"]


class FinalOutcome(BaseModel):
    model_config = _STRICT
    disposition: Literal["ACCEPTED", "REJECTED", "INCOMPLETE"]
    terminal: Literal["accepted", "handed_back"]
    failure_tags: list[Tag]
    receipt_digest: Digest

    @model_validator(mode="after")
    def _consistent(self) -> FinalOutcome:
        if (self.disposition == "ACCEPTED") != (self.terminal == "accepted"):
            raise ValueError("only an ACCEPTED disposition is an accepted terminal")
        if self.failure_tags != sorted(set(self.failure_tags)):
            raise ValueError("failure_tags must be sorted and unique")
        return self


class EscalationOutcome(BaseModel):
    model_config = _STRICT
    escalated: bool
    reason: Literal["policy_refusal", "infrastructure", "verifier_unavailable", "stale_candidate", "ambiguous_edit",
                    "budget_exhausted", "acceptance_failed"] | None
    caller: Identifier | None
    eventual_outcome: Literal["pending", "not_applicable"]

    @model_validator(mode="after")
    def _consistent(self) -> EscalationOutcome:
        if self.escalated != (self.reason is not None):
            raise ValueError("escalated iff a reason is recorded")
        if self.escalated != (self.eventual_outcome == "pending"):
            raise ValueError("an escalation is pending until resolved; otherwise not applicable")
        return self


class RunUsage(BaseModel):
    model_config = _STRICT
    wall_ms: NonNegative
    attempts: Annotated[int, Field(ge=0, le=2)]
    generation_tokens: NonNegative | None


class LeafOutcome(BaseModel):
    model_config = _STRICT
    signal_version: Literal[1]
    kind: Literal["leaf_outcome"]
    run_id: Identifier
    contract_fingerprint: Digest
    candidate_fingerprint: Digest | None
    first_pass: PassOutcome
    repair: PassOutcome | None
    final: FinalOutcome
    escalation: EscalationOutcome
    usage: RunUsage
    counterfactual: CounterfactualSignal
    evidence_digest: Digest

    @model_validator(mode="after")
    def _consistent(self) -> LeafOutcome:
        if self.escalation.escalated == (self.final.terminal == "accepted"):
            raise ValueError("accepted leaves are not escalated; every hand back is")
        if self.repair is not None and self.usage.attempts != 2:
            raise ValueError("a repair outcome requires two attempts")
        return self


class EscalationResolution(BaseModel):
    """The frontier caller's eventual outcome for a handed-back leaf."""

    model_config = _STRICT
    signal_version: Literal[1]
    kind: Literal["escalation_resolution"]
    run_id: Identifier
    caller: Identifier
    eventual_outcome: Literal["frontier_accepted", "frontier_rejected", "abandoned"]
    frontier_tokens: NonNegative | None
    frontier_usd: float | None
    counterfactual: CounterfactualSignal
    evidence_digest: Digest

    @model_validator(mode="after")
    def _finite(self) -> EscalationResolution:
        _finite(self.frontier_usd, "frontier_usd")
        return self


Signal = AttemptSummary | LeafOutcome | EscalationResolution
_SIGNAL = TypeAdapter(Annotated[Signal, Field(discriminator="kind")])


def parse_signal(payload: Any) -> Signal:
    if not isinstance(payload, dict) or payload.get("signal_version") != SIGNAL_VERSION:
        raise ValueError("unsupported coding-leaf signal version")
    return _SIGNAL.validate_python(payload)


def signal_payload(signal: Signal) -> dict[str, Any]:
    return signal.model_dump(mode="json", by_alias=True)


# ---------------------------------------------------------------------------------------------- counterfactual
class FrontierBaseline(BaseModel):
    """A versioned, matched frontier-only cost estimate for the same task family and contract class."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    baseline_version: int = Field(ge=1)
    task_family: Identifier
    matched_on: Digest
    expected_frontier_tokens: int = Field(ge=0)
    expected_frontier_usd: float = Field(ge=0)

    @property
    def digest(self) -> str:
        return content_digest(canonical_json(self.model_dump(mode="json")).encode())


def counterfactual(baseline: FrontierBaseline | None, *, actual_frontier_tokens: int | None,
                   actual_frontier_usd: float | None) -> CounterfactualSignal:
    """expected frontier-only cost − actual frontier specification, review and escalation cost.

    Negative results are preserved. Unknown actual cost leaves savings unknown even with a baseline.
    """
    if baseline is None:
        return UNKNOWN_COUNTERFACTUAL
    tokens = None if actual_frontier_tokens is None else baseline.expected_frontier_tokens - actual_frontier_tokens
    usd = None if actual_frontier_usd is None else round(baseline.expected_frontier_usd - actual_frontier_usd, 6)
    return CounterfactualSignal(baseline_digest=baseline.digest, frontier_tokens_saved=tokens, frontier_usd_saved=usd)


# ---------------------------------------------------------------------------------------------- identity rules
def _signals(events: Iterable[Event]) -> list[Signal]:
    out = []
    for event in events:
        if (
            event.event_type == "observation"
            and event.source == SIGNAL_SOURCE
            and isinstance(event.payload, dict)
            and "historical" not in event.payload
        ):
            out.append(parse_signal(event.payload))
    return out


def _check_attempt_sequence(
    candidate: AttemptSummary, attempts: list[AttemptSummary], outcomes: list[LeafOutcome], fingerprints: set[str]
) -> None:
    if outcomes:
        raise ValueError("attempt recorded after the leaf outcome")
    if any(a.attempt_id == candidate.attempt_id for a in attempts):
        raise ValueError("duplicate attempt signal")
    if candidate.verification.pass_ == 2 and not any(a.verification.pass_ == 1 for a in attempts):
        raise ValueError("repair recorded without a first pass")
    if fingerprints and fingerprints != {candidate.contract_fingerprint}:
        raise ValueError("contract fingerprint changed within a run")


def _check_outcome_sequence(
    candidate: LeafOutcome, attempts: list[AttemptSummary], outcomes: list[LeafOutcome], fingerprints: set[str]
) -> None:
    if outcomes:
        raise ValueError("duplicate leaf outcome")
    if fingerprints and fingerprints != {candidate.contract_fingerprint}:
        raise ValueError("contract fingerprint changed within a run")
    if len(attempts) != candidate.usage.attempts:
        raise ValueError("leaf outcome attempt count differs from recorded attempts")
    if (candidate.repair is not None) != any(a.verification.pass_ == 2 for a in attempts):
        raise ValueError("repair outcome disagrees with recorded attempts")
    if not candidate.escalation.escalated and not attempts:
        raise ValueError("an accepted leaf requires recorded attempts")


def _check_resolution_sequence(
    candidate: EscalationResolution, outcomes: list[LeafOutcome], resolutions: list[EscalationResolution]
) -> None:
    if len(outcomes) != 1 or not outcomes[0].escalation.escalated:
        raise ValueError("resolution requires one escalated leaf outcome")
    if resolutions:
        raise ValueError("duplicate escalation resolution")
    if outcomes[0].escalation.caller != candidate.caller:
        raise ValueError("resolution caller differs from the escalation caller")


def validate_sequence(history: Sequence[Signal], candidate: Signal) -> None:
    """Identity constraints for one new signal given every earlier one. Raises ``ValueError``."""
    run = [s for s in history if s.run_id == candidate.run_id]
    attempts = [s for s in run if isinstance(s, AttemptSummary)]
    outcomes = [s for s in run if isinstance(s, LeafOutcome)]
    resolutions = [s for s in run if isinstance(s, EscalationResolution)]
    fingerprints = {s.contract_fingerprint for s in [*attempts, *outcomes]}
    if isinstance(candidate, AttemptSummary):
        _check_attempt_sequence(candidate, attempts, outcomes, fingerprints)
    elif isinstance(candidate, LeafOutcome):
        _check_outcome_sequence(candidate, attempts, outcomes, fingerprints)
    else:
        _check_resolution_sequence(candidate, outcomes, resolutions)


def _event(signal: Signal) -> Event:
    payload = signal_payload(signal)
    parse_signal(payload)  # the stored payload must round-trip through the strict schema
    return Event(event_type="observation", actor=SIGNAL_ACTOR, source=SIGNAL_SOURCE, payload=payload)


def _validator(history: list[Event], record: Event) -> None:
    validate_sequence(_signals(history), parse_signal(record.payload))


class LeafSignalEmitter:
    """Append coding-leaf observations to a hash-chained EventStore (ideally with an anchor sink)."""

    def __init__(self, store: EventStore):
        if not store.chain_integrity:
            raise ValueError("coding-leaf signals require a hash-chained event log")
        self.store = store

    def emit(self, signal: Signal) -> Event:
        return self.store.append_validated(_event(signal), _validator)

    def emit_if(self, signal: Signal, expected: ChainCheckpoint | None) -> Event:
        """Commit only if the head is still ``expected``; validate against the history that head covers."""
        replay = self.store.read_replay(strict=True, anchor=expected)
        validate_sequence(_signals(replay.events), signal)
        return self.store.append_if(_event(signal), expected)

    def checkpoint(self) -> ChainCheckpoint | None:
        return self.store.checkpoint()


def replay_signals(store: EventStore, *, anchor: ChainCheckpoint | None) -> list[Signal]:
    """Strict anchored replay. Any tamper, quarantine, truncation or out-of-order signal raises."""
    result = store.read_replay(strict=True, anchor=anchor)
    if result.quarantined:
        item = result.quarantined[0]
        raise ReplayError(ReplayDiagnostic(str(store.path), item.line, item.offset, item.reason))
    if anchor is not None and result.integrity_status != "verified_against_anchor":
        raise ReplayError(ReplayDiagnostic(str(store.path), 0, 0, f"replay not anchored: {result.integrity_status}"))
    if result.events and result.integrity_status not in {"verified_against_anchor", "locally_consistent_unanchored"}:
        raise ReplayError(ReplayDiagnostic(str(store.path), 0, 0, f"unchained log: {result.integrity_status}"))
    events = result.events
    if anchor is not None:
        events = [e for e in events if (e.seq or 0) <= anchor.seq]
    accepted: list[Signal] = []
    for event in events:
        if event.event_type != "observation" or event.source != SIGNAL_SOURCE:
            continue
        try:
            signal = parse_signal(event.payload)
        except (ValidationError, ValueError) as exc:
            raise ReplayError(ReplayDiagnostic(str(store.path), event.seq or 0, 0, f"invalid coding-leaf signal: {exc}",
                                               event.id)) from exc
        validate_sequence(accepted, signal)
        accepted.append(signal)
    return accepted


# ---------------------------------------------------------------------------------------------------- metrics
def _pass_metrics(attempts: Sequence[AttemptSummary], outcomes: Sequence[LeafOutcome]) -> dict[str, Any]:
    first = [a for a in attempts if a.verification.pass_ == 1]
    repair = [a for a in attempts if a.verification.pass_ == 2]
    repaired_runs = {a.run_id for a in repair}
    return {
        "first_pass": {"attempts": len(first),
                       "public_pass": sum(a.verification.public == "PASS" for a in first),
                       "independent_pass": sum(a.verification.independent == "PASS" for a in first)},
        "repair": {"attempts": len(repair),
                   "public_pass": sum(a.verification.public == "PASS" for a in repair),
                   "rescued": sum(o.final.terminal == "accepted" for o in outcomes if o.run_id in repaired_runs)},
    }


def _outcome_metrics(outcomes: Sequence[LeafOutcome], resolutions: Sequence[EscalationResolution]) -> dict[str, Any]:
    return {
        "final": {"accepted": sum(o.final.terminal == "accepted" for o in outcomes),
                  "handed_back": sum(o.final.terminal == "handed_back" for o in outcomes),
                  "dispositions": dict(sorted(Counter(o.final.disposition for o in outcomes).items()))},
        "escalation": {"reasons": dict(sorted(Counter(o.escalation.reason for o in outcomes
                                                      if o.escalation.reason).items())),
                       "resolved": dict(sorted(Counter(r.eventual_outcome for r in resolutions).items()))},
    }


def _counterfactual_metrics(outcomes: Sequence[LeafOutcome],
                            resolutions: Sequence[EscalationResolution]) -> dict[str, Any]:
    known = [o.counterfactual for o in [*outcomes, *resolutions] if o.counterfactual.frontier_tokens_saved is not None]
    usd = [c.frontier_usd_saved for c in known if c.frontier_usd_saved is not None]
    return {
        "known": len(known),
        "unknown": len(outcomes) + len(resolutions) - len(known),
        "frontier_tokens_saved": sum(c.frontier_tokens_saved for c in known) if known else None,  # type: ignore[misc]
        "frontier_usd_saved": round(sum(usd), 6) if usd else None,
    }


def _usage_metrics(outcomes: Sequence[LeafOutcome]) -> dict[str, Any]:
    return {"wall_ms": sum(o.usage.wall_ms for o in outcomes),
            "generation_tokens": (None if any(o.usage.generation_tokens is None for o in outcomes)
                                  else sum(o.usage.generation_tokens or 0 for o in outcomes))}


def leaf_metrics(signals: Sequence[Signal]) -> dict[str, Any]:
    """Deterministic reduction. Rebuilding from the same anchored prefix yields identical canonical bytes."""
    attempts = [s for s in signals if isinstance(s, AttemptSummary)]
    outcomes = [s for s in signals if isinstance(s, LeafOutcome)]
    resolutions = [s for s in signals if isinstance(s, EscalationResolution)]
    tags = Counter(tag for a in attempts for tag in a.verification.failure_tags)
    return {
        "metrics_version": 1,
        "runs": len(outcomes),
        **_pass_metrics(attempts, outcomes),
        **_outcome_metrics(outcomes, resolutions),
        "failure_tags": dict(sorted(tags.items())),
        "stop_rule": {"triggered": sum(a.verification.triggered for a in attempts)},
        "counterfactual": _counterfactual_metrics(outcomes, resolutions),
        "usage": _usage_metrics(outcomes),
    }


def metrics_digest(metrics: dict[str, Any]) -> str:
    return content_digest(canonical_json(metrics).encode())
