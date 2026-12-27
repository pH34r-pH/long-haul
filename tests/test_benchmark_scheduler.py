import json
from datetime import UTC, datetime

import pytest

from long_haul.benchmark_scheduler import run
from long_haul.benchmarks import BenchmarkObservation
from long_haul.benchmarks.store import Workload
from long_haul.models import ExecutionMode, InferenceProfile, ModelArtifact
from long_haul.runtime import ProfileValidation, RuntimeIdentity, ValidationState


def _profile(profile_id: str, resource: str) -> InferenceProfile:
    return InferenceProfile(
        id=profile_id,
        runtime_id="llama.cpp",
        strategy="resident",
        artifact=ModelArtifact(foundation="fixture", quantization="Q4"),
        participating_resources=[resource],
        options={"model_path": "fixture.gguf"},
    )


def _validation(profile: InferenceProfile) -> dict:
    return ProfileValidation.for_profile(
        profile, runtime=RuntimeIdentity(runtime_id="llama.cpp", build_id="fixture"),
        timestamp=datetime(2019, 1, 1, tzinfo=UTC),
        state=ValidationState.SUPPORTED,
        rationale="measured fixture",
        provenance="measured",
    ).model_dump(mode="json")


def _write_vessel(tmp_path, *, cpu: bool = True):
    resources = """
  - id: ANC-C0
    kind: cpu
""" if cpu else ""
    resources += """
  - id: ANC-G0
    kind: gpu
    memory_mb: 8192
"""
    path = tmp_path / "vessel.yaml"
    path.write_text(
        "id: anchorage\nname: Anchorage\nclass_name: station\nresources:\n" + resources
    )
    return path


def _write_matrix(tmp_path, profiles):
    path = tmp_path / "matrix-report.json"
    path.write_text(
        json.dumps(
            {
                "schema": "long-haul-benchmark-matrix/v1",
                "profiles": [
                    {
                        "profile": profile.model_dump(mode="json"),
                        "measured_validation": _validation(profile),
                    }
                    for profile in profiles
                ],
            }
        )
    )
    return path


def _observation(profile, rate, *, error=None):
    return BenchmarkObservation(
        runtime=RuntimeIdentity(runtime_id="llama.cpp", build_id="fixture"),
        profile=profile,
        plan_mode=ExecutionMode.LOCAL,
        resources=profile.participating_resources,
        workload=Workload(name="exact-string", prompt_tokens=4, output_tokens=8, cold=False),
        provenance="measured",
        decode_tps=rate,
        error=error,
    )


def _write_benchmarks(tmp_path, observations):
    path = tmp_path / "benchmarks.jsonl"
    path.write_text("\n".join(item.model_dump_json() for item in observations) + "\n")
    return path


def test_scheduler_replay_ignores_failed_measurements_and_selects_fastest(tmp_path):
    vessel = _write_vessel(tmp_path)
    cpu = _profile("cpu", "ANC-C0")
    gpu = _profile("gpu", "ANC-G0")
    matrix = _write_matrix(tmp_path, [cpu, gpu])
    benchmarks = _write_benchmarks(
        tmp_path,
        [
            _observation(gpu, 999, error="FAIL_RUNTIME: fixture failure"),
            _observation(cpu, 20),
            _observation(gpu, 40),
        ],
    )

    result = run(str(vessel), str(matrix), str(benchmarks), workload="exact-string", current_runtimes=(RuntimeIdentity(runtime_id="llama.cpp", build_id="fixture"),), workload_spec=Workload(name="exact-string", prompt_tokens=4, output_tokens=8, cold=False), evidence_not_before=datetime(2000,1,1,tzinfo=UTC))

    assert result["selected"]["plan"]["inference_profile_id"] == "gpu"
    gpu_candidate = next(
        item for item in result["candidates"]
        if item["plan"]["inference_profile_id"] == "gpu"
    )
    assert gpu_candidate["decode_tps"] == 40
    assert result["observation_count"] == 3


def test_cli_replay_uses_frozen_workload_runtime_and_decision_time(tmp_path, monkeypatch, capsys):
    from long_haul.__main__ import main

    vessel = _write_vessel(tmp_path)
    gpu = _profile("gpu", "ANC-G0")
    observation = _observation(gpu, 11)
    observation.timestamp = datetime(2020, 1, 1, tzinfo=UTC)
    matrix = _write_matrix(tmp_path, [gpu])
    benchmarks = _write_benchmarks(tmp_path, [observation])
    workload = tmp_path / "w.json"
    workload.write_text(observation.workload.model_dump_json())
    runtime = tmp_path / "r.json"
    runtime.write_text(observation.runtime.model_dump_json())
    for year, expected in ((2019, None), (2020, observation.id)):
        when = f"{year}-01-01T00:00:00+00:00"
        monkeypatch.setattr("sys.argv", [
            "long-haul", "benchmark-scheduler", "--vessel", str(vessel), "--matrix-report", str(matrix),
            "--benchmarks", str(benchmarks), "--runtime", str(runtime), "--workload-spec", str(workload),
            "--evidence-not-before", "2000-01-01T00:00:00Z", "--as-of", when,
        ])
        main()
        result = json.loads(capsys.readouterr().out)
        assert result["decision_time"] == when and result["selected"]["evidence_id"] == expected


def test_matrix_does_not_admit_a_future_undated_or_mismatched_validation(tmp_path):
    vessel = _write_vessel(tmp_path)
    gpu = _profile("gpu", "ANC-G0")
    matrix = _write_matrix(tmp_path, [gpu])
    observation = _observation(gpu, 11)
    benchmarks = _write_benchmarks(tmp_path, [observation])
    raw = json.loads(matrix.read_bytes())
    measured = raw["profiles"][0]["measured_validation"]
    as_of = datetime(2019, 1, 1, tzinfo=UTC)

    def selected():
        matrix.write_text(json.dumps(raw), encoding="utf-8")
        return run(str(vessel), str(matrix), str(benchmarks),
                   current_runtimes=(observation.runtime,), now=as_of)["selected"]

    assert selected() is not None
    measured["timestamp"] = "2019-01-01T00:00:00.000001Z"
    assert selected() is None
    del measured["timestamp"]
    assert selected() is None
    measured["timestamp"] = as_of.isoformat()
    raw["profiles"][0]["profile"]["synchronous_cross_node"] = False
    assert selected() is None
    del measured["profile_fingerprint"]
    assert selected() is None


def test_replay_time_bounds_are_checked_before_loading_inputs():
    naive = datetime(2020, 1, 1, tzinfo=UTC).replace(tzinfo=None)
    for key in ("now", "evidence_not_before"):
        with pytest.raises(ValueError, match="timezone-aware"):
            run("vessel", "matrix", "benchmarks", **{key: naive})
    with pytest.raises(TypeError, match="evidence_after"):
        run("vessel", "matrix", "benchmarks", evidence_after=naive)


def test_scheduler_replay_keeps_failed_only_profile_without_evidence(tmp_path):
    vessel = _write_vessel(tmp_path, cpu=False)
    gpu = _profile("gpu", "ANC-G0")
    matrix = _write_matrix(tmp_path, [gpu])
    benchmarks = _write_benchmarks(
        tmp_path,
        [_observation(gpu, 999, error="FAIL_RUNTIME: fixture failure")],
    )

    result = run(str(vessel), str(matrix), str(benchmarks), current_runtimes=(RuntimeIdentity(runtime_id="llama.cpp", build_id="fixture"),))

    candidate = result["candidates"][0]
    assert candidate["evidence_id"] is None
    assert "no comparable benchmark evidence; uncertainty retained" in candidate["reasons"]


def test_prefill_replay_ranks_prompt_measurements_and_rejects_other_runtime(tmp_path):
    vessel = _write_vessel(tmp_path)
    cpu = _profile("cpu", "ANC-C0")
    gpu = _profile("gpu", "ANC-G0")
    matrix = _write_matrix(tmp_path, [cpu, gpu])
    workload = Workload(name="pp512", prompt_tokens=512, output_tokens=0, cold=False)
    observations = []
    for profile, rate in [(cpu, 100), (gpu, 200)]:
        observation = _observation(profile, rate)
        observation.workload = workload
        observation.prefill_tps = rate
        observation.decode_tps = None
        observations.append(observation)
    benchmarks = _write_benchmarks(tmp_path, observations)
    result = run(str(vessel), str(matrix), str(benchmarks), workload="pp512", current_runtimes=(RuntimeIdentity(runtime_id="llama.cpp", build_id="fixture"),), workload_spec=workload, evidence_not_before=datetime(2000, 1, 1, tzinfo=UTC))
    assert result["selected"]["plan"]["inference_profile_id"] == "gpu"
    assert result["candidates"][0]["prefill_tps"] == 200
    assert result["candidates"][0]["evidence_id"] in result["candidates"][0]["explanation"]
    changed = run(str(vessel), str(matrix), str(benchmarks), workload="pp512", current_runtimes=(RuntimeIdentity(runtime_id="llama.cpp", build_id="different-binary"),), workload_spec=workload, evidence_not_before=datetime(2000, 1, 1, tzinfo=UTC))
    assert changed["selected"] is None

def test_uncontrolled_cache_replays_throughput_but_cannot_answer_cold_or_warm_request(tmp_path):
    profile = _profile("gpu", "ANC-G0")
    observation = _observation(profile, 40)
    observation.workload.cold = None
    vessel = _write_vessel(tmp_path)
    matrix = _write_matrix(tmp_path, [profile])
    benchmarks = _write_benchmarks(tmp_path, [observation])
    for cold in (None, False, True):
        requested = observation.workload.model_copy(update={"cold": cold})
        result = run(str(vessel), str(matrix), str(benchmarks), workload_spec=requested,
                     current_runtimes=(observation.runtime,), evidence_not_before=datetime(2000, 1, 1, tzinfo=UTC))
        assert result["requested_cold"] is cold
        assert result["candidates"][0]["evidence_id"] == (observation.id if cold is None else None)
