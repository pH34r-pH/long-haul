"""Replayable synthetic evaluation fixture; never evidence of real crew performance."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from math import isfinite
from statistics import mean

from ..models import ExecutionPlan


@dataclass(frozen=True)
class Scenario:
    id: str
    expected_plan: str
    rupture: bool = False


@dataclass(frozen=True)
class Result:
    scenario_id: str
    task_success: bool
    latency_ms: float | None
    token_use: int | None
    plan_regret: float
    disagreement: bool | None
    false_consensus: bool | None
    coordination_overhead: float | None
    provenance: str = field(default="synthetic_fixture", init=False)


def paired_synergy(
    crew: Mapping[tuple[str, str], float],
    baseline_a: Mapping[tuple[str, str], float],
    baseline_b: Mapping[tuple[str, str], float],
    coordination_cost: Mapping[tuple[str, str], float],
) -> float:
    """Average replicate utilities per task, then weight each observed task equally."""
    if not crew or any(set(crew) != set(values) for values in (baseline_a, baseline_b, coordination_cost)):
        raise ValueError("task/replicate identities must be complete and match across all inputs")
    tasks: dict[str, list[tuple[float, float, float, float]]] = {}
    for key, value in crew.items():
        if not isinstance(key, tuple) or len(key) != 2 or any(not isinstance(part, str) or not part for part in key):
            raise ValueError("pair keys must contain nonempty task and replicate IDs")
        values = (value, baseline_a[key], baseline_b[key], coordination_cost[key])
        if not all(type(item) in (int, float) and isfinite(item) for item in values) or values[3] < 0:
            raise ValueError("utilities must be finite and coordination cost nonnegative")
        tasks.setdefault(key[0], []).append(values)
    task_values = []
    for rows in tasks.values():
        crew_mean, a_mean, b_mean, cost_mean = map(mean, zip(*rows, strict=True))
        task_values.append(crew_mean - max(a_mean, b_mean) - cost_mean)
    return mean(task_values)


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
    return Result(
        scenario_id=scenario.id, task_success=success, latency_ms=None, token_use=None,
        plan_regret=0.0 if success else 1.0, disagreement=None,
        false_consensus=None, coordination_overhead=None,
    )
