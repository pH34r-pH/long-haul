"""Offline stopping rules and unified #64 outcome readback exports.

Pure, deterministic readback helpers. Failed, invalid, missing and negative
results retain their measured costs and never trigger expansion or retries.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isclose, isfinite
from statistics import mean
from typing import Literal

from .harness import paired_synergy
from .repository_accounting import AccountedAttempt, RepositoryAccounting
from .repository_classification import (
    FAILURE_CLASSES,
    AttemptClassification,
    AttemptOutcomeInput,
    FailureClass,
    RoleOutcomeInput,
    TerminalStatus,
    classify_attempt_failure,
    summarize_failures,
    summarize_team_outcomes,
)
from .repository_costs import (
    AttemptBudget,
    AttemptCost,
    BudgetCheck,
    CostConversion,
    _check_pos_float,
    check_attempt_budget,
)

__all__ = [
    "FAILURE_CLASSES",
    "PARTITIONS",
    "AttemptBudget",
    "AttemptClassification",
    "AttemptCost",
    "AttemptOutcomeInput",
    "BudgetCheck",
    "CostConversion",
    "FailureClass",
    "RoleOutcomeInput",
    "StoppingDecision",
    "StoppingRule",
    "StoppingState",
    "StoppingStatus",
    "TerminalStatus",
    "check_attempt_budget",
    "classify_attempt_failure",
    "evaluate_stopping_rule",
    "summarize_failures",
    "summarize_team_outcomes",
]

StoppingStatus = Literal[
    "continue",
    "stop_budget_exhausted",
    "stop_consecutive_failures",
    "stop_invalid_rate",
    "stop_policy_violation",
    "stop_complete_negative",
    "stop_complete_inconclusive",
    "stop_complete_positive_eligible",
]
PARTITIONS = ("pilot", "development", "held_out", "external_public")
_ARMS = ("A", "B", "E")


def _is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _close_float(left: float, right: float) -> bool:
    return isclose(left, right, rel_tol=1e-9, abs_tol=1e-12)


@dataclass(frozen=True)
class StoppingRule:
    """Fixed stopping thresholds and expansion gate; dev/pilot expansion is disallowed."""

    max_tasks: int
    max_attempts_total: int
    max_wall_ns: int
    max_consecutive_failures: int
    max_invalid_rate: float
    min_complete_tasks_for_expansion: int
    min_paired_net_value_for_expansion: float
    max_tokens: int | None = None
    max_model_calls: int | None = None
    max_policy_violations: int = 0
    allow_expansion_on_development: bool = False

    def __post_init__(self) -> None:
        for key in (
            "max_tasks", "max_attempts_total", "max_wall_ns",
            "max_consecutive_failures", "min_complete_tasks_for_expansion",
        ):
            if type(getattr(self, key)) is not int or getattr(self, key) <= 0:
                raise ValueError(f"{key} must be a positive integer")
        if type(self.max_policy_violations) is not int or self.max_policy_violations < 0:
            raise ValueError("max_policy_violations must be a nonnegative integer")
        if not _is_finite_number(self.max_invalid_rate) or not 0.0 <= self.max_invalid_rate <= 1.0:
            raise ValueError("max_invalid_rate must be a finite number in [0, 1]")
        _check_pos_float(self.min_paired_net_value_for_expansion, "min_paired_net_value_for_expansion")
        if self.max_tokens is not None and (type(self.max_tokens) is not int or self.max_tokens <= 0):
            raise ValueError("max_tokens must be a positive integer or None")
        if self.max_model_calls is not None and (type(self.max_model_calls) is not int or self.max_model_calls <= 0):
            raise ValueError("max_model_calls must be a positive integer or None")
        if self.allow_expansion_on_development is not False:
            raise ValueError("development expansion is not permitted")


@dataclass(frozen=True)
class StoppingState:
    planned_tasks: int
    complete_tasks: int
    partition: Literal["pilot", "development", "held_out", "external_public"]
    classifications: tuple[AttemptClassification, ...]
    paired_net_value_mean: float | None
    accounting_complete: bool
    measurable_headroom: bool = False
    task_accounting: tuple[RepositoryAccounting, ...] = ()


@dataclass(frozen=True)
class StoppingDecision:
    status: StoppingStatus
    should_stop: bool
    expansion_allowed: bool
    reasons: tuple[str, ...]
    failure_class: Literal["negative_scientific_result"] | None
    consumed_wall_ns: int
    remaining_wall_ns: int
    consumed_attempts: int
    remaining_attempts: int
    consumed_tokens: int | None
    consumed_calls: int | None
    invalid_rate: float | None
    policy_violations: int
    consecutive_failures: int


def _trailing_failures(rows: tuple[AttemptClassification, ...]) -> int:
    count = 0
    for row in reversed(rows):
        if row.accepted:
            break
        count += 1
    return count


def _validate_accounting_tuple(accts: object) -> None:
    if type(accts) is not tuple or any(type(a) is not RepositoryAccounting for a in accts):
        raise ValueError("task_accounting must be a tuple of RepositoryAccounting")
    if len({a.contract_fingerprint for a in accts}) != len(accts):
        raise ValueError("duplicate task contract_fingerprint in task_accounting")
    seen_ids: set[str] = set()
    for acct in accts:
        for row in acct.rows:
            if row.attempt_id in seen_ids:
                raise ValueError("duplicate attempt_id in task_accounting")
            seen_ids.add(row.attempt_id)


def _validate_task_counts(state: StoppingState) -> None:
    if type(state.planned_tasks) is not int or state.planned_tasks <= 0:
        raise ValueError("invalid task progress counts")
    if type(state.complete_tasks) is not int or not 0 <= state.complete_tasks <= state.planned_tasks:
        raise ValueError("invalid task progress counts")


def _validate_classifications(rows: object) -> None:
    if type(rows) is not tuple or any(type(r) is not AttemptClassification for r in rows):
        raise ValueError("classifications must be a tuple of AttemptClassification")
    if len({r.attempt_id for r in rows}) != len(rows):
        raise ValueError("duplicate attempt_id in classifications")


def _validate_stopping_inputs(rule: StoppingRule, state: StoppingState) -> None:
    if type(rule) is not StoppingRule or type(state) is not StoppingState:
        raise ValueError("invalid stopping rule or state")
    if state.partition not in PARTITIONS:
        raise ValueError("invalid benchmark partition")
    _validate_task_counts(state)
    if state.paired_net_value_mean is not None and not _is_finite_number(state.paired_net_value_mean):
        raise ValueError("paired_net_value_mean must be a finite number or None")
    if type(state.accounting_complete) is not bool or type(state.measurable_headroom) is not bool:
        raise ValueError("stopping state flags must be booleans")
    _validate_classifications(state.classifications)
    _validate_accounting_tuple(state.task_accounting)


def _has_incomplete_measurement(rule: StoppingRule, rows: tuple[AttemptClassification, ...]) -> bool:
    for row in rows:
        if row.terminal_status in {"missing", "incomplete"} or row.cost.unknown_wall_components > 0:
            return True
        if rule.max_tokens is not None and row.cost.total_tokens is None:
            return True
        if rule.max_model_calls is not None and row.cost.model_calls is None:
            return True
        if row.budget_check is not None and row.budget_check.status == "incomplete_measurement":
            return True
    return False


def _valid_row_cost(row: AccountedAttempt, cls: AttemptClassification) -> bool:
    if row.cost is None or not _is_finite_number(row.cost) or row.cost < 0:
        return False
    if row.arm != "E":
        return row.coordination_cost is None
    return (
        row.coordination_cost is not None
        and _is_finite_number(row.coordination_cost)
        and row.coordination_cost >= 0
        and cls.cost.coordination_ns is not None
    )


def _row_matches_classification(row: AccountedAttempt, cls: AttemptClassification | None) -> bool:
    if cls is None or cls.arm != row.arm or cls.terminal_status != row.state or cls.accepted != (row.state == "accepted"):
        return False
    if row.state not in {"accepted", "rejected"} or row.terminal != "settled":
        return False
    if row.result_pin is None or row.packet_pin is None or cls.invalid_run or cls.policy_violation:
        return False
    return _valid_row_cost(row, cls)


def _collect_task_replicates(
    acct: RepositoryAccounting,
    by_id: dict[str, AttemptClassification],
) -> tuple[dict[str, dict[str, float]], dict[str, float]] | None:
    reps_by_arm: dict[str, dict[str, float]] = {}
    coord_by_rep: dict[str, float] = {}
    for row in acct.rows:
        if not _row_matches_classification(row, by_id.get(row.attempt_id)):
            return None
        arm_map = reps_by_arm.setdefault(row.arm, {})
        if row.replicate in arm_map:
            return None
        arm_map[row.replicate] = float(row.state == "accepted") - float(row.cost)
        if row.arm == "E":
            coord_by_rep[row.replicate] = float(row.coordination_cost)
    return reps_by_arm, coord_by_rep


def _recomputed_task_synergy(
    task: str,
    reps_by_arm: dict[str, dict[str, float]],
    coord_by_rep: dict[str, float],
    replicates: set[str],
) -> float:
    return paired_synergy(
        {(task, r): reps_by_arm["E"][r] for r in replicates},
        {(task, r): reps_by_arm["A"][r] for r in replicates},
        {(task, r): reps_by_arm["B"][r] for r in replicates},
        {(task, r): coord_by_rep[r] for r in replicates},
    )


def _verify_single_task_accounting(acct: RepositoryAccounting, by_id: dict[str, AttemptClassification]) -> float | None:
    if not acct.rows or tuple(a.arm for a in acct.arms) != _ARMS:
        return None
    collected = _collect_task_replicates(acct, by_id)
    if collected is None:
        return None
    reps_by_arm, coord_by_rep = collected
    if set(reps_by_arm) != set(_ARMS):
        return None
    replicates = set(reps_by_arm["A"])
    if not replicates or any(set(reps_by_arm[a]) != replicates for a in _ARMS) or set(coord_by_rep) != replicates:
        return None
    recomputed = _recomputed_task_synergy(acct.contract_fingerprint, reps_by_arm, coord_by_rep, replicates)
    if acct.paired_net_value is None or not _is_finite_number(acct.paired_net_value):
        return None
    return recomputed if _close_float(recomputed, acct.paired_net_value) else None


def _verify_accounting(state: StoppingState) -> tuple[float | None, list[str]]:
    if not state.task_accounting:
        return None, ["missing_verified_accounting"]
    if len(state.task_accounting) != state.complete_tasks or state.complete_tasks != state.planned_tasks:
        return None, ["incomplete_task_accounting"]
    by_id = {row.attempt_id: row for row in state.classifications}
    acct_ids = {row.attempt_id for acct in state.task_accounting for row in acct.rows}
    if acct_ids != set(by_id):
        return None, ["unmatched_accounting_evidence"]
    task_values: list[float] = []
    for acct in state.task_accounting:
        value = _verify_single_task_accounting(acct, by_id)
        if value is None:
            return None, ["incomplete_or_invalid_task_accounting"]
        task_values.append(value)
    verified_mean = mean(task_values)
    return (verified_mean, []) if isfinite(verified_mean) else (None, ["nonfinite_accounting_value"])


def _summarize_usage(rows: tuple[AttemptClassification, ...]) -> tuple[int, int, int | None, int | None]:
    obs_tokens = sum(row.cost.observed_tokens for row in rows)
    obs_calls = sum(row.cost.model_calls or 0 for row in rows)
    tokens = obs_tokens if all(r.cost.total_tokens is not None for r in rows) else None
    calls = obs_calls if all(r.cost.model_calls is not None for r in rows) else None
    return obs_tokens, obs_calls, tokens, calls


def _is_budget_exceeded(
    rule: StoppingRule,
    state: StoppingState,
    wall_ns: int,
    obs_tokens: int,
    obs_calls: int,
) -> bool:
    rows = state.classifications
    return (
        wall_ns > rule.max_wall_ns
        or len(rows) > rule.max_attempts_total
        or state.complete_tasks > rule.max_tasks
        or (rule.max_tokens is not None and obs_tokens > rule.max_tokens)
        or (rule.max_model_calls is not None and obs_calls > rule.max_model_calls)
        or any(r.budget_check is not None and r.budget_check.status == "over_budget" for r in rows)
    )


def _is_budget_exhausted(
    rule: StoppingRule,
    state: StoppingState,
    wall_ns: int,
    obs_tokens: int,
    obs_calls: int,
) -> bool:
    return (
        wall_ns >= rule.max_wall_ns
        or len(state.classifications) >= rule.max_attempts_total
        or state.complete_tasks >= rule.max_tasks
        or (rule.max_tokens is not None and obs_tokens >= rule.max_tokens)
        or (rule.max_model_calls is not None and obs_calls >= rule.max_model_calls)
    )


def _guard_reasons(rule: StoppingRule, state: StoppingState) -> tuple[list[str], int, int, int | None, int | None, float | None, int, int]:
    rows = state.classifications
    wall_ns = sum(row.cost.observed_total_ns for row in rows)
    attempts = len(rows)
    obs_tokens, obs_calls, tokens, calls = _summarize_usage(rows)
    invalid_rate = sum(row.invalid_run for row in rows) / attempts if attempts else None
    policy_violations = sum(row.policy_violation for row in rows)
    trailing = _trailing_failures(rows)
    reasons: list[str] = []
    if policy_violations > rule.max_policy_violations:
        reasons.append("policy_violation")
    if invalid_rate is not None and invalid_rate > rule.max_invalid_rate:
        reasons.append("invalid_rate")
    if _is_budget_exceeded(rule, state, wall_ns, obs_tokens, obs_calls):
        reasons.append("budget_exceeded")
    if _is_budget_exhausted(rule, state, wall_ns, obs_tokens, obs_calls):
        reasons.append("budget_exhausted")
    if trailing >= rule.max_consecutive_failures:
        reasons.append("consecutive_failures")
    return reasons, wall_ns, attempts, tokens, calls, invalid_rate, policy_violations, trailing


def _partition_blocker(partition: str) -> str | None:
    if partition == "pilot":
        return "pilot_partition_disallows_expansion"
    if partition == "development":
        return "development_partition_disallows_expansion"
    if partition not in {"held_out", "external_public"}:
        return "partition_disallows_expansion"
    return None


def _expansion_blockers(
    rule: StoppingRule,
    state: StoppingState,
    guard: list[str],
    effective_mean: float,
    mismatch: bool,
    acct_blockers: list[str],
) -> list[str]:
    blockers = list(acct_blockers)
    if mismatch:
        blockers.append("accounting_value_mismatch")
    if _has_incomplete_measurement(rule, state.classifications):
        blockers.append("incomplete_measurement")
    if "budget_exceeded" in guard:
        blockers.append("over_budget_prevents_expansion")
    if state.complete_tasks < rule.min_complete_tasks_for_expansion:
        blockers.append("insufficient_complete_tasks")
    if effective_mean < rule.min_paired_net_value_for_expansion:
        blockers.append("below_expansion_margin")
    if not state.measurable_headroom:
        blockers.append("no_measurable_headroom")
    part_blocker = _partition_blocker(state.partition)
    if part_blocker is not None:
        blockers.append(part_blocker)
    return blockers


def _completion_status(
    rule: StoppingRule, state: StoppingState, guard: list[str],
) -> tuple[StoppingStatus, bool, Literal["negative_scientific_result"] | None, list[str]]:
    if not state.accounting_complete or state.paired_net_value_mean is None or not state.classifications:
        return "stop_complete_inconclusive", False, None, ["incomplete_accounting"]
    verified_mean, acct_blockers = _verify_accounting(state)
    effective_mean = verified_mean if verified_mean is not None else state.paired_net_value_mean
    mismatch = verified_mean is not None and not _close_float(verified_mean, state.paired_net_value_mean)
    if effective_mean <= 0:
        reasons = ["nonpositive_paired_net_value"]
        if mismatch:
            reasons.append("accounting_value_mismatch")
        return "stop_complete_negative", False, "negative_scientific_result", reasons
    blockers = _expansion_blockers(rule, state, guard, effective_mean, mismatch, acct_blockers)
    if blockers:
        return "stop_complete_inconclusive", False, None, blockers
    return "stop_complete_positive_eligible", True, None, ["positive_net_value_meets_expansion_gate"]


def evaluate_stopping_rule(rule: StoppingRule, state: StoppingState) -> StoppingDecision:
    """Evaluate fixed stopping rules and expansion eligibility deterministically."""
    _validate_stopping_inputs(rule, state)
    guard, wall_ns, attempts, tokens, calls, invalid_rate, policy_violations, trailing = _guard_reasons(rule, state)
    failure_class: Literal["negative_scientific_result"] | None = None
    expansion_allowed = False
    if "policy_violation" in guard:
        status: StoppingStatus = "stop_policy_violation"
        should_stop, reasons = True, list(dict.fromkeys(guard))
    elif "invalid_rate" in guard:
        status, should_stop, reasons = "stop_invalid_rate", True, list(dict.fromkeys(guard))
    elif state.complete_tasks >= state.planned_tasks:
        status, expansion_allowed, failure_class, comp_reasons = _completion_status(rule, state, guard)
        should_stop, reasons = True, list(dict.fromkeys([*guard, *comp_reasons]))
    elif "budget_exceeded" in guard or "budget_exhausted" in guard:
        status, should_stop, reasons = "stop_budget_exhausted", True, list(dict.fromkeys(guard))
    elif "consecutive_failures" in guard:
        status, should_stop, reasons = "stop_consecutive_failures", True, list(dict.fromkeys(guard))
    else:
        status, should_stop, reasons = "continue", False, ["within_stopping_budget"]
    return StoppingDecision(
        status=status,
        should_stop=should_stop,
        expansion_allowed=expansion_allowed,
        reasons=tuple(reasons),
        failure_class=failure_class,
        consumed_wall_ns=wall_ns,
        remaining_wall_ns=max(0, rule.max_wall_ns - wall_ns),
        consumed_attempts=attempts,
        remaining_attempts=max(0, rule.max_attempts_total - attempts),
        consumed_tokens=tokens,
        consumed_calls=calls,
        invalid_rate=invalid_rate,
        policy_violations=policy_violations,
        consecutive_failures=trailing,
    )
