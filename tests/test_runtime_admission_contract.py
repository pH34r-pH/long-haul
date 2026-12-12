"""Public synthetic producer/consumer examples for Long Haul and DSL."""
import json
from datetime import UTC, datetime
from pathlib import Path

from long_haul.decisions.runtime_dispatch import (
    execution_fingerprint,
    plan_fingerprint,
    runtime_fingerprint,
)
from long_haul.events import EventStore
from long_haul.models import ExecutionPlan, Vessel
from long_haul.runtime import ExecutionRequest, ProfileValidation, RuntimeIdentity
from long_haul.scheduler import (
    ExplorationPolicy,
    MissionRequirements,
    Scheduler,
    select_with_exploration,
)


def test_two_member_admission_examples_and_replay_clock(tmp_path):
    fixture = Path(__file__).parents[1] / "contracts/runtime-admission-v1.json"
    record = json.loads(fixture.read_text(encoding="utf-8"))
    assert record["schema"] == "long-haul-runtime-admission/v1" and record["provenance"] == "synthetic"
    assert record["validation"]["provenance"] == "simulated"
    request = ExecutionRequest.model_validate(record["request"])
    runtime = RuntimeIdentity.model_validate(record["runtime"])
    plan = ExecutionPlan.model_validate(record["plan"])
    assert record["digests"] == {"request": execution_fingerprint(request), "plan": plan_fingerprint(plan),
                                 "runtime": runtime_fingerprint(runtime)}
    mission = MissionRequirements(**record["mission"])
    when = datetime(2026, 1, 1, tzinfo=UTC)
    validation = ProfileValidation.for_profile(request.profile, runtime=runtime, state="SUPPORTED",
                                              rationale="synthetic conformance only", timestamp=when,
                                              provenance="simulated")
    assert record["validation"] == validation.model_dump(mode="json")
    scheduler = Scheduler([Vessel.model_validate(record["vessel"])], current_runtimes=[runtime], now=when,
                          validations=[ProfileValidation.model_validate(record["validation"])])
    assert plan in scheduler.generate([request.profile], crew=mission.crew)
    assert scheduler.evaluate(mission, plan, request.profile).eligible
    for override in record["invalid_plan_overrides"]:
        changed = plan.model_copy(update=override)
        assert not scheduler.evaluate(mission, changed, request.profile).eligible
    for override in record["invalid_profile_overrides"]:
        changed = request.profile.model_copy(update=override)
        assert not scheduler.evaluate(mission, plan, changed).eligible
    store = EventStore(tmp_path / "decisions.jsonl")
    selected = select_with_exploration(scheduler, mission, [request.profile], store=store,
                                       policy=ExplorationPolicy("clock", 1, 0, 0), decision_id="first")
    assert selected.candidate.decision_time == store.events()[0].timestamp == when
