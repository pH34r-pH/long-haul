"""Post-run, equal-task readback of predeclared repository comparisons."""
from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite
from statistics import mean, stdev

from ..resource_policy_models import canonical_json
from ..work.contracts import WorkContract, work_contract_fingerprint
from ..work.repository_evaluation_models import RepositoryEvaluationProfileV1
from ..work.repository_models import DigestReference, content_digest
from .repository_accounting import (
    Assignment,
    AttemptEvidence,
    _matched_roster,
    _require_task,
    account_repository_attempts,
    roster_fingerprint,
)

_SCOPE = "matched-repository-tasks-v1"


@dataclass(frozen=True)
class RepositoryTaskPlan:
    """One task and its complete assignment roster, fixed before execution."""

    contract: WorkContract
    profile: RepositoryEvaluationProfileV1
    assignments: tuple[Assignment, ...]


def _snapshot(tasks, protocol):
    reviewed = DigestReference.model_validate(protocol.model_dump())
    plans = []
    identities = []
    seen = set()
    attempts = set()
    for entry in tasks:
        # The caller can supply iterators. Snapshot mutable contracts before
        # asking for any observation, including a missing assignment.
        plan = RepositoryTaskPlan(
            WorkContract.model_validate(entry.contract.model_dump()),
            RepositoryEvaluationProfileV1.model_validate(entry.profile.model_dump()),
            tuple(Assignment(a.replicate, a.arm, a.attempt_id) for a in entry.assignments),
        )
        _require_task(plan.contract, plan.profile)
        roster = roster_fingerprint(plan.assignments)
        task = plan.profile.task.digest
        if task in seen:
            raise ValueError("duplicate repository task digest")
        seen.add(task)
        for row in plan.assignments:
            if row.attempt_id in attempts:
                raise ValueError("attempt identities must be unique across tasks")
            attempts.add(row.attempt_id)
        identities.append({
            "task_digest": task,
            "contract": work_contract_fingerprint(plan.contract),
            "evaluator": plan.profile.fingerprint,
            "roster": roster,
        })
        plans.append(plan)
    if not plans:
        raise ValueError("a comparison needs at least one repository task")
    record = {"scope": _SCOPE, "protocol": reviewed.model_dump(mode="json"), "tasks": identities}
    return tuple(plans), content_digest(canonical_json(record).encode()), reviewed.digest


def comparison_fingerprint(tasks: Iterable[RepositoryTaskPlan], *, protocol: DigestReference) -> str:
    """Pin the ordered task plans and a separately reviewed study protocol."""
    return _snapshot(tasks, protocol)[1]


def _descriptive_values(tasks):
    values = [task["paired_net_value_mean"] for task in tasks]
    complete = [value for value in values if value is not None]
    result = {
        "complete_tasks": len(complete),
        "paired_net_value_mean": None,
        "task_sample_sd": None,
        "leave_one_task_out": None,
    }
    if len(complete) != len(tasks):
        return result
    result["paired_net_value_mean"] = mean(complete)
    if len(complete) > 1:
        try:
            spread = stdev(complete)
        except OverflowError:
            raise ValueError("between-task spread overflow") from None
        if not isfinite(spread):
            raise ValueError("between-task spread overflow")
        result["task_sample_sd"] = spread
        result["leave_one_task_out"] = [
            {"omitted_task": task["task_digest"], "mean": mean(complete[:i] + complete[i + 1:])}
            for i, task in enumerate(tasks)
        ]
    return result


def summarize_repository_comparison(
    tasks: Iterable[RepositoryTaskPlan],
    observations: Iterable[AttemptEvidence],
    *,
    protocol: DigestReference,
    expected_comparison_fingerprint: str,
) -> dict:
    """Verify every pinned attempt. Report descriptive sensitivity, never a selection rule."""
    plans, pin, protocol_digest = _snapshot(tasks, protocol)
    if pin != expected_comparison_fingerprint:
        raise ValueError("task plans differ from the retained comparison")
    roster = (row for plan in plans for row in plan.assignments)
    by_id = _matched_roster(roster, observations)
    reports = []
    for plan in plans:
        accounting = account_repository_attempts(
            plan.contract, plan.profile, plan.assignments,
            (by_id[row.attempt_id] for row in plan.assignments),
            expected_roster_fingerprint=roster_fingerprint(plan.assignments),
        )
        reports.append({"task_digest": plan.profile.task.digest, **accounting.report()})
    return {
        "scope": _SCOPE,
        "protocol_digest": protocol_digest,
        "comparison_fingerprint": pin,
        "task_weight": "equal",
        "task_count": len(reports),
        "tasks": reports,
        **_descriptive_values(reports),
    }
