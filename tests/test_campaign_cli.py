"""End-to-end experiment entry points with synthetic, in-memory adapters."""
import json
import sys

import pytest

from long_haul import __main__ as cli
from long_haul import benchmark_matrix
from long_haul.adapters.llama_cpp import LlamaCppAdapter, _inference_environment
from long_haul.adapters.magnitude import MagnitudeAdapter
from long_haul.benchmarks import BenchmarkStore
from long_haul.experiments import campaign_cli
from long_haul.models import InferenceProfile, Resource, Vessel
from long_haul.provider.backends import SlotLock
from long_haul.runtime import (
    ExecutionRequest,
    ExecutionResult,
    ProfileValidation,
    RuntimeIdentity,
)


def _vessel():
    return Vessel(id="fixture", name="fixture", class_name="station",
                  resources=[Resource(id="cpu", kind="cpu", model="scripted")])


def _target():
    return {"binary": "fixture", "profile": {
        "id": "a", "runtime_id": "llama.cpp", "strategy": "resident", "participating_resources": ["cpu"],
        "artifact": {"foundation": "same", "revision": "1"}, "options": {"model_path": "fixture.gguf"}}}


def test_cli_compares_matching_targets_and_joins_review_without_promotion(tmp_path, monkeypatch, capsys):
    class Fake:
        runtime_id = "llama.cpp"

        def __init__(self, binary):
            pass

        def identity(self):
            return RuntimeIdentity(runtime_id=self.runtime_id, build_id="fixture")

        def validate(self, profile):
            return ProfileValidation.for_profile(profile, runtime=self.identity(), provenance="simulated",
                                                 state="SUPPORTED", rationale="fixture")

        def execute(self, request):
            return ExecutionResult(request_id=request.request_id, runtime=self.identity(), success=True, output="ok")

    monkeypatch.setattr(campaign_cli, "LlamaCppAdapter", Fake)
    monkeypatch.setattr(campaign_cli, "SlotLock", lambda: SlotLock(tmp_path / "fixture.lock"))
    monkeypatch.setattr(cli, "_inventory", lambda args: _vessel())
    design, out, reviews = tmp_path / "config.json", tmp_path / "results", tmp_path / "reviews.json"
    design.write_text(json.dumps({"targets": [_target() | {"grid": {"axes": {"threads": [1, 2]}, "budget": 2}}],
                                  "parallelism": 1, "max_requests": 36}))
    monkeypatch.setattr(sys, "argv", ["long_haul", "campaign", str(design), str(out)])
    cli.main()
    assert json.loads(capsys.readouterr().out)["completed"] == 36
    rows = BenchmarkStore(out / "benchmarks.jsonl").query()
    assert len(rows) == 36 and all(r.provenance == "simulated" and r.hardware_fingerprint for r in rows)
    initial = json.loads((out / "recommendation.json").read_text())
    reviews.write_text(json.dumps([{"request_id": key, "result_sha256": digest, "evaluator": "test",
                                    "passed": True, "verification_seconds": 0.5, "kv_pressure": 0.4}
                                   for key, digest in initial["result_sha256"].items()]))
    reviewed = tmp_path / "checked.json"
    monkeypatch.setattr(sys, "argv", ["long_haul", "review-campaign", str(out / "campaign-report.json"),
                                     str(reviews), str(reviewed)])
    cli.main()
    result = json.loads(reviewed.read_text())
    assert result["basis"] == "elapsed_plus_external_checks" and not result["eligible_for_dispatch"]
    assert result["provenance"] == "simulated" and len(result["reviews"]) == 36
    with pytest.raises(SystemExit):
        cli.main()  # immutable prior report
    path = out / "campaign-report.json"
    for issue in ("profile", "provenance", "batch", "wall_time", "response"):
        altered = json.loads(path.read_text())
        entry = altered["profiles"][0]
        if issue == "profile":
            entry["profile"]["options"]["threads"] = 81
        elif issue == "provenance":
            for target in altered["profiles"]:
                for row in target["runs"]:
                    row["provenance"] = "measured"
        elif issue == "wall_time":
            entry["runs"][0]["batch_wall_seconds"] = 100
        elif issue == "response":
            entry["runs"][0]["result"]["output"] = "replacement"
        else:
            entry["runs"][0]["batch"] = 999
        copied = out / f"{issue}.json"
        copied.write_text(json.dumps(altered))
        with pytest.raises(ValueError):
            campaign_cli._checked_report(copied)


def test_campaign_blocks_concurrent_model_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(campaign_cli, "SlotLock", lambda: SlotLock(tmp_path / "fixture.lock"))
    design = campaign_cli.Campaign(targets=[_target()], parallelism=2)
    with pytest.raises(ValueError, match="parallelism"):
        campaign_cli.compare(design, _vessel(), tmp_path / "parallel")
    contender = campaign_cli.SlotLock()
    assert contender.try_acquire()
    try:
        design.parallelism = 1
        with pytest.raises(RuntimeError, match="slot"):
            campaign_cli.compare(design, _vessel(), tmp_path / "busy")
    finally:
        contender.release()


def test_model_switch_preserves_order_and_never_ranks_distinct_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(campaign_cli, "SlotLock", lambda: SlotLock(tmp_path / "fixture.lock"))
    runtime = RuntimeIdentity(runtime_id="llama.cpp", build_id="fixture")
    monkeypatch.setattr(LlamaCppAdapter, "identity", lambda self: runtime)
    monkeypatch.setattr(LlamaCppAdapter, "validate", lambda self, profile: ProfileValidation.for_profile(
        profile, runtime=runtime, state="SUPPORTED", rationale="fixture", provenance="simulated"))
    monkeypatch.setattr(LlamaCppAdapter, "execute", lambda self, request: ExecutionResult(
        request_id=request.request_id, runtime=runtime, success=True, output="ok"))
    a, b = _target(), _target()
    b["profile"].update(id="b", artifact={"foundation": "other", "revision": "1"})
    design = campaign_cli.Campaign(mode="model-switch", targets=[a, b],
                                   workloads=[{"name": "switch", "prompt": "test", "repetitions": 4}])
    out = tmp_path / "switch"
    with pytest.raises(ValueError, match="distinct model selectors"):
        campaign_cli.compare(design, _vessel(), out)
    design.targets[1].profile.options["model_path"] = "other.gguf"
    result = campaign_cli.compare(design, _vessel(), out)
    assert result["completed"] == 8 and result["candidate_for_retest"] is None
    report = campaign_cli._checked_report(out / "campaign-report.json")
    for profile in report["profiles"]:
        for run in profile["runs"]:
            run["batch_wall_seconds"] = 10 if run["ordinal"] in {1, 2, 4, 6, 8} else 1
    comparison = campaign_cli.recommend(report)
    assert comparison["candidate_for_retest"] is None
    assert [(row["profile_id"], row["switches"], row["repeats"], row["difference_seconds"])
            for row in comparison["model_switch"]] == [("a", 2, 1, 9), ("b", 2, 2, 9)]
    report["profiles"][0]["runs"][0]["result"]["success"] = False
    assert campaign_cli.recommend(report)["model_switch"] == []
    design.targets[1].profile.options["threads"] = 2
    with pytest.raises(ValueError, match="identical runtime"):
        campaign_cli.compare(design, _vessel(), tmp_path / "invalid")


def test_magnitude_configuration_is_explicit_and_unknown_until_qualified():
    value = _target()["profile"]
    value.update(runtime_id="magnitude", strategy="managed", options={"server_port": 10100, "model_id": "exact"})
    target = campaign_cli.Target(profile=value, runtime=RuntimeIdentity(runtime_id="magnitude", build_id="abc"))
    actual, = target.build(_vessel())
    assert isinstance(actual.adapter, MagnitudeAdapter)
    assert not actual.explore_unknown and actual.adapter.validate(actual.profile).state.value == "UNKNOWN"
    with pytest.raises(ValueError):
        target.model_copy(update={"binary": "ambiguous"}).build(_vessel())


def test_cli_refuses_an_unmatched_artifact_or_unknown_resource(tmp_path):
    a, b = _target(), _target()
    b["profile"].update(id="b", artifact={"foundation": "different", "revision": "1"})
    with pytest.raises(ValueError, match="one exact"):
        campaign_cli.compare(campaign_cli.Campaign(targets=[a, b]), _vessel(), tmp_path / "results")
    a["profile"].update(participating_resources=["missing"])
    with pytest.raises(ValueError, match="known participating"):
        campaign_cli.Target(**a).build(_vessel())


def test_expert_trials_apply_their_exact_controls():
    profile = InferenceProfile.model_validate(_target()["profile"])
    profile.strategy = "gpu-offload"
    profile.options.update(gpu_layers=99, draft_depth=2, kv_cache="q8_0", cpu_moe_layers=4, expert_io="direct")
    request = ExecutionRequest(request_id="id", profile=profile, prompt="test")
    adapter = LlamaCppAdapter("fixture")
    args = adapter._command(request)
    for key, value in {"-ncmoe": "4", "-ctk": "q8_0", "-ctv": "q8_0", "--spec-draft-n-max": "2"}.items():
        assert args[args.index(key) + 1] == value
    assert _inference_environment(request)["LLAMA_MOE_CACHE_DIRECT_IO"] == "1"
    profile.options["cpu_moe_layers"] = 0
    with pytest.raises(ValueError, match="expert I/O"):
        adapter._command(request)


@pytest.mark.parametrize("tuning", [{"kv_cache": "q8_0"}, {"draft_depth": 1}])
def test_matrix_execution_does_not_qualify_experimental_cpu_flags(tuning):
    profile = InferenceProfile.model_validate(_target()["profile"])
    profile.options.update(tuning)
    runtime = RuntimeIdentity(runtime_id="llama.cpp", build_id="fixture")
    result = ExecutionResult(request_id="id", runtime=runtime, success=True, output="ok")
    workload = benchmark_matrix.MatrixWorkload(name="trial", prompt="test")
    assert benchmark_matrix._measured_validation(profile, result).state.value == "UNKNOWN"
    assert benchmark_matrix._observation(profile, workload, result).placement_evidence == "unverified"
