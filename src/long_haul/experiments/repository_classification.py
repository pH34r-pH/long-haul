"""Offline failure taxonomy, attempt classification and team outcomes for #64."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from ..work.harness import HarnessResult
from ..work.repository_evaluation_models import RepositoryEvidencePacketV1
from ..work.repository_models import DigestReference
from .harness import false_consensus
from .repository_costs import (
    AttemptBudget,
    AttemptCost,
    BudgetCheck,
    check_attempt_budget,
)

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
_DISPOSITIONS = ("accepted", "rejected", "incomplete")


def _valid_position(value: object) -> bool:
    return type(value) is str and bool(value.strip())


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

    def __post_init__(self) -> None:
        if type(self.attempt_id) is not str or not self.attempt_id.strip():
            raise ValueError("attempt_id must be a nonempty string")
        if type(self.arm) is not str or not self.arm.strip():
            raise ValueError("arm must be a nonempty string")
        if type(self.cost) is not AttemptCost:
            raise ValueError("cost must be an AttemptCost")
        for flag in ("accepted", "policy_violation", "invalid_run"):
            if type(getattr(self, flag)) is not bool:
                raise ValueError(f"{flag} must be a boolean")
        if self.budget_check is not None and type(self.budget_check) is not BudgetCheck:
            raise ValueError("budget_check must be a BudgetCheck or None")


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


def _packet_policy_failed(packet: RepositoryEvidencePacketV1 | None) -> bool:
    return packet is not None and any(c.classification == "POLICY" and c.outcome == "fail" for c in packet.checks)


def _has_policy_violation(outcome: AttemptOutcomeInput) -> bool:
    if outcome.policy_violation_reason is not None:
        return True
    if outcome.result is not None and outcome.result.terminal == "policy_denied":
        return True
    return _packet_policy_failed(outcome.packet)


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


def _binding_error(outcome: AttemptOutcomeInput) -> str | None:
    result, packet = outcome.result, outcome.packet
    if result is not None and result.attempt.attempt_id != outcome.attempt_id:
        return "result attempt_id does not match classification attempt_id"
    if packet is None:
        return None
    if result is None:
        return "evaluator packet provided without harness result"
    if packet.evidence.attempt_id != outcome.attempt_id:
        return "packet attempt_id does not match classification attempt_id"
    if packet.evidence.contract_id != result.attempt.contract_id:
        return "packet contract_id does not match result contract_id"
    if packet.candidate.contract_fingerprint != packet.contract_fingerprint:
        return "packet candidate contract fingerprint mismatch"
    if result.terminal == "settled":
        expected = DigestReference(reference="artifact:frozen-worker-candidate", digest=packet.candidate.fingerprint)
        if result.candidate_disposition != "frozen" or result.candidate != expected:
            return "result candidate does not match frozen evaluator packet candidate"
    return None


def _classify_packet(outcome: AttemptOutcomeInput, budget_check: BudgetCheck | None) -> AttemptClassification:
    packet = outcome.packet
    assert packet is not None
    if _packet_policy_failed(packet):
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", "invalid_scope_policy_violation",
            "policy check failed", outcome.cost, budget_check, policy_violation=True, invalid_run=True,
        )
    if outcome.disposition is None:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "incomplete", "missing_or_inconclusive_evidence",
            "settled worker lacks complete evaluator disposition", outcome.cost, budget_check,
        )
    if outcome.disposition not in _DISPOSITIONS:
        raise ValueError(f"invalid disposition: {outcome.disposition!r}")
    if packet.validity == "invalid" or any(c.outcome not in {"pass", "fail"} for c in packet.checks):
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", _invalid_packet_failure(packet),
            "; ".join(packet.invalid_reasons) or "invalid evaluator packet",
            outcome.cost, budget_check, invalid_run=True,
        )
    expected = "incomplete" if not packet.checks else (
        "rejected" if any(c.outcome == "fail" for c in packet.checks) else "accepted"
    )
    if outcome.disposition != expected:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", "stale_or_mismatched_identity",
            f"disposition {outcome.disposition!r} contradicts packet predicates ({expected})",
            outcome.cost, budget_check, invalid_run=True,
        )
    if expected == "accepted":
        return AttemptClassification(outcome.attempt_id, outcome.arm, True, "accepted", None, "accepted", outcome.cost, budget_check)
    if expected == "rejected":
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "rejected", "candidate_failed_predicates",
            "valid packet rejected by evaluator checks", outcome.cost, budget_check,
        )
    return AttemptClassification(
        outcome.attempt_id, outcome.arm, False, "incomplete", "missing_or_inconclusive_evidence",
        "incomplete evaluator disposition", outcome.cost, budget_check,
    )


def classify_attempt_failure(
    outcome: AttemptOutcomeInput,
    *,
    budget: AttemptBudget | None = None,
) -> AttemptClassification:
    """Classify an attempt under #64's taxonomy using strict precedence without dropping cost."""
    if type(outcome.identity_valid) is not bool:
        raise ValueError("identity_valid must be a boolean")
    if outcome.policy_violation_reason is not None and not _valid_position(outcome.policy_violation_reason):
        raise ValueError("policy_violation_reason must be a nonempty string or None")
    budget_check = check_attempt_budget(outcome.cost, budget) if budget is not None else None
    policy_seen = _has_policy_violation(outcome)
    if not outcome.identity_valid:
        detail = "task, contract, candidate, evaluator or pin mismatch"
        if policy_seen:
            detail += "; policy violation also observed"
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", "stale_or_mismatched_identity",
            detail, outcome.cost, budget_check, policy_violation=policy_seen, invalid_run=True,
        )
    binding_issue = _binding_error(outcome)
    if binding_issue is not None:
        detail = f"{binding_issue}; policy violation also observed" if policy_seen else binding_issue
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", "stale_or_mismatched_identity",
            detail, outcome.cost, budget_check, policy_violation=policy_seen, invalid_run=True,
        )
    if outcome.policy_violation_reason is not None:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "invalid", "invalid_scope_policy_violation",
            outcome.policy_violation_reason, outcome.cost, budget_check, policy_violation=True, invalid_run=True,
        )
    if outcome.result is None:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "missing", "missing_or_inconclusive_evidence",
            "missing harness result", outcome.cost, budget_check, policy_violation=policy_seen, invalid_run=policy_seen,
        )
    if outcome.result.terminal != "settled":
        failure, policy_flag = _terminal_failure(outcome.result.terminal)
        if policy_seen:
            failure, policy_flag = "invalid_scope_policy_violation", True
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "failed", failure,
            f"harness terminal {outcome.result.terminal}", outcome.cost, budget_check,
            policy_violation=policy_flag, invalid_run=policy_flag,
        )
    if outcome.packet is None:
        return AttemptClassification(
            outcome.attempt_id, outcome.arm, False, "incomplete", "missing_or_inconclusive_evidence",
            "settled worker lacks complete evaluator packet", outcome.cost, budget_check,
        )
    return _classify_packet(outcome, budget_check)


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

    def __post_init__(self) -> None:
        if not _valid_position(self.attempt_id):
            raise ValueError("attempt_id must be a nonempty string")
        if type(self.initial_positions) is not tuple or type(self.final_positions) is not tuple:
            raise ValueError("positions must be tuples")
        if type(self.objection_raised) is not bool:
            raise ValueError("objection_raised must be a boolean")
        if self.accepted is not None and type(self.accepted) is not bool:
            raise ValueError("accepted must be a boolean or None")
        if type(self.candidate_correct) is not tuple or any(
            flag is not None and type(flag) is not bool for flag in self.candidate_correct
        ):
            raise ValueError("candidate_correct entries must be booleans or None")


def _complete_positions(item: RoleOutcomeInput) -> bool:
    return (
        len(item.initial_positions) >= 2
        and len(item.final_positions) == len(item.initial_positions)
        and all(_valid_position(p) for p in item.initial_positions)
        and all(_valid_position(p) for p in item.final_positions)
    )


def _objection_bucket(item: RoleOutcomeInput) -> str:
    if not item.objection_raised:
        return "not_raised"
    if not _complete_positions(item) or not _valid_position(item.correct_choice) or not _valid_position(item.selected_choice):
        return "unknown"
    initial_set = set(item.initial_positions)
    selected_ok = item.selected_choice == item.correct_choice
    if item.correct_choice not in initial_set and selected_ok:
        return "prevented_or_fixed"
    if initial_set == {item.correct_choice} and not selected_ok:
        return "harmed"
    return "no_change"


def _initial_outcome_flags(item: RoleOutcomeInput, correct: str | None) -> tuple[bool, int, int]:
    if len(item.initial_positions) < 2 or not all(_valid_position(p) for p in item.initial_positions):
        return False, 0, 0
    if len(set(item.initial_positions)) > 1:
        return True, 1, 0
    return True, 0, int(correct is not None and item.initial_positions[0] != correct)


def _final_consensus_flags(item: RoleOutcomeInput, correct: str | None) -> tuple[int, int, int]:
    if not _complete_positions(item):
        return 0, 0, 1
    verdict = false_consensus(list(item.final_positions), correct)
    return int(len(set(item.final_positions)) == 1), int(verdict is True), int(verdict is None)


def _is_correct_to_wrong(item: RoleOutcomeInput, init_complete: bool, correct: str | None) -> bool:
    return (
        init_complete
        and correct is not None
        and _valid_position(item.selected_choice)
        and item.selected_choice != correct
        and correct in item.initial_positions
    )


def _tally_team_item(counts: Counter[str], objections: Counter[str], item: RoleOutcomeInput) -> None:
    correct = item.correct_choice if _valid_position(item.correct_choice) else None
    init_complete, disagreement, shared_wrong = _initial_outcome_flags(item, correct)
    final_agree, fc_true, fc_unknown = _final_consensus_flags(item, correct)
    counts["comparable_initial"] += int(init_complete)
    counts["disagreements"] += disagreement
    counts["shared_wrong"] += shared_wrong
    counts["final_agreements"] += final_agree
    counts["fc_true"] += fc_true
    counts["fc_unknown"] += fc_unknown
    counts["correct_to_wrong"] += int(_is_correct_to_wrong(item, init_complete, correct))
    counts["oracle_any_correct"] += int(any(flag is True for flag in item.candidate_correct))
    counts["indiv_total"] += sum(flag is not None for flag in item.candidate_correct)
    counts["indiv_correct"] += sum(flag is True for flag in item.candidate_correct)
    bucket = _objection_bucket(item)
    if bucket != "not_raised":
        objections[bucket] += 1


def summarize_team_outcomes(items: Iterable[RoleOutcomeInput]) -> dict:
    """Compute anti-sycophancy, false consensus, transition and diagnostic oracle coverage metrics."""
    rows = tuple(items)
    if len({item.attempt_id for item in rows}) != len(rows):
        raise ValueError("duplicate attempt_id in team outcomes")
    counts: Counter[str] = Counter()
    objections: Counter[str] = Counter()
    for item in rows:
        _tally_team_item(counts, objections, item)
    comparable_initial = counts["comparable_initial"]
    return {
        "assigned": len(rows),
        "missing_selected": sum(not _valid_position(item.selected_choice) for item in rows),
        "selected_accepted": sum(item.accepted is True for item in rows),
        "comparable_initial": comparable_initial,
        "initial_disagreement_count": counts["disagreements"],
        "initial_disagreement_rate": counts["disagreements"] / comparable_initial if comparable_initial else None,
        "final_agreement_count": counts["final_agreements"],
        "false_consensus_count": counts["fc_true"],
        "false_consensus_unknown_count": counts["fc_unknown"],
        "shared_wrong_choice_count": counts["shared_wrong"],
        "correct_to_wrong_count": counts["correct_to_wrong"],
        "individual_correct": counts["indiv_correct"],
        "individual_total": counts["indiv_total"],
        "oracle_any_correct_count": counts["oracle_any_correct"],
        "oracle_diagnostic_only": True,
        "objection_usefulness": {
            key: objections[key] for key in ("prevented_or_fixed", "harmed", "no_change", "unknown")
        },
    }
