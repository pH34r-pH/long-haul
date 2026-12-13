"""Synthetic, device-free physical placement and dispatch checks."""
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from long_haul.hardware import hardware_fingerprint
from long_haul.memory import (
    MemoryAllocation,
    PlacementReport,
    check_placement,
    discover_memory_domains,
)
from long_haul.models import (
    InferenceProfile,
    MemoryDomain,
    ModelArtifact,
    Resource,
    Vessel,
)
from long_haul.runtime import ExecutionRequest, ProfileValidation, RuntimeIdentity
from long_haul.scheduler import MissionRequirements, Scheduler
from long_haul.scheduler.dispatch import PlanAdmission, dispatch_selected

NOW = datetime(2026, 1, 1, tzinfo=UTC)
AGE = timedelta(seconds=30)
GIB = 2**30
RUNTIME = RuntimeIdentity(runtime_id="fixture", build_id="1")


def profile(*ids):
    return InferenceProfile(id="p", artifact=ModelArtifact(foundation="fixture"), runtime_id="fixture",
                            strategy="split", participating_resources=list(ids), options={"context_size": 4096})


def vessel(resources, *, now=NOW, name="v"):
    return Vessel(id=name, name=name, class_name="station", resources=resources,
                  memory_domains=discover_memory_domains(resources, observed_at=now))


def gpu(name, uuid, free, capacity=16):
    return Resource(id=name, kind="gpu", memory_mb=capacity * 1024,
                    metadata={"device_uuid": uuid, "free_bytes": free * GIB})


def allocation(resource, domain, size):
    return {"resource_id": resource, "domain_id": domain, "weights_bytes": size, "kv_bytes": 0,
            "compute_bytes": 0, "auxiliary_bytes": 0, "overhead_bytes": 0}


def test_domains_are_optional_and_disjoint_and_keep_legacy_shape():
    old = Vessel(id="v", name="test", class_name="station", resources=[Resource(id="cpu", kind="cpu")])
    assert "memory_domains" not in old.model_dump()
    assert Vessel.model_validate_json(old.model_dump_json()) == old
    store = MemoryDomain(id="one", resources=("cpu",), capacity_bytes=100)
    for other in (store, store.model_copy(update={"id": "two"}),
                  MemoryDomain(id="two", resources=("missing",), capacity_bytes=100)):
        with pytest.raises(ValidationError, match="memory domain"):
            Vessel(**old.model_dump(), memory_domains=(store, other))


@pytest.mark.parametrize("value", [True, -1, 0.5, float("inf"), "1024"])
def test_byte_counts_are_explicit_integers(value):
    with pytest.raises(ValidationError):
        MemoryDomain(id="d", resources=("cpu",), capacity_bytes=value)
    with pytest.raises(ValidationError):
        MemoryAllocation(**allocation("cpu", "d", value))


def test_shared_ram_charges_weights_kv_compute_auxiliary_and_overhead_together():
    host = Resource(id="ram", kind="memory", memory_mb=8 * 1024, metadata={"free_bytes": 7 * GIB})
    machine = vessel([Resource(id="cpu", kind="cpu"), host,
                      Resource(id="igpu", kind="gpu", metadata={"device_uuid": "GPU-A", "unified_memory": True})])
    (shared,) = machine.memory_domains
    assert shared.resources == ("cpu", "igpu", "ram")
    assert shared.capacity_bytes == 8 * GIB
    assert Vessel.model_validate_json(machine.model_dump_json()) == machine
    p = profile("cpu", "igpu")
    rows = [allocation("igpu", "system", 4 * GIB) | {"kv_bytes": GIB, "compute_bytes": GIB, "auxiliary_bytes": GIB},
            allocation("cpu", "system", 0) | {"overhead_bytes": 1}]
    report = PlacementReport.from_census(p, RUNTIME, rows)
    assert report.allocations[0].resource_id == "cpu"
    assert check_placement(report, p, RUNTIME, [machine], as_of=NOW) == ()
    (limit,) = check_placement(report, p, RUNTIME, [machine], as_of=NOW, max_age=AGE)
    assert "v/system" in limit and limit.endswith("short 1 byte")


def test_aliases_share_one_store_even_when_the_backend_handles_differ():
    devices = [gpu("cuda", "GPU-AB", 9), gpu("vulkan", "gpu-ab", 8), gpu("other", None, 12)]
    machine = vessel(devices)
    (store,) = machine.memory_domains
    assert store.id == "device:gpu-ab" and store.resources == ("cuda", "vulkan")
    assert store.available_bytes == 8 * GIB
    assert vessel(list(reversed(devices))).memory_domains == machine.memory_domains
    p = profile("cuda", "vulkan")
    report = PlacementReport.from_census(p, RUNTIME, [allocation(r, store.id, 9 * GIB) for r in store.resources])
    (limit,) = check_placement(report, p, RUNTIME, [machine], as_of=NOW)
    assert f"short {2 * GIB} bytes" in limit
    conflict = vessel([devices[0], gpu("vulkan", "GPU-AB", 8, 12)])
    assert "capacity unknown" in check_placement(report, p, RUNTIME, [conflict], as_of=NOW)[0]
    replaced = vessel([devices[0], gpu("vulkan", "GPU-CD", 8)])
    assert "changed memory domain" in check_placement(report, p, RUNTIME, [replaced], as_of=NOW)[0]


def test_same_domain_name_on_different_vessels_has_an_independent_budget():
    machines = [vessel([Resource(id=k, kind="memory", memory_mb=1024)], name=k) for k in ("a", "b")]
    p = profile("a", "b")
    report = PlacementReport.from_census(p, RUNTIME, [allocation(k, "system", GIB) for k in ("a", "b")])
    assert not check_placement(report, p, RUNTIME, machines, as_of=NOW)


def test_census_is_complete_and_bound_to_context_placement_and_exact_runtime():
    p = profile("a")
    row = allocation("a", "device:x", 1)
    for rows in ([], [row, row], [dict(row, resource_id="b")], [dict(row, weights_bytes=0)]):
        with pytest.raises(ValueError):
            PlacementReport.from_census(p, RUNTIME, rows)
    report = PlacementReport.from_census(p, RUNTIME, [row])
    for change in ({"options": {"context_size": 8192}}, {"strategy": "streamed"}):
        assert "profile mismatch" in check_placement(report, p.model_copy(update=change), RUNTIME, [], as_of=NOW)[0]
    changed = RUNTIME.model_copy(update={"binary_path": "different"})
    assert changed.fingerprint == RUNTIME.fingerprint
    assert "runtime mismatch" in check_placement(report, p, changed, [], as_of=NOW)[0]


def test_live_placement_requires_recent_real_headroom_and_an_aware_clock():
    p = profile("a")
    report = PlacementReport.from_census(p, RUNTIME, [allocation("a", "device:x", GIB)])
    machine = vessel([gpu("a", "x", 1)])
    assert not check_placement(report, p, RUNTIME, [machine], as_of=NOW + AGE, max_age=AGE)
    simulated = report.model_copy(update={"provenance": "simulated"})
    assert "simulated" in check_placement(simulated, p, RUNTIME, [machine], as_of=NOW, max_age=AGE)[0]
    for then in (NOW - AGE, NOW + 2 * AGE):
        assert "stale or future" in check_placement(report, p, RUNTIME, [machine], as_of=then, max_age=AGE)[0]
    for invalid in ({"available_bytes": None}, {"provenance": "simulated"}):
        changed = machine.memory_domains[0].model_copy(update=invalid)
        updated = machine.model_copy(update={"memory_domains": (changed,)})
        assert "headroom unknown" in check_placement(report, p, RUNTIME, [updated], as_of=NOW, max_age=AGE)[0]
    with pytest.raises(ValueError):
        check_placement(report, p, RUNTIME, [machine], as_of=NOW.replace(tzinfo=None), max_age=AGE)
    with pytest.raises(ValueError):
        check_placement(report, p, RUNTIME, [machine], as_of=NOW, max_age=-AGE)


def test_dispatch_rechecks_each_gpu_without_adding_available_memory():
    now = datetime.now(UTC)
    machine = vessel([gpu("a", "x", 14), gpu("b", "y", 8)], now=now)
    p = profile("a", "b")
    report = PlacementReport.from_census(p, RUNTIME, [allocation("a", "device:x", 10 * GIB),
                                                      allocation("b", "device:y", 8 * GIB)])
    key = hardware_fingerprint([machine], p.participating_resources)
    valid = ProfileValidation.for_profile(p, runtime=RUNTIME, state="SUPPORTED", rationale="fixture",
                                          hardware_fingerprint=key, timestamp=now)
    mission = MissionRequirements(id="m")
    kwargs = {"current_runtimes": [RUNTIME], "headroom_max_age": AGE, "now": now}
    for validations, reports in (([], [report]), ([valid], []), ([valid], [report, report])):
        with pytest.raises(ValueError, match="no eligible plan"):
            Scheduler([machine], placements=reports, validations=validations, **kwargs).select(mission, [p])
    scheduler = Scheduler([machine], placements=[report], validations=[valid], **kwargs)
    pick = scheduler.select(mission, [p])
    assert pick.evidence is None and pick.hardware_fingerprint == key
    adapter = Mock(runtime_id="fixture")
    adapter.identity.return_value = RUNTIME
    request = ExecutionRequest(request_id="r", profile=p, prompt="test", context_tokens=4096)
    static = Scheduler([machine], current_runtimes=[RUNTIME], placements=[report], validations=[valid])
    with pytest.raises(ValueError, match="live headroom"):
        dispatch_selected(static.select(mission, [p]), adapter, request, admission=PlanAdmission(static, mission, p))
    with pytest.raises(ValueError, match="context"):
        dispatch_selected(pick, adapter, request.model_copy(update={"context_tokens": 8192}),
                          admission=PlanAdmission(scheduler, mission, p))
    busy = vessel([gpu("a", "x", 14), gpu("b", "y", 6)], now=datetime.now(UTC))
    assert hardware_fingerprint([busy], p.participating_resources) == key
    admission = PlanAdmission(scheduler, mission, p, refresh_inventory=lambda: ([busy], []))
    with pytest.raises(ValueError, match=f"v/device:y .*short {2 * GIB} bytes"):
        dispatch_selected(pick, adapter, request, admission=admission)
    adapter.execute.assert_not_called()
    restored = PlanAdmission(scheduler, mission, p, refresh_inventory=lambda: ([machine], []))
    dispatch_selected(pick, adapter, request, admission=restored)
    adapter.execute.assert_called_once_with(request)
