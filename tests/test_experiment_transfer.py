from copy import deepcopy

import pytest

from long_haul.benchmarks import BenchmarkObservation, BenchmarkStore, Workload
from long_haul.experiments.transfer import freeze_transfer_view
from long_haul.models import ExecutionMode, InferenceProfile, ModelArtifact
from long_haul.runtime import RuntimeIdentity


def observation(name, resource):
    profile = InferenceProfile(id="p", runtime_id="llama.cpp", strategy="local",
                               artifact=ModelArtifact(foundation="model", revision="rev", quantization="q4"),
                               participating_resources=[resource])
    return BenchmarkObservation(id=name, profile=profile, plan_mode=ExecutionMode.LOCAL, resources=[resource],
                                workload=Workload(name="w", prompt_tokens=8, output_tokens=2, cold=True),
                                provenance="simulated", runtime=RuntimeIdentity(runtime_id="llama.cpp", version="1", build_id="abc"),
                                decode_tps=2.0)


def test_view_freezes_approved_observations_and_excludes_target_holdout(tmp_path):
    store = BenchmarkStore(tmp_path / "evidence.jsonl")
    for item in (observation("source", "source-gpu"), observation("cal", "target-gpu"),
                 observation("secret", "target-gpu")):
        store.append(item)
    args = dict(target_resources=frozenset({"target-gpu"}), source_ids=("source",),
                calibration_ids=("cal",), calibration_budget=1)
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
    args = dict(target_resources=frozenset({"target-gpu"}), source_ids=("source",),
                calibration_ids=("target",), calibration_budget=1)
    for override in (dict(calibration_budget=0), dict(source_ids=("target",), calibration_ids=()),
                     dict(calibration_ids=("source",)), dict(source_ids=("unbound",)),
                     dict(source_ids=("missing",)), dict(source_ids=("source", "source"))):
        with pytest.raises(ValueError):
            freeze_transfer_view(store, **(args | override))
