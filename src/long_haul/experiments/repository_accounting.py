"""Offline A/B/E accounting for one frozen repository task, one attempt per assignment."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from math import fsum, isfinite
from typing import Literal

from ..resource_policy_models import canonical_json
from ..work.contracts import WorkContract, work_contract_fingerprint
from ..work.harness import HarnessResult, HarnessTerminal
from ..work.repository_attempt import readback_repository_attempt
from ..work.repository_evaluation_models import (
    RepositoryEvaluationProfileV1,
    RepositoryEvidencePacketV1,
    _packet_binding_matches,
    evaluator_implementation_reference,
)
from ..work.repository_evaluator import public_evaluator_reference
from ..work.repository_models import content_digest
from .harness import paired_synergy

Arm = Literal["A", "B", "E"]
_ARMS = ("A", "B", "E")


@dataclass(frozen=True)
class Assignment:
    """The caller fixes these identities before seeing any outcomes."""

    replicate: str
    arm: Arm
    attempt_id: str


@dataclass(frozen=True)
class AttemptEvidence:
    """One explicit return per assignment, including missing work and its observed costs."""

    attempt_id: str
    result: HarnessResult | None
    packet: RepositoryEvidencePacketV1 | None
    result_pin: str | None
    packet_pin: str | None
    cost: float | None
    coordination_cost: float | None = None


@dataclass(frozen=True)
class AccountedAttempt(Assignment):
    state: str
    terminal: HarnessTerminal | None
    result_pin: str | None
    packet_pin: str | None
    cost: float | None
    coordination_cost: float | None

    @property
    def utility(self) -> float | None:
        """Binary acceptance less execution cost, before separate crew coordination."""
        if self.state not in {"accepted", "rejected"} or self.cost is None:
            return None
        return float(self.state == "accepted") - self.cost


@dataclass(frozen=True)
class ArmAccounting:
    """Arm totals across the entire roster, including unmeasured cost counts."""

    arm: Arm
    rows: tuple[AccountedAttempt, ...]
    observed_cost: float
    unknown_costs: int
    observed_coordination_cost: float
    unknown_coordination_costs: int
    net_value: float | None

    @property
    def assigned(self) -> int:
        return len(self.rows)

    @property
    def states(self) -> dict[str, int]:
        return dict(Counter(row.state for row in self.rows))

    @property
    def cost(self) -> float | None:
        return None if self.unknown_costs else self.observed_cost

    @property
    def coordination_cost(self) -> float | None:
        return None if self.unknown_coordination_costs else self.observed_coordination_cost

    def totals(self) -> dict:
        return {
            "assigned": self.assigned, "states": self.states,
            "execution_cost": self.cost, "observed_execution_cost": self.observed_cost,
            "unknown_execution_costs": self.unknown_costs,
            "coordination_cost": self.coordination_cost, "observed_coordination_cost": self.observed_coordination_cost,
            "unknown_coordination_costs": self.unknown_coordination_costs, "net_value_sum": self.net_value,
        }


@dataclass(frozen=True)
class RepositoryAccounting:
    contract_fingerprint: str
    evaluator_fingerprint: str
    roster_fingerprint: str
    rows: tuple[AccountedAttempt, ...]
    arms: tuple[ArmAccounting, ...]
    paired_net_value: float | None

    def arm(self, name: Arm) -> ArmAccounting:
        return self.arms[_ARMS.index(name)]

    def report(self) -> dict:
        """An accounting projection for retention beside the independently verified inputs."""
        return {
            "scope": "single-repository-task-accounting-v1",
            "contract_fingerprint": self.contract_fingerprint, "evaluator_fingerprint": self.evaluator_fingerprint,
            "roster_fingerprint": self.roster_fingerprint, "assignments": [asdict(row) for row in self.rows],
            "cost_unit": "one-acceptance", "cost_source": "caller-supplied",
            "weights": {"accepted": 1, "rejected": 0, "execution": -1, "crew_coordination": -1},
            "arms": {arm.arm: arm.totals() for arm in self.arms},
            "comparison": "mean(E) - max(mean(A), mean(B)) - mean(E coordination)",
            "paired_net_value_mean": self.paired_net_value,
        }


def _require_task(contract, profile):
    extension = contract.repository_work
    if (extension is None or extension.sealed_evaluator is None
            or extension.task != profile.task
            or extension.sealed_evaluator.digest != profile.fingerprint
            or extension.public_evaluation != public_evaluator_reference(profile)
            or profile.implementation != evaluator_implementation_reference()):
        raise ValueError("repository task or evaluator mismatch")


def _validate_roster(assignments):
    expected = set()
    cells = set()
    for item in assignments:
        if (not isinstance(item.replicate, str) or not item.replicate.strip() or item.arm not in _ARMS
                or not isinstance(item.attempt_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", item.attempt_id)
                or item.attempt_id in expected or (item.replicate, item.arm) in cells):
            raise ValueError("invalid or duplicate repository assignment")
        expected.add(item.attempt_id)
        cells.add((item.replicate, item.arm))
    if not cells or len(cells) != len(_ARMS) * len({replicate for replicate, _ in cells}):
        raise ValueError("each replicate requires a complete A/B/E assignment")


def roster_fingerprint(assignments: Iterable[Assignment]) -> str:
    """Digest the ordered identities for an independently retained assignment plan."""
    roster = tuple(assignments)
    _validate_roster(roster)
    return content_digest(canonical_json([asdict(item) for item in roster]).encode())


def _matched_roster(assignments, observations):
    expected = {item.attempt_id for item in assignments}
    by_id = {}
    for obs in observations:
        if not isinstance(obs.attempt_id, str) or obs.attempt_id not in expected or obs.attempt_id in by_id:
            raise ValueError("unknown or duplicate attempt observation")
        by_id[obs.attempt_id] = obs
    if by_id.keys() != expected:
        raise ValueError("each assignment requires an explicit observation, even when missing")
    return by_id


def _class_result(packet, classification):
    outcomes = {check.outcome for check in packet.checks if check.classification == classification}
    if not outcomes:
        return None
    return "pass" if outcomes == {"pass"} else "fail"


def _verified_outcome(contract, profile, observation):
    if observation.result is None:
        if any(value is not None for value in (observation.packet, observation.result_pin, observation.packet_pin)):
            raise ValueError("missing result cannot have retained evidence or pins")
        return "missing", None
    if not isinstance(observation.result, HarnessResult):
        raise TypeError("expected a retained harness result")
    result = HarnessResult.model_validate(observation.result.model_dump())
    if result.attempt.attempt_id != observation.attempt_id or result.fingerprint != observation.result_pin:
        raise ValueError("attempt assignment or result pin mismatch")
    result.attempt.check_contract(contract)
    if observation.packet is None:
        if observation.packet_pin is not None:
            raise ValueError("missing evaluator packet cannot have a packet pin")
        return ("incomplete" if result.terminal == "settled" else "failed"), None
    if not isinstance(observation.packet, RepositoryEvidencePacketV1):
        raise TypeError("expected a retained repository evidence packet")
    packet = RepositoryEvidencePacketV1.model_validate(observation.packet.model_dump())
    if not _packet_binding_matches(contract, packet, packet.candidate, profile):
        raise ValueError("evaluator packet does not match the frozen task and profile")
    evaluation = readback_repository_attempt(
        contract, profile, result, packet, expected_result_fingerprint=observation.result_pin,
        expected_packet_fingerprint=observation.packet_pin,
    )
    if packet.validity == "invalid":
        return "invalid", None
    state = evaluation.disposition.value.lower()
    if state not in {"accepted", "rejected"}:
        return state, None
    return state, (_class_result(packet, "PUBLIC"), _class_result(packet, "SEALED"))


def _cost(value):
    if value is None:
        return None
    try:
        if type(value) in (int, float) and value >= 0 and isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError("cost must be finite and nonnegative or explicitly unknown")


def _account(contract, profile, assignment, observation):
    if assignment.arm != "E" and observation.coordination_cost is not None:
        raise ValueError("only E can have a separate coordination cost")
    state, verdicts = _verified_outcome(contract, profile, observation)
    row = AccountedAttempt(
        assignment.replicate, assignment.arm, assignment.attempt_id, state,
        observation.result.terminal if observation.result is not None else None,
        observation.result_pin, observation.packet_pin, _cost(observation.cost), _cost(observation.coordination_cost),
    )
    return row, verdicts


def _arm_total(arm, rows):
    selected = tuple(row for row in rows if row.arm == arm)
    execution = [row.cost for row in selected if row.cost is not None]
    coordination = [row.coordination_cost for row in selected if row.coordination_cost is not None]
    unpriced = len(selected) - len(execution)
    unknown_coordination = len(selected) - len(coordination) if arm == "E" else 0
    net = None
    if not unknown_coordination and all(row.utility is not None for row in selected):
        net = fsum([*(row.utility for row in selected), *(-cost for cost in coordination)])
    return ArmAccounting(arm, selected, fsum(execution), unpriced, fsum(coordination), unknown_coordination, net)


def _paired_value(task, arms):
    if any(arm.net_value is None for arm in arms):
        return None
    a, b, crew = arms

    def utilities(arm):
        return {(task, row.replicate): row.utility for row in arm.rows}

    coordination = {(task, row.replicate): row.coordination_cost for row in crew.rows}
    result = paired_synergy(utilities(crew), utilities(a), utilities(b), coordination)
    if not isfinite(result):
        raise ValueError("paired net value is not finite")
    return result


def account_repository_attempts(
    contract: WorkContract,
    profile: RepositoryEvaluationProfileV1,
    assignments: Iterable[Assignment],
    observations: Iterable[AttemptEvidence],
    *,
    expected_roster_fingerprint: str,
) -> RepositoryAccounting:
    """Read back independently pinned outcomes in roster order. No selection or execution.

    The trusted caller fixes the roster, verifies semantic traces and supplies the
    corresponding evidence pins. Costs are supplied in units of one acceptance.
    Missing or unusable outcomes prevent comparison without removing their costs.
    """
    accounting, _ = _read_accounting(contract, profile, assignments, observations, expected_roster_fingerprint)
    return accounting


def _read_accounting(contract, profile, assignments, observations, expected_roster_fingerprint):
    _require_task(contract, profile)
    roster = tuple(assignments)
    roster_pin = roster_fingerprint(roster)
    if roster_pin != expected_roster_fingerprint:
        raise ValueError("assignment roster differs from the retained plan")
    by_id = _matched_roster(roster, observations)
    checked = tuple(_account(contract, profile, item, by_id[item.attempt_id]) for item in roster)
    rows = tuple(row for row, _ in checked)
    task = work_contract_fingerprint(contract)
    try:
        arms = tuple(_arm_total(arm, rows) for arm in _ARMS)
        net = _paired_value(task, arms)
    except OverflowError:
        raise ValueError("aggregate repository cost or value overflow") from None
    accounting = RepositoryAccounting(task, profile.fingerprint, roster_pin, rows, arms, net)
    return accounting, {row.attempt_id: pair for row, pair in checked}


def _verification_counts(arm, verdicts, public_configured):
    public_passed = 0
    counts = Counter()
    for row in arm.rows:
        pair = verdicts[row.attempt_id]
        if pair is None:
            continue
        public, sealed = pair
        public_passed += public == "pass"
        if public is not None and sealed is not None:
            counts[public, sealed, row.state] += 1
    return {
        "assigned": arm.assigned,
        "settled": sum(row.terminal == "settled" for row in arm.rows),
        "outcomes": arm.states,
        "public_passed": public_passed if public_configured else None,
        "comparable": sum(counts.values()),
        "paired": [
            {"public": public, "sealed": sealed, "accepted": counts[public, sealed, "accepted"],
             "rejected": counts[public, sealed, "rejected"]}
            for public, sealed in sorted({(p, s) for p, s, _ in counts})
        ],
    }


def summarize_repository_verification(
    contract: WorkContract,
    profile: RepositoryEvaluationProfileV1,
    assignments: Iterable[Assignment],
    observations: Iterable[AttemptEvidence],
    *,
    expected_roster_fingerprint: str,
) -> dict:
    """Control-only counts after selection and final evaluation. Never supply these as worker feedback."""
    accounting, verdicts = _read_accounting(contract, profile, assignments, observations, expected_roster_fingerprint)
    classes = {check.requirement.classification for check in profile.checks}
    return {
        "scope": "post-run-repository-verification-v1",
        "public_configured": "PUBLIC" in classes,
        "sealed_configured": "SEALED" in classes,
        "paired_value_available": accounting.paired_net_value is not None,
        "arms": {arm.arm: _verification_counts(arm, verdicts, "PUBLIC" in classes) for arm in accounting.arms},
    }
