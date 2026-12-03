"""Replayable synthetic evaluation fixture; never evidence of real crew performance."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import isfinite

from ..models import ExecutionPlan


@dataclass(frozen=True)
class Scenario:
    id: str
    expected_plan: str
    rupture: bool = False


@dataclass
class Result:
    scenario_id: str
    task_success: bool
    latency_ms: float | None
    token_use: int | None
    plan_regret: float
    disagreement: bool
    false_consensus: bool | None
    coordination_overhead: float | None
    provenance: str = "synthetic_fixture"


@dataclass(frozen=True)
class PairedValue:
    """A task/replicate's utility and coordination cost in the same declared units."""
    crew: float
    baseline_a: float
    baseline_b: float
    coordination_cost: float


def per_task_oracle_synergy(pairs: Mapping[tuple[str, str], PairedValue]) -> float:
    """Mean paired crew utility minus the task oracle and cost; oracle is not a chooser."""
    if not pairs:
        raise ValueError("at least one paired task and replicate is required")
    values = []
    for key, pair in pairs.items():
        if not isinstance(key, tuple) or len(key) != 2 or any(not isinstance(part, str) or not part for part in key):
            raise ValueError("pair keys must contain nonempty task and replicate IDs")
        numbers = (pair.crew, pair.baseline_a, pair.baseline_b, pair.coordination_cost)
        if not all(isfinite(value) for value in numbers) or pair.coordination_cost < 0:
            raise ValueError("utilities must be finite and coordination cost nonnegative")
        values.append(pair.crew - max(pair.baseline_a, pair.baseline_b) - pair.coordination_cost)
    return sum(values) / len(values)


def paired_synergy(
    crew: Mapping[tuple[str, str], float],
    baseline_a: Mapping[tuple[str, str], float],
    baseline_b: Mapping[tuple[str, str], float],
    coordination_cost: Mapping[tuple[str, str], float],
) -> float:
    """Require identical observed identities before computing per-task oracle synergy."""
    if not crew or any(set(crew) != set(values) for values in (baseline_a, baseline_b, coordination_cost)):
        raise ValueError("task/replicate identities must be complete and match across all inputs")
    return per_task_oracle_synergy({key: PairedValue(value, baseline_a[key], baseline_b[key], coordination_cost[key])
                                    for key, value in crew.items()})


def false_consensus(judgments: list[str | None], correct_answer: str | None) -> bool | None:
    """Classify agreement against an external canonical answer; None means unknown.

    Answers must already use the source protocol's answer-equivalence rule. A known
    disagreement is not false consensus, even when its external outcome is missing.
    """
    if len(judgments) < 2 or any(answer is None or answer == "" for answer in judgments):
        return None
    if len(set(judgments)) != 1:
        return False
    if correct_answer is None or correct_answer == "":
        return None
    return judgments[0] != correct_answer


def replay(scenario: Scenario, choose: Callable[[Scenario], ExecutionPlan]) -> Result:
    plan = choose(scenario)
    success = plan.plan_id == scenario.expected_plan
    return Result(scenario.id, success, None, None, 0.0 if success else 1.0,
                  scenario.rupture, None, None)
