"""Execute a host-selected plan through its explicit crew or non-crew path."""
from __future__ import annotations

import ssl
from dataclasses import dataclass
from datetime import UTC, datetime

from ..decisions.runtime_dispatch import DecisionRuntimeDispatcher, plan_fingerprint
from ..models import ExecutionPlan, InferenceProfile
from ..resource_policy_models import canonical_json
from ..runtime import ExecutionRequest, ExecutionResult, RuntimeAdapter
from .core import CandidateResult, MissionRequirements, Scheduler


@dataclass(frozen=True)
class PlanAdmission:
    scheduler: Scheduler
    mission: MissionRequirements
    profile: InferenceProfile


def _current_scheduler(admission: PlanAdmission, adapter: RuntimeAdapter) -> Scheduler:
    previous = admission.scheduler
    return Scheduler(previous.vessels, links=previous.links, benchmarks=previous.benchmarks,
                     validations=previous.validations, current_runtimes=[adapter.identity()],
                     now=datetime.now(UTC), policy=previous.policy)


def dispatch_selected(candidate: CandidateResult, adapter: RuntimeAdapter, request: ExecutionRequest, *,
                      admission: PlanAdmission,
                      governed: DecisionRuntimeDispatcher | None = None,
                      connection: ssl.SSLSocket | None = None) -> ExecutionResult:
    """Use trusted scheduler output; callers and runtime adapters are host controlled."""
    if candidate.eligible is not True:
        raise ValueError("cannot execute an ineligible plan")
    plan = ExecutionPlan.model_validate(candidate.plan.model_dump(mode="json"))
    snapshot = ExecutionRequest.model_validate(request.model_dump(mode="json"))
    profile = InferenceProfile.model_validate(admission.profile.model_dump(mode="json"))
    if (plan.inference_profile_id != snapshot.profile.id or plan.resources != snapshot.profile.participating_resources
            or snapshot.profile.runtime_id != adapter.runtime_id
            or canonical_json(snapshot.profile.model_dump(mode="json")) != canonical_json(profile.model_dump(mode="json"))):
        raise ValueError("selected plan does not match runtime request")
    if not _current_scheduler(admission, adapter).evaluate(admission.mission, plan, profile).eligible:
        raise ValueError("selected plan no longer passes scheduler admission")
    if not plan.crew:
        if governed is not None or connection is not None:
            raise ValueError("non-crew plan cannot use a crew decision grant")
        return adapter.execute(snapshot)
    if (type(governed) is not DecisionRuntimeDispatcher or connection is None
            or governed._adapter is not adapter or governed._grant.plan_fingerprint != plan_fingerprint(plan)):
        raise ValueError("crew plan requires its exact decision-bound runtime grant")
    return governed._execute_selected(connection, snapshot, plan)
