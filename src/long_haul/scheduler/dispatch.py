"""Execute a host-selected plan through its explicit crew or non-crew path."""
from __future__ import annotations

import ssl
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from ..decisions.runtime_dispatch import DecisionRuntimeDispatcher, plan_fingerprint
from ..models import ExecutionPlan, InferenceProfile, Link, Vessel
from ..resource_policy_models import canonical_json
from ..runtime import ExecutionRequest, ExecutionResult, RuntimeAdapter
from .core import CandidateResult, MissionRequirements, Scheduler


@dataclass(frozen=True)
class PlanAdmission:
    scheduler: Scheduler
    mission: MissionRequirements
    profile: InferenceProfile
    refresh_inventory: Callable[[], tuple[Iterable[Vessel], Iterable[Link]]] | None = None
    selected_hardware: str | None = None


def _current_scheduler(admission: PlanAdmission, adapter: RuntimeAdapter) -> Scheduler:
    previous = admission.scheduler
    vessels, links = (admission.refresh_inventory() if admission.refresh_inventory is not None
                      else (previous.vessels, previous.links))
    return Scheduler(vessels, links=links, benchmarks=previous.benchmarks,
                     placements=previous.placements, headroom_max_age=previous.headroom_max_age,
                     validations=previous.validations, current_runtimes=[adapter.identity()],
                     now=datetime.now(UTC), policy=previous.policy)


def _check_admission(admission: PlanAdmission, adapter: RuntimeAdapter, plan: ExecutionPlan,
                     request: ExecutionRequest) -> None:
    profile = InferenceProfile.model_validate(admission.profile.model_dump(mode="json"))
    if (plan.inference_profile_id != request.profile.id or plan.resources != request.profile.participating_resources
            or request.profile.runtime_id != adapter.runtime_id
            or canonical_json(request.profile.model_dump(mode="json")) != canonical_json(profile.model_dump(mode="json"))):
        raise ValueError("selected plan does not match runtime request")
    current = _current_scheduler(admission, adapter)
    if current.placements is not None and current.headroom_max_age is None:
        raise ValueError("dispatch of a physical placement requires a live headroom age limit")
    if (current.placements is not None and request.context_tokens is not None
            and request.context_tokens != profile.options.get("context_size")):
        raise ValueError("request context differs from physical placement")
    checked = current.evaluate(admission.mission, plan, profile)
    if not checked.eligible:
        raise ValueError("selected plan no longer passes scheduler admission: " + "; ".join(checked.reasons))
    if admission.selected_hardware is not None and checked.hardware_fingerprint != admission.selected_hardware:
        raise ValueError("selected plan no longer passes scheduler admission: hardware changed")


def dispatch_selected(candidate: CandidateResult, adapter: RuntimeAdapter, request: ExecutionRequest, *,
                      admission: PlanAdmission,
                      governed: DecisionRuntimeDispatcher | None = None,
                      connection: ssl.SSLSocket | None = None) -> ExecutionResult:
    """Use trusted scheduler output; callers and runtime adapters are host controlled."""
    if candidate.eligible is not True:
        raise ValueError("cannot execute an ineligible plan")
    plan = ExecutionPlan.model_validate(candidate.plan.model_dump(mode="json"))
    snapshot = ExecutionRequest.model_validate(request.model_dump(mode="json"))
    if candidate.profile_identity is not None and candidate.profile_identity != snapshot.profile.identity:
        raise ValueError("selected profile does not match runtime request")
    admission = replace(admission, selected_hardware=candidate.hardware_fingerprint)
    _check_admission(admission, adapter, plan, snapshot)
    if not plan.crew:
        if governed is not None or connection is not None:
            raise ValueError("non-crew plan cannot use a crew decision grant")
        return adapter.execute(snapshot)
    if (type(governed) is not DecisionRuntimeDispatcher or connection is None
            or governed._adapter is not adapter or governed._grant.plan_fingerprint != plan_fingerprint(plan)):
        raise ValueError("crew plan requires its exact decision-bound runtime grant")
    return governed._execute_selected(connection, snapshot, plan, admission)
