"""All observations below are in-memory scheduler fixtures, never live evidence."""
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from long_haul.benchmarks import BenchmarkObservation, BenchmarkStore, Workload
from long_haul.discovery.parsers import parse_nvidia_smi_csv
from long_haul.hardware import hardware_fingerprint
from long_haul.memory import discover_memory_domains
from long_haul.models import ExecutionMode, InferenceProfile, ModelArtifact, Vessel
from long_haul.runtime import ExecutionRequest, ProfileValidation, RuntimeIdentity
from long_haul.scheduler import MissionRequirements, Scheduler
from long_haul.scheduler.dispatch import PlanAdmission, dispatch_selected

NOW = datetime.now(UTC)
RUNTIME = RuntimeIdentity(runtime_id="fixture", build_id="a")
PROFILE = InferenceProfile(id="profile", runtime_id="fixture", strategy="resident",
                           artifact=ModelArtifact(foundation="simulated"), participating_resources=["lab-0"])
WORKLOAD = Workload(name="experiment", cold=True, prompt_tokens=18, output_tokens=23)
MISSION = MissionRequirements(id="fixture", workload=WORKLOAD, evidence_not_before=NOW - timedelta(seconds=1))


def _vessel():
    gpu, = parse_nvidia_smi_csv("Mock,8192,123,GPU-12345678-aaaa-aaaa-aaaa-aaaaaaaaaaaa,5900,pci1", "lab")
    return Vessel(id="lab", name="Fixture", class_name="station", resources=[gpu],
                  memory_domains=discover_memory_domains([gpu], observed_at=NOW))


def _key(vessel):
    return hardware_fingerprint([vessel], PROFILE.participating_resources)


def _validation(key):
    return ProfileValidation.for_profile(PROFILE, runtime=RUNTIME, state="SUPPORTED", rationale="test fixture",
                                         timestamp=NOW, hardware_fingerprint=key)


def _observation(key):
    return BenchmarkObservation(profile=PROFILE, runtime=RUNTIME, resources=["lab-0"], plan_mode=ExecutionMode.LOCAL,
                                workload=WORKLOAD, decode_tps=20, provenance="measured", timestamp=NOW,
                                hardware_fingerprint=key)


def _scheduler(vessel, keys, observation):
    return Scheduler([vessel], validations=[_validation(k) for k in keys], benchmarks=[observation],
                     current_runtimes=[RUNTIME], now=NOW)


@pytest.mark.parametrize("field", ["driver_version", "device_uuid", "pci_bus_id", "model", "probe_revision"])
def test_old_evidence_is_excluded_even_when_the_same_slot_is_revalidated(field):
    old = _vessel()
    new = old.model_copy(deep=True)
    if field == "model":
        new.resources[0].model = "replacement"
    else:
        new.resources[0].metadata[field] = "changed"
    assert _key(old) != _key(new)
    assert _validation(_key(old)).fingerprint != _validation(_key(new)).fingerprint
    obs = _observation(_key(old))
    before = _scheduler(old, [_key(old)], obs)
    pick = before.select(MISSION, [PROFILE])
    assert pick.evidence == obs
    stale = _scheduler(new, [_key(old), None], obs)
    assert not stale.evaluate(MISSION, pick.plan, PROFILE).eligible
    updated = _scheduler(new, [_key(new)], obs)
    result = updated.evaluate(MISSION, pick.plan, PROFILE, include_evidence_assessment=True)
    assert result.eligible and result.evidence is None
    assert result.evidence_assessment[0]["reason"] == "hardware-identity-mismatch"
    adapter = Mock(runtime_id="fixture")
    adapter.identity.return_value = RUNTIME
    request = ExecutionRequest(request_id="r", profile=PROFILE, prompt="fixture")
    with pytest.raises(ValueError, match="hardware changed"):
        dispatch_selected(pick, adapter, request, admission=PlanAdmission(updated, MISSION, PROFILE))
    adapter.execute.assert_not_called()


def test_live_binding_excludes_legacy_history_and_volatile_fields(tmp_path):
    vessel = _vessel()
    key = _key(vessel)
    assert vessel.resources[0].metadata["device_uuid"].startswith("gpu-12345678")
    assert vessel.memory_domains[0].available_bytes == 5900 * 2**20
    vessel.resources[0].metadata.update(free_bytes=1, utilization=99)
    vessel.memory_domains = discover_memory_domains(vessel.resources, observed_at=NOW + timedelta(seconds=1))
    assert _key(vessel) == key
    store = BenchmarkStore(tmp_path / "fixture.jsonl")
    store.append(_observation(None))
    obs = store.append(_observation(key))
    assert "hardware_fingerprint" not in store.query()[0].model_dump()
    assert store.query_compatible(PROFILE, RUNTIME, WORKLOAD, NOW, now=NOW, hardware_fingerprint=key) == [obs]
    assert _scheduler(vessel, [key], store.query()[0]).select(MISSION, [PROFILE]).evidence is None
    assert not _validation(None).model_dump().get("hardware_fingerprint")
    with pytest.raises(ValueError):
        _validation("hardware-v1:malformed")


def test_live_placement_rejects_simulation_and_probe_without_device_id():
    vessel = _vessel()
    key = _key(vessel)
    scheduler = _scheduler(vessel, [key], _observation(key))
    scheduler.validations[0].provenance = "simulated"
    with pytest.raises(ValueError, match="no eligible plan"):
        scheduler.select(MISSION, [PROFILE])
    vessel.resources[0].metadata["provenance"] = "simulated"
    assert _key(vessel) != key
    vessel = _vessel()
    del vessel.resources[0].metadata["device_uuid"]
    with pytest.raises(ValueError, match="no eligible plan"):
        _scheduler(vessel, [_key(vessel)], _observation(_key(vessel))).select(MISSION, [PROFILE])
