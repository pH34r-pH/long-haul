from datetime import UTC, datetime

import pytest

from long_haul.fixtures.topology import anchorage
from long_haul.models import InferenceProfile, ModelArtifact
from long_haul.runtime import ProfileValidation, RuntimeIdentity, ValidationState
from long_haul.scheduler import MissionRequirements, Scheduler


def profile():
    return InferenceProfile(id="p", runtime_id="fake", strategy="resident",
                            artifact=ModelArtifact(foundation="x"), participating_resources=["ANC-G0"])


def validation(state):
    return ProfileValidation.for_profile(profile(), runtime=RuntimeIdentity(runtime_id="fake", build_id="a"),
                                         state=state, rationale="test")


def test_unknown_is_excluded_unless_exploration_is_explicit():
    observed = validation(ValidationState.UNKNOWN)
    scheduler = Scheduler([anchorage()], validations=[observed], current_runtimes=[observed.runtime])
    candidate = scheduler.evaluate(MissionRequirements(id="x"), scheduler.generate([profile()])[0], profile())
    assert not candidate.eligible
    candidate = scheduler.evaluate(MissionRequirements(id="x", allow_unknown_runtime=True),
                                   scheduler.generate([profile()])[0], profile())
    assert candidate.eligible


def test_unsupported_never_executes():
    observed = validation(ValidationState.UNSUPPORTED)
    scheduler = Scheduler([anchorage()], validations=[observed], current_runtimes=[observed.runtime])
    candidate = scheduler.evaluate(MissionRequirements(id="x", allow_unknown_runtime=True),
                                   scheduler.generate([profile()])[0], profile())
    assert not candidate.eligible


def test_full_binding_survives_round_trip_and_is_independent_of_mutable_inputs():
    initial = profile()
    initial.options = {"nested": {"enabled": 1}}
    runtime = RuntimeIdentity(runtime_id="fake", build_id="a", backends=["cpu"])
    record = ProfileValidation.for_profile(initial, runtime=runtime, state="SUPPORTED", rationale="fixture")
    restored = ProfileValidation.model_validate_json(record.model_dump_json())
    assert initial.fingerprint == restored.profile_fingerprint
    assert restored.matches(initial, as_of=record.timestamp)
    initial.options["nested"]["enabled"] = True
    runtime.backends.append("other")
    assert not restored.matches(initial, as_of=record.timestamp)
    assert record.options["nested"]["enabled"] is not True
    assert record.runtime.backends == ["cpu"]
    assert record.model_dump_json() == restored.model_dump_json()


def test_legacy_shape_is_preserved_without_fabricating_a_validation_time():
    record = validation(ValidationState.SUPPORTED)
    raw = record.model_dump(mode="json")
    raw.pop("profile_fingerprint")
    historical = ProfileValidation.model_validate(raw)
    assert historical.model_dump(mode="json") == raw
    assert historical.matches(profile(), as_of=record.timestamp)
    del raw["timestamp"]
    undated = ProfileValidation.model_validate(raw)
    assert undated.timestamp is None
    assert not undated.matches(profile(), as_of=datetime.now(UTC))


@pytest.mark.parametrize("bad", [None, "", "profile-v2:" + "F" * 64, "profile-v3:" + "a" * 64])
def test_malformed_binding_is_never_read_as_a_legacy_record(bad):
    raw = validation(ValidationState.SUPPORTED).model_dump()
    with pytest.raises(ValueError, match="profile_fingerprint|profile fingerprint"):
        ProfileValidation.model_validate({**raw, "profile_fingerprint": bad})


def test_unrecognized_fields_are_not_silently_removed_before_binding():
    raw = profile().model_dump()
    with pytest.raises(ValueError):
        InferenceProfile.model_validate({**raw, "new_requirement": True})
    with pytest.raises(ValueError):
        InferenceProfile.model_validate({**raw, "schema_version": True})
    with pytest.raises(ValueError):
        InferenceProfile.model_validate({**raw, "artifact": {**raw["artifact"], "revision_v2": "x"}})
    with pytest.raises(ValueError):
        ProfileValidation.model_validate({**validation("SUPPORTED").model_dump(), "profile_digest": "x"})


def test_new_validation_checks_capture_time_and_observation_details():
    runtime = RuntimeIdentity(runtime_id="fake", build_id="a")
    kwargs = {"runtime": runtime, "state": "SUPPORTED", "rationale": "fixture"}
    with pytest.raises(TypeError, match="rationale"):
        ProfileValidation.for_profile(profile(), runtime=runtime, state="SUPPORTED")
    with pytest.raises(ValueError, match="timezone-aware"):
        ProfileValidation.for_profile(profile(), **kwargs, timestamp=datetime.now(UTC).replace(tzinfo=None))
    with pytest.raises(ValueError, match="provenance_label"):
        ProfileValidation.for_profile(profile(), **kwargs, provenance_label="simulated")


def test_cli_adapter_refuses_an_old_binding_before_starting_a_process(monkeypatch):
    from long_haul.adapters import llama_cpp
    from long_haul.runtime import ExecutionRequest

    adapter = llama_cpp.LlamaCppAdapter("fixture")
    initial = profile().model_copy(update={"runtime_id": adapter.runtime_id})
    runtime = RuntimeIdentity(runtime_id=adapter.runtime_id, build_id="fixture")
    record = ProfileValidation.for_profile(initial, runtime=runtime, state="SUPPORTED", rationale="fixture")
    monkeypatch.setattr(adapter, "validate", lambda _: record)
    monkeypatch.setattr(llama_cpp, "run_bounded", lambda *a, **kw: pytest.fail("must not execute"))
    changed = initial.model_copy(update={"synchronous_cross_node": False})
    result = adapter.execute(ExecutionRequest(request_id="test", profile=changed, prompt="test"))
    assert not result.success and "validation unavailable" in result.error_detail
