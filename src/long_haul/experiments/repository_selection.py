"""Offline, public-only selection for a predeclared bounded repository pilot.

This is a readback rule, not an executor or a verifier. A trusted caller must
enforce reservations during execution and supply authentic public observations.
The selected candidate still requires independent sealed acceptance.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Literal

from ..resource_policy_models import canonical_json
from ..work.repository_evaluation_models import FrozenRepositoryCandidate
from ..work.repository_models import content_digest

Policy = Literal["phased_no_archive", "phased_archive", "fresh_restart"]
Kind = Literal["initial", "archive_recovery", "fresh_restart"]
State = Literal["pass", "fail", "missing", "error", "cancelled"]


@dataclass(frozen=True)
class Resources:
    """Additive units; wall is elapsed charged time, not necessarily campaign latency."""

    wall: int
    tokens: int
    calls: int

    def __post_init__(self):
        if any(type(x) is not int or x < 0 for x in (self.wall, self.tokens, self.calls)):
            raise ValueError("resources must be nonnegative integers")


@dataclass(frozen=True)
class Slot:
    attempt_id: str
    kind: Kind
    source: str | None
    reserve: Resources


@dataclass(frozen=True)
class SelectionPlan:
    policy: Policy
    slots: tuple[Slot, ...]
    ceiling: Resources
    contract_fingerprint: str


@dataclass(frozen=True)
class PublicObservation:
    attempt_id: str
    state: State
    candidate: FrozenRepositoryCandidate | None
    execution: Resources | None
    coordination: Resources | None


@dataclass(frozen=True)
class SelectionResult:
    plan_fingerprint: str
    selected_attempt: str | None
    candidate: FrozenRepositoryCandidate | None
    observations: tuple[PublicObservation, ...]
    observed_execution: Resources
    observed_coordination: Resources
    unknown_costs: int
    within_budget: bool | None


def _sum(values):
    return Resources(*(sum(getattr(value, key) for value in values) for key in ("wall", "tokens", "calls")))


def _fits(value, limit):
    return all(getattr(value, key) <= getattr(limit, key) for key in ("wall", "tokens", "calls"))


def _require_resources(value):
    if type(value) is not Resources:
        raise ValueError("invalid resources")
    Resources(value.wall, value.tokens, value.calls)


def _validate_plan_header(plan):
    if type(plan) is not SelectionPlan:
        raise ValueError("invalid selection plan")
    if type(plan.policy) is not str or plan.policy not in (
        "phased_no_archive", "phased_archive", "fresh_restart"
    ):
        raise ValueError("invalid selection policy")
    if type(plan.slots) is not tuple or not plan.slots:
        raise ValueError("invalid selection slots")
    if type(plan.contract_fingerprint) is not str or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", plan.contract_fingerprint
    ):
        raise ValueError("invalid contract fingerprint")
    _require_resources(plan.ceiling)


def _validate_slot(slot, policy, seen, initial):
    if type(slot) is not Slot or type(slot.attempt_id) is not str:
        raise ValueError("invalid attempt slot")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", slot.attempt_id) or slot.attempt_id in seen:
        raise ValueError("invalid or duplicate attempt slot")
    _require_resources(slot.reserve)
    if type(slot.kind) is not str or slot.kind not in ("initial", "archive_recovery", "fresh_restart"):
        raise ValueError("invalid attempt kind")
    if slot.kind == "initial":
        if slot.source is not None:
            raise ValueError("initial attempt cannot have a source")
        initial.add(slot.attempt_id)
    else:
        recovery = {"phased_archive": "archive_recovery", "fresh_restart": "fresh_restart"}
        if slot.kind != recovery.get(policy) or type(slot.source) is not str or slot.source not in initial:
            raise ValueError("recovery must match policy and reference an earlier initial attempt")
    seen.add(slot.attempt_id)


def plan_fingerprint(plan: SelectionPlan) -> str:
    """Pin the policy, ordered attempt slots, reservations and aggregate ceiling."""
    _validate_plan_header(plan)
    seen, initial = set(), set()
    for slot in plan.slots:
        _validate_slot(slot, plan.policy, seen, initial)
    if not initial or not _fits(_sum([slot.reserve for slot in plan.slots]), plan.ceiling):
        raise ValueError("attempt reservations exceed the aggregate ceiling")
    return content_digest(canonical_json(asdict(plan)).encode())


def _candidate(row, contract_fingerprint):
    candidate = row.candidate
    if candidate is not None:
        if not isinstance(candidate, FrozenRepositoryCandidate):
            raise ValueError("expected a frozen repository candidate")
        candidate = FrozenRepositoryCandidate.model_validate(candidate.model_dump())
        if candidate.contract_fingerprint != contract_fingerprint:
            raise ValueError("candidate contract differs from the retained plan")
    if row.state == "pass" and candidate is None:
        raise ValueError("a public pass requires a frozen candidate")
    if row.state in ("missing", "error", "cancelled") and candidate is not None:
        raise ValueError("missing or failed execution cannot supply a candidate")
    return candidate


def _observations(plan, observations):
    by_id = {}
    ids = {slot.attempt_id for slot in plan.slots}
    for row in observations:
        if type(row) is not PublicObservation or type(row.attempt_id) is not str:
            raise ValueError("invalid public observation")
        if row.attempt_id not in ids or row.attempt_id in by_id:
            raise ValueError("unknown or duplicate public observation")
        if type(row.state) is not str or row.state not in ("pass", "fail", "missing", "error", "cancelled"):
            raise ValueError("invalid public observation state")
        candidate = _candidate(row, plan.contract_fingerprint)
        for cost in (row.execution, row.coordination):
            if cost is not None:
                _require_resources(cost)
        by_id[row.attempt_id] = PublicObservation(row.attempt_id, row.state, candidate, row.execution, row.coordination)
    if by_id.keys() != ids:
        raise ValueError("every slot needs an explicit observation")
    return tuple(by_id[slot.attempt_id] for slot in plan.slots)


def _account(plan, rows):
    execution = _sum([r.execution for r in rows if r.execution is not None])
    coordination = _sum([r.coordination for r in rows if r.coordination is not None])
    unknown = sum(cost is None for r in rows for cost in (r.execution, r.coordination))
    violation = any(
        not _fits(_sum([cost for cost in (row.execution, row.coordination) if cost is not None]), slot.reserve)
        for slot, row in zip(plan.slots, rows, strict=True)
    ) or not _fits(_sum([execution, coordination]), plan.ceiling)
    within = False if violation else None if unknown else True
    return execution, coordination, unknown, within


def select_repository_candidate(
    plan: SelectionPlan,
    observations: tuple[PublicObservation, ...],
    *,
    expected_plan_fingerprint: str,
) -> SelectionResult:
    """Select the first public pass in pinned order only after complete accounting.

    Each slot requires an explicit observation. Its execution and coordination
    charges jointly consume its reservation, including failed and missing work.
    Unknown costs or a budget violation prevent selection. No evaluator packet
    or sealed result is accepted by this interface.
    """
    pin = plan_fingerprint(plan)
    if pin != expected_plan_fingerprint:
        raise ValueError("selection plan differs from the retained plan")
    rows = _observations(plan, observations)
    execution, coordination, unknown, within = _account(plan, rows)
    selected = next((row for row in rows if row.state == "pass"), None) if within is True else None
    return SelectionResult(pin, selected.attempt_id if selected else None,
                           selected.candidate if selected else None, rows, execution, coordination, unknown, within)
