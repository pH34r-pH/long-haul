"""Synthetic calibration, transfer costs and held-out neighbor policies."""
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from long_haul.benchmarks import BenchmarkStore
from long_haul.experiments import calibration, cuda_probe
from long_haul.experiments.calibration import (
    Calibration,
    Sample,
    TransferDemand,
    calibrate,
    estimate_transfers,
    network_sample,
)
from long_haul.experiments.transfer_study import (
    POLICIES,
    TransferStudy,
    demo_transfer,
    plan_transfer,
    score_transfer,
)
from long_haul.hardware import hardware_fingerprint
from long_haul.models import Link, Resource, Vessel

NOW = datetime(2026, 1, 1, tzinfo=UTC)
HOST = Sample(channel="host_copy", bytes_per_second=(1.0, 100.0, 10.0), source="fixture")


def record(host, *samples):
    return Calibration(vessel_id=host.id, timestamp=NOW, provenance="simulated", samples=samples,
                       hardware_fingerprint=hardware_fingerprint([host], [r.id for r in host.resources]))


def machine():
    return Vessel(id="a", name="fixture", class_name="station", resources=[
        Resource(id="cpu", kind="cpu"),
        Resource(id="gpu", kind="gpu", metadata={"device_uuid": "gpu-x"}),
        Resource(id="peer", kind="gpu", metadata={"device_uuid": "gpu-y"}),
    ])


def test_optional_probes_are_explicit_and_use_physical_device_identity(monkeypatch, tmp_path):
    vessel = machine()
    monkeypatch.setattr(calibration, "_host_copy", lambda: HOST)
    disk = Mock(return_value=Sample(channel="buffered_read", bytes_per_second=(3.0,), source="fixture"))
    cuda = Mock(return_value={"host_to_device": 1.0, "device_to_host": 2.0, "device_copy": 3.0, "peer_copy": 4.0})
    monkeypatch.setattr(calibration, "_storage", disk)
    monkeypatch.setattr(cuda_probe, "measure_cuda", cuda)
    assert calibrate(vessel).rates() == {"host_copy": 10.0}
    disk.assert_not_called()
    cuda.assert_not_called()
    link = Link(kind="ethernet", source="a", target="b", measured=True, throughput_mbps=8, latency_ms=2)
    library = tmp_path / "cuda"
    result = calibrate(vessel, storage=tmp_path, network=link, cuda_library=library, gpu="gpu", peer="peer")
    disk.assert_called_once_with(tmp_path)
    cuda.assert_called_once_with(library=library, device_uuid="gpu-x", peer_uuid="gpu-y")
    assert not result.failures and result.provenance == "measured"
    assert result.rates() == {"host_copy": 10.0, "buffered_read": 3.0, "network": 1_000_000.0, **cuda.return_value}
    Calibration.model_validate_json(result.model_dump_json()).check(vessel)
    vessel.resources[1].metadata["device_uuid"] = "gpu-z"
    with pytest.raises(ValueError, match="hardware"):
        result.check(vessel)


def test_failed_optional_probes_retain_failures_and_no_invented_samples(monkeypatch, tmp_path):
    monkeypatch.setattr(calibration, "_host_copy", lambda: HOST)
    monkeypatch.setattr(calibration, "_storage", Mock(side_effect=OSError("no storage")))
    monkeypatch.setattr(cuda_probe, "measure_cuda", Mock(side_effect=RuntimeError("unavailable")))
    result = calibrate(machine(), storage=tmp_path, cuda_library=tmp_path / "cuda", gpu="gpu")
    assert result.rates() == {"host_copy": 10.0}
    assert any("no storage" in failure for failure in result.failures)
    assert any("unavailable" in failure for failure in result.failures)
    for opts in ({"gpu": "gpu"}, {"cuda_library": tmp_path}, {"cuda_library": tmp_path, "gpu": "cpu"},
                 {"cuda_library": tmp_path, "gpu": "gpu", "peer": "gpu"}):
        with pytest.raises(ValueError):
            calibrate(machine(), **opts)


def test_storage_probe_accounts_for_startup_and_removes_its_file(monkeypatch, tmp_path):
    # Exercise actual short and long reads but fix elapsed times to avoid a machine-speed assertion.
    durations = iter((.001, .101))

    def timed(operation):
        operation()
        return (next(durations),) * 7

    monkeypatch.setattr(calibration, "_times", timed)
    result = calibration._storage(tmp_path)
    expected = (8 * 2**20 - 4096) / .1
    assert result.channel == "buffered_read"
    assert result.bytes_per_second == pytest.approx((expected,) * 7)
    assert result.latency_seconds == pytest.approx(.001 - 4096 / expected)
    assert not list(tmp_path.iterdir())


def test_network_requires_measured_outbound_path_and_estimates_are_explicitly_partial():
    link = Link(kind="tailscale", source="a", target="b", measured=True, throughput_mbps=8, latency_ms=2)
    for change in ({"measured": False}, {"kind": "pcie"}, {"source": "b"}, {"target": "a"},
                   {"throughput_mbps": 0}, {"latency_ms": None}):
        with pytest.raises(ValueError):
            network_sample(link.model_copy(update=change), "a")
    sample = network_sample(link, "a")
    assert sample.bytes_per_second == (1_000_000.0,) and sample.latency_seconds == .002
    data = record(machine(), HOST, sample)
    bulk = TransferDemand(channel="network", total_bytes=2_000_000, operations=5)
    full = estimate_transfers(data, [bulk])
    assert full["seconds"] == pytest.approx(2.01) and full["missing"] == []
    assert full["source"] == "simulated" and full["provenance"] == "estimated"
    assert full["eligible_for_dispatch"] is False
    partial = estimate_transfers(data, [bulk, TransferDemand(channel="host_copy", total_bytes=30, operations=1),
                                        TransferDemand(channel="device_copy", total_bytes=30, operations=1)])
    assert partial["seconds"] is None and partial["missing"] == ["device_copy", "host_copy.latency"]
    assert partial["parts"][-1]["seconds"] == 3.0
    with pytest.raises(ValueError, match="duplicate"):
        record(machine(), HOST, HOST)
    with pytest.raises(ValueError):
        estimate_transfers(data, [])


@pytest.mark.parametrize("invalid", [0, -1, True, float("nan"), float("inf")])
def test_calibration_rejects_unusable_rates(invalid):
    with pytest.raises(ValueError):
        Sample(channel="host_copy", bytes_per_second=(invalid,), source="fixture")


def test_finite_inputs_cannot_produce_infinite_medians_or_totals():
    with pytest.raises(ValueError, match="nonfinite"):
        record(machine(), Sample(channel="host_copy", bytes_per_second=(1e308, 1e308), source="fixture"))
    slow = Sample(channel="host_copy", bytes_per_second=(1.0,), latency_seconds=1e308, source="fixture")
    demand = TransferDemand(channel="host_copy", total_bytes=1, operations=1)
    with pytest.raises(ValueError, match="finite range"):
        estimate_transfers(record(machine(), slow), [demand, demand])


@pytest.fixture
def transfer(tmp_path):
    original = BenchmarkStore(tmp_path / "v1.jsonl")
    v1 = demo_transfer(original)
    bound = BenchmarkStore(tmp_path / "v2.jsonl")
    for row in original.query():
        key = hardware_fingerprint(v1.vessels, row.resources)
        bound.append(row.model_copy(update={"hardware_fingerprint": key}))
    # C has more nominal memory but its measured copy rate is closer to A's than B's.
    records = tuple(record(vessel, Sample(channel="host_copy", bytes_per_second=(rate,), source="fixture"))
                    for vessel, rate in zip(v1.vessels, (100.0, 200.0, 101.0), strict=True))
    study = TransferStudy(**(v1.model_dump() | {"schema_version": 2, "calibrations": records}))
    return v1, original, study, bound


def _assert_prefill_error_metrics(report, outcomes):
    assert report["groups"]["prefill"]["calibrated-neighbor"]["assigned"] == 3
    estimates = [r for r in outcomes if r["policy"] == "calibrated-neighbor" and r["group"] == "prefill"
                 and r["observed_tps"] is not None and r["estimate_tps"] is not None]
    errors = [abs(r["estimate_tps"] - r["observed_tps"]) for r in estimates]
    metrics = report["groups"]["prefill"]["calibrated-neighbor"]
    assert metrics["error_count"] == len(errors) > 0
    assert metrics["mean_absolute_error_tps"] == pytest.approx(sum(errors) / len(errors))
    assert report["groups"]["prefill"]["cold"]["error_count"] == 0
    assert report["groups"]["prefill"]["cold"]["mean_absolute_error_tps"] is None


def _assert_lab_a_prefill_choices(study, choices):
    assert len(choices) == 5 * len(study.vessels) * len(study.groups)
    assert all(row["measurement_required"] for row in choices)
    a = {row["policy"]: row for row in choices if row["vessel"] == "lab-a" and row["group"] == "prefill"}
    assert a["hardware-neighbor"]["neighbor"] == "lab-b" and a["hardware-neighbor"]["choice"] == "gpu"
    selected = a["calibrated-neighbor"]
    assert selected["neighbor"] == "lab-c" and selected["choice"] == "cpu"
    assert selected["microbenchmarks_used"] == 1 and selected["target_probes_used"] == 0
    assert len({item["view_digest"] for item in a.values()}) == 1


def test_calibrated_neighbor_is_opt_in_and_holdouts_do_not_select_it(transfer, tmp_path):
    v1, original, study, store = transfer
    legacy = plan_transfer(v1, original)
    assert v1.policies == POLICIES and "calibrations" not in v1.model_dump()
    assert all("microbenchmarks_used" not in row for row in legacy)
    assert plan_transfer(TransferStudy.model_validate_json(v1.model_dump_json()), original) == legacy
    choices = plan_transfer(study, store)
    _assert_lab_a_prefill_choices(study, choices)
    hidden = {pair.evaluation_id for group in study.groups for pair in group.pairs}
    visible = BenchmarkStore(tmp_path / "anchors.jsonl")
    for row in store.query():
        if row.id not in hidden:
            visible.append(row)
    assert plan_transfer(study, visible) == choices
    report, outcomes = score_transfer(study, store, choices)
    assert len(outcomes) == len(choices) and report["eligible_for_dispatch"] is False
    _assert_prefill_error_metrics(report, outcomes)
    replacement = record(study.vessels[0], Sample(channel="host_copy", bytes_per_second=(99.0,), source="fixture"))
    changed = study.model_copy(update={"calibrations": (replacement, *study.calibrations[1:])})
    with pytest.raises(ValueError, match="frozen view"):
        score_transfer(changed, store, choices)


def test_v2_requires_complete_compatible_frozen_calibrations_and_bound_observations(transfer):
    v1, original, study, store = transfer
    first, *rest = study.calibrations
    with pytest.raises(ValueError, match="v2"):
        plan_transfer(v1.model_copy(update={"calibrations": study.calibrations}), original)
    with pytest.raises(ValueError, match="hardware"):
        plan_transfer(study, original)
    different = Sample(channel="device_copy", bytes_per_second=(1.0,), source="fixture")
    for change in ({"provenance": "measured"}, {"timestamp": NOW + timedelta(seconds=1)},
                   {"failures": ("failed",)}, {"hardware_fingerprint": rest[0].hardware_fingerprint},
                   {"samples": (different,)}):
        invalid = first.model_copy(update=change)
        with pytest.raises(ValueError):
            plan_transfer(study.model_copy(update={"calibrations": (invalid, *rest)}), store)
    for records in (tuple(rest), (*study.calibrations, first)):
        with pytest.raises(ValueError, match="one calibration"):
            plan_transfer(study.model_copy(update={"calibrations": records}), store)
