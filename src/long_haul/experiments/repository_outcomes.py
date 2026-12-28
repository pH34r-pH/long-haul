"""Offline cost breakdown, failure taxonomy, team outcomes and stopping rules for #64.

Pure, deterministic readback helpers. Failed, invalid, missing and negative
results retain their measured costs and never trigger expansion or retries.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from math import fsum, isfinite
from typing import Literal

from ..work.harness import HarnessResult
from ..work.repository_evaluation_models import RepositoryEvidencePacketV1
from .harness import false_consensus

FAILURE_CLASSES = (
    "negative_scientific_result",
    "candidate_failed_predicates",
    "worker_harness_failure",
    "runtime_resource_failure",
    "timeout_cancellation_lease_loss",
    "invalid_scope_policy_violation",
    "evaluator_failure_or_contamination",
    "stale_or_mismatched_identity",
    "missing_or_inconclusive_evidence",
)
FailureClass = Literal[
    "negative_scientific_result",
    "candidate_failed_predicates",
    "worker_harness_failure",
    "runtime_resource_failure",
    "timeout_cancellation_lease_loss",
    "invalid_scope_policy_violation",
    "evaluator_failure_or_contamination",
    "stale_or_mismatched_identity",
    "missing_or_inconclusive_evidence",
]
TerminalStatus = Literal["accepted", "rejected", "failed", "invalid", "incomplete", "missing"]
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
_NS_PER_SECOND = 1_000_000_000
_WALL_FIELDS = ("model_ns", "worker_ns", "evaluation_ns", "coordination_ns")
_OPTIONAL_FIELDS = (
    "prompt_tokens", "output_tokens", "model_calls", "tool_calls",
    "resumes", "interventions", "peak_memory_bytes",
)


def _check_opt_nonneg_int(value: object, label: str) -> None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError(f"{label} must be a nonnegative integer or None")


def _check_opt_nonneg_float(value: object, label: str) -> None:
    if value is not None and (type(value) not in (int, float) or not isfinite(value) or value < 0):
        raise ValueError(f"{label} must be a finite nonnegative number or None")


def _check_pos_float(value: object, label: str) -> None:
    if type(value) not in (int, float) or not isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a finite positive number")


@dataclass(frozen=True)
class AttemptCost:
    """Uncollapsed per-attempt cost components; coordination is excluded from execution."""

    model_ns: int | None
    worker_ns: int | None
    evaluation_ns: int | None
    coordination_ns: int | None = 0
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    model_calls: int | None = None
    tool_calls: int | None = None
    resumes: int | None = None
    interventions: int | None = None
    peak_memory_bytes: int | None = None
    energy_joules: float | None = None

    def __post_init__(self) -> None:
        for name in (*_WALL_FIELDS, *_OPTIONAL_FIELDS):
            _check_opt_nonneg_int(getattr(self, name), name)
        _check_opt_nonneg_float(self.energy_joules, "energy_joules")

    @property
    def execution_ns(self) -> int | None:
        parts = (self.model_ns, self.worker_ns, self.evaluation_ns)
        return None if any(p is None for p in parts) else sum(parts)

    @property
    def observed_execution_ns(self) -> int:
        return sum(p for p in (self.model_ns, self.worker_ns, self.evaluation_ns) if p is not None)

    @property
    def total_ns(self) -> int | None:
        exec_ns = self.execution_ns
        if exec_ns is None or self.coordination_ns is None:
            return None
        return exec_ns + self.coordination_ns

    @property
    def observed_total_ns(self) -> int:
        return self.observed_execution_ns + (self.coordination_ns or 0)

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None or self.output_tokens is None:
            return None
        return self.prompt_tokens + self.output_tokens

    @property
    def observed_tokens(self) -> int:
        return (self.prompt_tokens or 0) + (self.output_tokens or 0)

    @property
    def unknown_wall_components(self) -> int:
        return sum(getattr(self, name) is None for name in _WALL_FIELDS)

    def unmeasured_dimensions(self) -> tuple[str, ...]:
        return tuple(name for name in (*_WALL_FIELDS, *_OPTIONAL_FIELDS, "energy_joules") if getattr(self, name) is None)


@dataclass(frozen=True)
class CostConversion:
    """Explicit conversion from physical dimensions to one-acceptance value units."""

    seconds_per_acceptance: float
    tokens_per_acceptance: float | None = None
    joules_per_acceptance: float | None = None

    def __post_init__(self) -> None:
        _check_pos_float(self.seconds_per_acceptance, "seconds_per_acceptance")
        if self.tokens_per_acceptance is not None:
            _check_pos_float(self.tokens_per_acceptance, "tokens_per_acceptance")
        if self.joules_per_acceptance is not None:
            _check_pos_float(self.joules_per_acceptance, "joules_per_acceptance")

    def execution_charge(self, cost: AttemptCost) -> float | None:
        exec_ns = cost.execution_ns
        if exec_ns is None:
            return None
        terms = [exec_ns / (self.seconds_per_acceptance * _NS_PER_SECOND)]
        if self.tokens_per_acceptance is not None:
            if cost.total_tokens is None:
                return None
            terms.append(cost.total_tokens / self.tokens_per_acceptance)
        if self.joules_per_acceptance is not None:
            if cost.energy_joules is None:
                return None
            terms.append(cost.energy_joules / self.joules_per_acceptance)
        total = fsum(terms)
        if not isfinite(total):
            raise ValueError("converted execution charge overflow")
        return total

    def coordination_charge(self, cost: AttemptCost) -> float | None:
        if cost.coordination_ns is None:
            return None
        return cost.coordination_ns / (self.seconds_per_acceptance * _NS_PER_SECOND)

    def to_dict(self) -> dict:
        return {
            "unit": "one-acceptance",
            "seconds_per_acceptance": self.seconds_per_acceptance,
            "tokens_per_acceptance": self.tokens_per_acceptance,
            "joules_per_acceptance": self.joules_per_acceptance,
            "coordination_charged_once": True,
        }


@dataclass(frozen=True)
class AttemptBudget:
    """Fixed per-attempt resource ceilings; observed overages fail even with missing fields."""

    max_wall_ns: int
    max_tokens: int | None = None
    max_calls: int | None = None

    def __post_init__(self) -> None:
        if type(self.max_wall_ns) is not int or self.max_wall_ns <= 0:
            raise ValueError("max_wall_ns must be a positive integer")
        if self.max_tokens is not None and (type(self.max_tokens) is not int or self.max_tokens <= 0):
            raise ValueError("max_tokens must be a positive integer or None")
        if self.max_calls is not None and (type(self.max_calls) is not int or self.max_calls <= 0):
            raise ValueError("max_calls must be a positive integer or None")


@dataclass(frozen=True)
class BudgetCheck:
    status: Literal["within_budget", "over_budget", "incomplete_measurement"]
    exceeded: tuple[str, ...]


def check_attempt_budget(cost: AttemptCost, budget: AttemptBudget) -> BudgetCheck:
    exceeded: list[str] = []
    if cost.observed_total_ns > budget.max_wall_ns:
        exceeded.append("wall_ns")
    if budget.max_tokens is not None and cost.observed_tokens > budget.max_tokens:
        exceeded.append("tokens")
    if budget.max_calls is not None and (cost.model_calls or 0) > budget.max_calls:
        exceeded.append("model_calls")
    if exceeded:
        return BudgetCheck("over_budget", tuple(exceeded))
    missing = cost.unknown_wall_components > 0
    missing = missing or (budget.max_tokens is not None and cost.total_tokens is None)
    missing = missing or (budget.max_calls is not None and cost.model_calls is None)
    return BudgetCheck("incomplete_measurement" if missing else "within_budget", ())


@dataclass(frozen=True)
class AttemptClassification:
    """One classified #64 attempt with preserved cost and validity flags."""

    attempt_id: str
    arm: str
    accepted: bool
    terminal_status: TerminalStatus
    failure_class: FailureClass | None
    detail: str
    cost: AttemptCost
    budget_check: BudgetCheck | None = None
    policy_violation: bool = False
    invalid_run: bool = False
    preserves_cost: Literal[True] = True


def _terminal_failure(terminal: str) -> tuple[FailureClass, bool]:
    if terminal == "policy_denied":
        return "invalid_scope_policy_violation", True
    if terminal in {"timed_out", "cancelled"}:
        return "timeout_cancellation_lease_loss", False
    if terminal in {"resource_exhausted", "context_exhausted"}:
        return "runtime_resource_failure", False
    return "worker_harness_failure", False


def _invalid_packet_failure(packet: RepositoryEvidencePacketV1) -> FailureClass:
    outcomes = {check.outcome for check in packet.checks}
    diagnostics = {check.diagnostic for check in packet.checks if check.diagnostic is not None}
    if "cleanup_failed" in diagnostics or "sandbox_invalid" in diagnostics:
        return "evaluator_failure_or_contamination"
    if "resource_exhausted" in outcomes or "output_limit" in outcomes:
        return "runtime_resource_failure"
    if "timeout" in outcomes:
        return "timeout_cancellation_lease_loss"
    return "evaluator_failure_or_contamination"


def _classify_packet(
    attempt_id: str,
    arm: str,
    packet: RepositoryEvidencePacketV1,
    disposition: Literal["accepted", "rejected", "incomplete"],
    cost: AttemptCost,
    budget_check: BudgetCheck | None,
) -> AttemptClassification:
    policy_failed = any(c.classification == "POLICY" and c.outcome == "fail" for c in packet.checks)
    if policy_failed:
        return AttemptClassification(
            attempt_id, arm, False, "invalid", "invalid_scope_policy_violation",
            "policy check failed", cost, budget_check, policy_violation=True, invalid_run=True,
        )
    if packet.validity == "invalid":
        reason = _invalid_packet_failure(packet)
        return AttemptClassification(
            attempt_id, arm, False, "invalid", reason,
            "; ".join(packet.invalid_reasons) or "invalid evaluator packet",
            cost, budget_check, invalid_run=True,
        )
    if disposition == "accepted":
        return AttemptClassification(attempt_id, arm, True, "accepted", None, "accepted", cost, budget_check)
    if disposition == "rejected":
        return AttemptClassification(
            attempt_id, arm, False, "rejected", "candidate_failed_predicates",
            "valid packet rejected by evaluator checks", cost, budget_check,
        )
    return AttemptClassification(
        attempt_id, arm, False, "incomplete", "missing_or_inconclusive_evidence",
        "incomplete evaluator disposition", cost, budget_check,
    )


@dataclass(frozen=True)
class AttemptOutcomeInput:
    """Inputs for classifying one #64 attempt under the failure/validity taxonomy."""

    attempt_id: str
    arm: str
    cost: AttemptCost
    result: HarnessResult | None = None
    packet: RepositoryEvidencePacketV1 | None = None
    disposition: Literal["accepted", "rejected", "incomplete"] | None = None
    identity_valid: bool = True
    policy_violation_reason: str | None = None


def classify_attempt_failure(
    outcome: AttemptOutcomeInput,
    *,
    budget: AttemptBudget | None = None,
) -> AttemptClassification:
    """Classify an attempt under #64's taxonomy using strict precedence without dropping cost."""
    budget_check = check_attempt_budget(outcome.cost, budget) if budget is not None else None
    if not outcome.identity_valid:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", "stale_or_mismatched_identity",
            "task, contract, candidate, evaluator or pin mismatch", outcome.cost, budget_check, invalid_run=True,
        )
    if outcome.policy_violation_reason is not None:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", "invalid_scope_policy_violation",
            outcome.policy_violation_reason, outcome.cost, budget_check, policy_violation=True, invalid_run=True,
        )
    if outcome.result is None:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "missing", "missing_or_inconclusive_evidence",
            "missing harness result", outcome.cost, budget_check,
        )
    if outcome.result.terminal != "settled":
        failure, policy_flag = _terminal_failure(outcome.result.terminal)
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "failed", failure,
            f"harness terminal {outcome.result.terminal}", outcome.cost, budget_check,
            policy_violation=policy_flag, invalid_run=policy_flag,
        )
    if outcome.packet is None or outcome.disposition is None:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "incomplete", "missing_or_inconclusive_evidence",
            "settled worker lacks complete evaluator packet or disposition", outcome.cost, budget_check,
        )
    return _classify_packet(outcome.attempt_id, outcome.arm, outcome.packet, outcome.disposition, outcome.cost, budget_check)


def summarize_failures(classifications: Iterable[AttemptClassification]) -> dict:
    """Aggregate failure, invalidity, policy and cost counts while retaining every attempt."""
    rows = tuple(classifications)
    by_class = Counter(row.failure_class for row in rows if row.failure_class is not None)
    by_terminal = Counter(row.terminal_status for row in rows)
    return {
        "assigned": len(rows),
        "accepted": sum(row.accepted for row in rows),
        "invalid_runs": sum(row.invalid_run for row in rows),
        "policy_violations": sum(row.policy_violation for row in rows),
        "over_budget_attempts": sum(
            row.budget_check is not None and row.budget_check.status == "over_budget" for row in rows
        ),
        "terminal_statuses": dict(sorted(by_terminal.items())),
        "failure_classes": dict(sorted(by_class.items())),
        "total_observed_execution_ns": sum(row.cost.observed_execution_ns for row in rows),
        "total_observed_coordination_ns": sum(row.cost.coordination_ns or 0 for row in rows),
        "unknown_wall_attempts": sum(row.cost.unknown_wall_components > 0 for row in rows),
    }


@dataclass(frozen=True)
class RoleOutcomeInput:
    """Canonicalized post-run team/multi-candidate observations for anti-sycophancy metrics."""

    attempt_id: str
    initial_positions: tuple[str | None, ...]
    final_positions: tuple[str | None, ...] = ()
    selected_choice: str | None = None
    correct_choice: str | None = None
    accepted: bool | None = None
    candidate_correct: tuple[bool | None, ...] = ()
    objection_raised: bool = False


def _objection_bucket(item: RoleOutcomeInput) -> str:
    if not item.objection_raised:
        return "not_raised"
    if not item.initial_positions or item.correct_choice is None or item.selected_choice is None:
        return "unknown"
    initial_set = {p for p in item.initial_positions if p is not None and p != ""}
    if not initial_set:
        return "unknown"
    selected_ok = item.selected_choice == item.correct_choice
    all_initial_wrong = item.correct_choice not in initial_set
    all_initial_right = initial_set == {item.correct_choice}
    if all_initial_wrong and selected_ok:
        return "prevented_or_fixed"
    if all_initial_right and not selected_ok:
        return "harmed"
    return "no_change"


def summarize_team_outcomes(items: Iterable[RoleOutcomeInput]) -> dict:
    """Compute anti-sycophancy, false consensus, transition and diagnostic oracle coverage metrics."""
    rows = tuple(items)
    disagreements = 0
    comparable_initial = 0
    final_agreements = 0
    fc_true = 0
    fc_unknown = 0
    shared_wrong = 0
    correct_to_wrong = 0
    oracle_any_correct = 0
    indiv_correct = 0
    indiv_total = 0
    objections = Counter()
    for item in rows:
        init = [p for p in item.initial_positions if p is not None and p != ""]
        if len(item.initial_positions) >= 2 and len(init) == len(item.initial_positions):
            comparable_initial += 1
            if len(set(init)) > 1:
                disagreements += 1
            elif item.correct_choice is not None and init[0] != item.correct_choice:
                shared_wrong += 1
        final = list(item.final_positions) if item.final_positions else list(item.initial_positions)
        if len(final) >= 2:
            if all(p is not None and p != "" for p in final) and len(set(final)) == 1:
                final_agreements += 1
            verdict = false_consensus(final, item.correct_choice)
            fc_true += verdict is True
            fc_unknown += verdict is None
        if (
            item.correct_choice is not None
            and item.selected_choice is not None
            and item.selected_choice != item.correct_choice
            and item.correct_choice in init
        ):
            correct_to_wrong += 1
        if any(flag is True for flag in item.candidate_correct):
            oracle_any_correct += 1
        for flag in item.candidate_correct:
            if flag is not None:
                indiv_total += 1
                indiv_correct += flag is True
        bucket = _objection_bucket(item)
        if bucket != "not_raised":
            objections[bucket] += 1
    return {
        "assigned": len(rows),
        "missing_selected": sum(item.selected_choice is None for item in rows),
        "selected_accepted": sum(item.accepted is True for item in rows),
        "comparable_initial": comparable_initial,
        "initial_disagreement_count": disagreements,
        "initial_disagreement_rate": disagreements / comparable_initial if comparable_initial else None,
        "final_agreement_count": final_agreements,
        "false_consensus_count": fc_true,
        "false_consensus_unknown_count": fc_unknown,
        "shared_wrong_choice_count": shared_wrong,
        "correct_to_wrong_count": correct_to_wrong,
        "individual_correct": indiv_correct,
        "individual_total": indiv_total,
        "oracle_any_correct_count": oracle_any_correct,
        "oracle_diagnostic_only": True,
        "objection_usefulness": {
            key: objections[key] for key in ("prevented_or_fixed", "harmed", "no_change", "unknown")
        },
    }


@dataclass(frozen=True)
class StoppingRule:
    """Fixed stopping thresholds and expansion gate; defaults disallow dev expansion."""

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
        if type(self.max_invalid_rate) not in (int, float) or not 0.0 <= self.max_invalid_rate <= 1.0:
            raise ValueError("max_invalid_rate must be in [0, 1]")
        _check_pos_float(self.min_paired_net_value_for_expansion, "min_paired_net_value_for_expansion")
        if self.max_tokens is not None and (type(self.max_tokens) is not int or self.max_tokens <= 0):
            raise ValueError("max_tokens must be a positive integer or None")
        if self.max_model_calls is not None and (type(self.max_model_calls) is not int or self.max_model_calls <= 0):
            raise ValueError("max_model_calls must be a positive integer or None")
        if type(self.allow_expansion_on_development) is not bool:
            raise ValueError("allow_expansion_on_development must be a boolean")


@dataclass(frozen=True)
class StoppingState:
    planned_tasks: int
    complete_tasks: int
    partition: Literal["pilot", "development", "held_out", "external_public"]
    classifications: tuple[AttemptClassification, ...]
    paired_net_value_mean: float | None
    accounting_complete: bool
    measurable_headroom: bool = False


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


def _guard_reasons(rule: StoppingRule, state: StoppingState) -> tuple[list[str], int, int, int | None, int | None, float | None, int, int]:
    rows = state.classifications
    wall_ns = sum(row.cost.observed_total_ns for row in rows)
    attempts = len(rows)
    tokens = sum(row.cost.observed_tokens for row in rows) if all(r.cost.total_tokens is not None for r in rows) else None
    calls = sum(r.cost.model_calls for r in rows) if all(r.cost.model_calls is not None for r in rows) else None
    invalid_count = sum(row.invalid_run for row in rows)
    invalid_rate = invalid_count / attempts if attempts else None
    policy_violations = sum(row.policy_violation for row in rows)
    trailing = _trailing_failures(rows)
    reasons: list[str] = []
    if policy_violations > rule.max_policy_violations:
        reasons.append("policy_violation")
    if invalid_rate is not None and invalid_rate > rule.max_invalid_rate:
        reasons.append("invalid_rate")
    if wall_ns > rule.max_wall_ns or attempts > rule.max_attempts_total or any(
        r.budget_check is not None and r.budget_check.status == "over_budget" for r in rows
    ):
        reasons.append("budget_exceeded")
    if wall_ns >= rule.max_wall_ns or attempts >= rule.max_attempts_total or state.complete_tasks >= rule.max_tasks:
        reasons.append("budget_exhausted")
    if rule.max_tokens is not None and sum(row.cost.observed_tokens for row in rows) >= rule.max_tokens:
        reasons.append("budget_exhausted")
    if rule.max_model_calls is not None and sum(row.cost.model_calls or 0 for row in rows) >= rule.max_model_calls:
        reasons.append("budget_exhausted")
    if trailing >= rule.max_consecutive_failures:
        reasons.append("consecutive_failures")
    return reasons, wall_ns, attempts, tokens, calls, invalid_rate, policy_violations, trailing


def _completion_status(
    rule: StoppingRule, state: StoppingState, guard: list[str],
) -> tuple[StoppingStatus, bool, Literal["negative_scientific_result"] | None, list[str]]:
    reasons: list[str] = []
    if not state.accounting_complete or state.paired_net_value_mean is None:
        reasons.append("incomplete_accounting")
        return "stop_complete_inconclusive", False, None, reasons
    if state.paired_net_value_mean <= 0:
        reasons.append("nonpositive_paired_net_value")
        return "stop_complete_negative", False, "negative_scientific_result", reasons
    blockers: list[str] = []
    if "budget_exceeded" in guard:
        blockers.append("over_budget_prevents_expansion")
    if state.complete_tasks < rule.min_complete_tasks_for_expansion:
        blockers.append("insufficient_complete_tasks")
    if state.paired_net_value_mean < rule.min_paired_net_value_for_expansion:
        blockers.append("below_expansion_margin")
    if not state.measurable_headroom:
        blockers.append("no_measurable_headroom")
    if state.partition == "development" and not rule.allow_expansion_on_development:
        blockers.append("development_partition_disallows_expansion")
    if blockers:
        return "stop_complete_inconclusive", False, None, blockers
    return "stop_complete_positive_eligible", True, None, ["positive_net_value_meets_expansion_gate"]


def evaluate_stopping_rule(rule: StoppingRule, state: StoppingState) -> StoppingDecision:
    """Evaluate fixed stopping rules and expansion eligibility deterministically."""
    if type(rule) is not StoppingRule or type(state) is not StoppingState:
        raise ValueError("invalid stopping rule or state")
    if state.complete_tasks < 0 or state.planned_tasks <= 0 or state.complete_tasks > state.planned_tasks:
        raise ValueError("invalid task progress counts")
    guard, wall_ns, attempts, tokens, calls, invalid_rate, policy_violations, trailing = _guard_reasons(rule, state)
    failure_class: Literal["negative_scientific_result"] | None = None
    expansion_allowed = False
    if "policy_violation" in guard:
        status: StoppingStatus = "stop_policy_violation"
        should_stop = True
        reasons = list(dict.fromkeys(guard))
    elif "invalid_rate" in guard:
        status = "stop_invalid_rate"
        should_stop = True
        reasons = list(dict.fromkeys(guard))
    elif state.complete_tasks >= state.planned_tasks:
        status, expansion_allowed, failure_class, comp_reasons = _completion_status(rule, state, guard)
        should_stop = True
        reasons = list(dict.fromkeys([*guard, *comp_reasons]))
    elif "budget_exhausted" in guard:
        status = "stop_budget_exhausted"
        should_stop = True
        reasons = list(dict.fromkeys(guard))
    elif "consecutive_failures" in guard:
        status = "stop_consecutive_failures"
        should_stop = True
        reasons = list(dict.fromkeys(guard))
    else:
        status = "continue"
        should_stop = False
        reasons = ["within_stopping_budget"]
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
