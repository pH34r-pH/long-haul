import json
import os
import sys
from pathlib import Path

import pytest
import yaml

from long_haul.adapters.llama_cpp import LlamaCppAdapter
from long_haul.benchmark_matrix import run
from long_haul.models import InferenceProfile, ModelArtifact
from long_haul.runtime import ExecutionRequest, FailureClass, ValidationState

pytestmark = pytest.mark.skipif(os.name != "posix", reason="fixture executable uses a POSIX shebang")


@pytest.fixture
def fixture_runtime(tmp_path: Path) -> Path:
    path = tmp_path / "llama-cli"
    path.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('fixture llama.cpp 1.0')\n"
        "else:\n"
        "    print('fixture output')\n"
        "    print('llama_perf_context_print: load time = 125.00 ms', file=sys.stderr)\n"
        "    print('llama_perf_context_print: prompt eval time = 20.00 ms / 4 tokens (200.00 tokens per second)', file=sys.stderr)\n"
        "    print('llama_perf_context_print: eval time = 80.00 ms / 8 runs (100.00 tokens per second)', file=sys.stderr)\n"
    )
    path.chmod(0o700)
    return path


def accelerated_profile(tmp_path: Path) -> InferenceProfile:
    model = tmp_path / "model.gguf"
    model.write_bytes(b"fixture")
    return InferenceProfile(
        id="anc-g1",
        runtime_id="llama.cpp",
        strategy="gpu_offload",
        artifact=ModelArtifact(foundation="fixture", quantization="Q4"),
        participating_resources=["ANC-G1"],
        options={
            "model_path": str(model),
            "gpu_layers": 20,
            "cuda_visible_devices": "1",
        },
    )


def test_accelerated_profile_requires_explicit_exploration(fixture_runtime, tmp_path):
    profile = accelerated_profile(tmp_path)
    adapter = LlamaCppAdapter(fixture_runtime)

    validation = adapter.validate(profile)
    assert validation.state is ValidationState.UNKNOWN

    denied = adapter.execute(
        ExecutionRequest(request_id="denied", profile=profile, prompt="test")
    )
    assert denied.success is False
    assert denied.error_class is FailureClass.RUNTIME

    measured = adapter.execute(
        ExecutionRequest(
            request_id="measured",
            profile=profile,
            prompt="test",
            allow_unknown_runtime=True,
        )
    )
    assert measured.success is True
    assert measured.runtime == adapter.identity()
    assert "cuda" not in measured.runtime.backends
    assert "accelerated_execution" not in measured.runtime.capabilities
    assert measured.timings.load_seconds == pytest.approx(0.125)
    assert measured.timings.prompt_tokens == 4
    assert measured.timings.generated_tokens == 8
    assert measured.timings.prefill_tps == pytest.approx(200)
    assert measured.timings.decode_tps == pytest.approx(100)


def _write_cpu_gpu_manifest(tmp_path):
    manifest = tmp_path / "matrix.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "artifact": {"foundation": "fixture", "quantization": "Q4"},
                "profiles": [
                    {
                        "id": "anc-cpu",
                        "strategy": "resident",
                        "resources": ["ANC-C0"],
                    },
                    {
                        "id": "anc-g0",
                        "strategy": "gpu_offload",
                        "resources": ["ANC-G0"],
                        "explore_unknown": True,
                        "options": {
                            "gpu_layers": 20,
                            "cuda_visible_devices": "0",
                        },
                    },
                ],
                "workloads": [
                    {
                        "name": "short",
                        "prompt": "Return exactly: LONG_HAUL_OK",
                        "max_tokens": 8,
                    }
                ],
            }
        )
    )
    return manifest


@pytest.mark.parametrize("report_counts", [True, False])
def test_manifest_matrix_records_cpu_and_exploratory_gpu(fixture_runtime, tmp_path, report_counts):
    if not report_counts:
        source = fixture_runtime.read_text()
        fixture_runtime.write_text(source.replace("4 tokens", "unknown tokens").replace("8 runs", "unknown runs"))
    model = tmp_path / "model.gguf"
    model.write_bytes(b"fixture")
    manifest = _write_cpu_gpu_manifest(tmp_path)

    output = tmp_path / "result"
    report = run(
        str(fixture_runtime),
        str(model),
        str(manifest),
        str(output),
        timeout_seconds=5,
    )

    assert report["schema"] == "long-haul-benchmark-matrix/v1"
    lines = (output / "benchmarks.jsonl").read_text().splitlines()
    assert len(lines) == 2
    observations = [json.loads(line) for line in lines]
    assert {item["profile"]["id"] for item in observations} == {"anc-cpu", "anc-g0"}
    for observation in observations:
        assert observation["schema_version"] == (3 if observation["profile"]["id"] == "anc-g0" else 2)
        assert observation["workload"] == {
            "name": "short", "prompt_tokens": 4 if report_counts else None,
            "output_tokens": 8 if report_counts else None, "cold": None,
        }
        assert observation["decode_tps"] == 100
    gpu = next(item for item in report["profiles"] if item["profile"]["id"] == "anc-g0")
    assert gpu["preflight"]["state"] == "UNKNOWN"
    assert gpu["measured_validation"]["state"] == "UNKNOWN"
    assert "requires independent measured evidence" in gpu["measured_validation"]["rationale"]
    gpu_observation = next(item for item in observations if item["profile"]["id"] == "anc-g0")
    assert gpu_observation["runtime"] == gpu["preflight"]["runtime"]
    assert gpu_observation["runtime"] == gpu["measured_validation"]["runtime"]
    assert gpu_observation["placement_evidence"] == "unverified"

    # Replayed execution metrics retain their exact probe identity; they do not
    # certify actual accelerator placement or authorize normal scheduling.
    from long_haul.benchmarks import BenchmarkObservation
    from long_haul.models import Resource, Vessel
    from long_haul.runtime import ProfileValidation
    from long_haul.scheduler import MissionRequirements, Scheduler

    profile = InferenceProfile.model_validate(gpu["profile"])
    assert gpu["preflight"]["profile_fingerprint"] == profile.fingerprint
    assert gpu["measured_validation"]["profile_fingerprint"] == profile.fingerprint
    validation = ProfileValidation.model_validate(gpu["measured_validation"])
    observation = BenchmarkObservation.model_validate(gpu_observation)
    vessel = Vessel(id="fixture", name="fixture", class_name="station",
                    resources=[Resource(id="ANC-G0", kind="gpu")])
    runtime = LlamaCppAdapter(fixture_runtime).identity()
    scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation], current_runtimes=[runtime])
    candidate = scheduler.evaluate(MissionRequirements(id="fixture"), scheduler.generate([profile])[0], profile)
    assert not candidate.eligible
    assert any("runtime profile unknown outside exploration" in reason for reason in candidate.reasons)
    assert candidate.evidence is None


def test_resident_profile_with_explicit_gpu_layers_does_not_claim_cpu_placement(fixture_runtime, tmp_path):
    from long_haul.benchmark_matrix import (
        MatrixWorkload,
        _measured_validation,
        _observation,
    )

    profile = accelerated_profile(tmp_path).model_copy(update={"strategy": "resident"})
    adapter = LlamaCppAdapter(fixture_runtime)
    assert adapter.validate(profile).state is ValidationState.UNKNOWN
    denied = adapter.execute(ExecutionRequest(request_id="denied", profile=profile, prompt="fixture"))
    assert not denied.success and denied.error_class is FailureClass.RUNTIME
    result = adapter.execute(ExecutionRequest(request_id="fixture", profile=profile, prompt="fixture",
                                              allow_unknown_runtime=True))
    assert result.success and result.runtime == adapter.identity()
    validation = _measured_validation(profile, result)
    observation = _observation(profile, MatrixWorkload(name="fixture", prompt="fixture"), result)
    assert validation.state is ValidationState.UNKNOWN
    assert observation.schema_version == 3 and observation.placement_evidence == "unverified"
