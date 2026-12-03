from copy import deepcopy

import pytest

from long_haul.benchmarks import BenchmarkObservation, BenchmarkStore, Workload
from long_haul.experiments.transfer import freeze_transfer_view
from long_haul.models import (
    ExecutionMode,
    InferenceProfile,
    ModelArtifact,
    Resource,
    ResourceKind,
    Vessel,
)
from long_haul.runtime import RuntimeIdentity


def observation(name, resource):
    profile = InferenceProfile(id="p", runtime_id="llama.cpp", strategy="local",
                               artifact=ModelArtifact(foundation="model", revision="rev", quantization="q4"),
                               participating_resources=[resource])
    return BenchmarkObservation(id=name, profile=profile, plan_mode=ExecutionMode.LOCAL, resources=[resource],
                                workload=Workload(name="w", prompt_tokens=8, output_tokens=2, cold=True),
                                provenance="simulated", runtime=RuntimeIdentity(runtime_id="llama.cpp", version="1", build_id="abc"),
                                decode_tps=2.0)


def inventory():
    return (
        Vessel(id="target", name="Target", class_name="station", resources=[
            Resource(id="target-gpu", kind=ResourceKind.GPU), Resource(id="target-cpu", kind=ResourceKind.CPU)]),
        Vessel(id="source", name="Source", class_name="station", resources=[
            Resource(id="source-gpu", kind=ResourceKind.GPU)]),
    )


def test_view_freezes_approved_observations_and_excludes_target_holdout(tmp_path):
    store = BenchmarkStore(tmp_path / "evidence.jsonl")
    for item in (observation("source", "source-gpu"), observation("cal", "target-gpu"),
                 observation("secret", "target-gpu")):
        store.append(item)
    args = {"vessels": inventory(), "target_vessel_id": "target", "source_ids": ("source",),
            "calibration_ids": ("cal",), "calibration_budget": 1}
    view = freeze_transfer_view(store, **args)
    source, calibration = view.observations()
    assert [item.id for item in source + calibration] == ["source", "cal"]
    source[0].runtime.build_id = "changed"
    assert view.observations()[0][0].runtime.build_id == "abc"
    assert freeze_transfer_view(store, **args).digest == view.digest
    assert freeze_transfer_view(store, **(args | {"calibration_budget": 2})).digest != view.digest
    store.append(observation("new-secret", "target-gpu"))
    assert freeze_transfer_view(store, **args).digest == view.digest


def test_rejects_budget_leakage_and_unbound_records(tmp_path):
    store = BenchmarkStore(tmp_path / "evidence.jsonl")
    source = observation("source", "source-gpu")
    target = observation("target", "target-gpu")
    unbound = deepcopy(source)
    unbound.id = "unbound"
    unbound.runtime.build_id = None
    for row in (source, target, unbound):
        store.append(row)
    args = {"vessels": inventory(), "target_vessel_id": "target", "source_ids": ("source",),
            "calibration_ids": ("target",), "calibration_budget": 1}
    for override in ({"calibration_budget": 0}, {"source_ids": ("target",), "calibration_ids": ()},
                     {"calibration_ids": ("source",)}, {"source_ids": ("unbound",)},
                     {"source_ids": ("missing",)}, {"source_ids": ("source", "source")}):
        with pytest.raises(ValueError):
            freeze_transfer_view(store, **(args | override))


def test_vessel_wide_holdout_and_policy_views(tmp_path):
    store = BenchmarkStore(tmp_path / "observations.jsonl")
    source = observation("source", "source-gpu")
    cpu = observation("cpu", "target-cpu")
    cpu.error = "failed to load"
    gpu = observation("gpu", "target-gpu")
    cross = observation("cross", "target-cpu")
    cross.resources.append("source-gpu")
    cross.profile.participating_resources.append("source-gpu")
    for row in (source, cpu, gpu, cross):
        store.append(row)
    args = {"vessels": inventory(), "target_vessel_id": "target", "source_ids": ("source",),
            "calibration_ids": ("cpu",), "calibration_budget": 1}
    view = freeze_transfer_view(store, **args)
    # Both independent policy arms see precisely the same pinned permitted view.
    arm_a, arm_b = view.observations(), view.observations()
    assert arm_a == arm_b
    assert [item.id for group in arm_a for item in group] == ["source", "cpu"]
    assert arm_a[1][0].error == "failed to load"
    assert all(item.id not in {"gpu", "cross"} for group in arm_b for item in group)
    for bad in ("cpu", "gpu", "cross"):
        with pytest.raises(ValueError):
            freeze_transfer_view(store, **(args | {"source_ids": (bad,), "calibration_ids": ()}))
    with pytest.raises(ValueError):
        freeze_transfer_view(store, **(args | {"calibration_ids": ("cross",)}))


def test_inventory_rejects_unknown_or_ambiguous_owners(tmp_path):
    store = BenchmarkStore(tmp_path / "observations.jsonl")
    store.append(observation("unknown", "unknown"))
    args = {"vessels": inventory(), "target_vessel_id": "target", "source_ids": ("unknown",),
            "calibration_ids": (), "calibration_budget": 0}
    with pytest.raises(ValueError, match="unknown resource"):
        freeze_transfer_view(store, **args)
    with pytest.raises(ValueError, match="target vessel"):
        freeze_transfer_view(store, **(args | {"target_vessel_id": "absent"}))
    duplicate = Vessel(id="other", name="Other", class_name="ship", resources=[
        Resource(id="target-cpu", kind=ResourceKind.CPU)])
    with pytest.raises(ValueError, match="unambiguous"):
        freeze_transfer_view(store, **(args | {"vessels": (*inventory(), duplicate)}))


def test_missing_provenance_is_not_assumed_measured(tmp_path):
    import json

    path = tmp_path / "observations.jsonl"
    data = observation("source", "source-gpu").model_dump(mode="json")
    del data["provenance"]
    path.write_text(json.dumps(data) + "\n")
    with pytest.raises(ValueError):
        freeze_transfer_view(BenchmarkStore(path), vessels=inventory(), target_vessel_id="target",
                             source_ids=("source",), calibration_ids=(), calibration_budget=0)


def test_stable_facts_are_frozen_canonical_and_exclude_transient_state(tmp_path):
    from long_haul.models import Capacity, Link

    store = BenchmarkStore(tmp_path / "facts.jsonl")
    store.append(observation("source", "source-gpu"))
    vessels = inventory()
    target = vessels[0]
    target.resources[0].model = "gpu-a"
    target.resources[0].architecture = "arch-a"
    target.resources[0].capacities = [Capacity(kind="memory", amount=16, unit="GiB")]
    target.links = [Link(source="target-cpu", target="target-gpu", kind="pcie", direct=True,
                         read_gbps=10, notes="temporary")]
    args = {"vessels": vessels, "target_vessel_id": "target", "source_ids": ("source",),
            "calibration_ids": (), "calibration_budget": 0}
    view = freeze_transfer_view(store, **args)
    facts = view.stable_facts()
    assert facts[1]["resources"][1]["model"] == "gpu-a"
    assert facts[1]["links"] == [{"source": "target-cpu", "target": "target-gpu", "kind": "pcie", "direct": True}]
    facts[1]["resources"][1]["model"] = "mutated"
    assert view.stable_facts()[1]["resources"][1]["model"] == "gpu-a"
    changed = deepcopy(vessels)
    changed[0].name = "renamed"
    changed[0].resources[0].notes = "transient"
    changed[0].resources[0].metadata = {"available": False, "free_memory": 1}
    changed[0].links[0].read_gbps = 2
    changed[0].links[0].latency_ms = 9
    assert freeze_transfer_view(store, **(args | {"vessels": changed})).digest == view.digest
    changed[0].resources[0].capacities[0].amount = 8
    assert freeze_transfer_view(store, **(args | {"vessels": changed})).digest != view.digest
    changed = deepcopy(vessels)
    changed[0].links[0].direct = False
    assert freeze_transfer_view(store, **(args | {"vessels": changed})).digest != view.digest
    reordered = (vessels[1], vessels[0].model_copy(deep=True))
    reordered[1].resources.reverse()
    assert freeze_transfer_view(store, **(args | {"vessels": reordered})).digest == view.digest
