import json
from hashlib import sha256
from threading import Barrier

import pytest

from long_haul import benchmark_matrix
from long_haul.benchmarks import BenchmarkStore, campaign
from long_haul.benchmarks.campaign import (
    CampaignTarget,
    MatrixWorkload,
    crew_workloads,
    run_campaign,
)
from long_haul.models import InferenceProfile, ModelArtifact, canonical_json
from long_haul.runtime import (
    ExecutionResult,
    FailureClass,
    ProfileValidation,
    RuntimeIdentity,
    Timing,
)

HARDWARE = "hardware-v1:" + "a" * 64


class Adapter:
    def __init__(self, output, calls, state="SUPPORTED", runtime_id="a"):
        self.output = output
        self.calls = calls
        self.runtime_id = runtime_id
        self.state = state

    def identity(self):
        return RuntimeIdentity(runtime_id=self.runtime_id, build_id="fixture")

    def validate(self, profile):
        assert (self.output / "campaign-plan.json").is_file()
        return ProfileValidation.for_profile(profile, runtime=self.identity(), state=self.state, rationale="fixture")

    def execute(self, request):
        self.calls.append(request)
        return ExecutionResult(request_id=request.request_id, runtime=self.identity(), success=True,
                               output="I passed all tests", timings=Timing(prompt_tokens=7, generated_tokens=3),
                               diagnostics={"expert_loads": 7})


def target(adapter, name, **kwargs):
    profile = InferenceProfile(id=name, runtime_id=adapter.runtime_id, strategy="resident",
                               artifact=ModelArtifact(foundation="fixture"), participating_resources=["cpu"])
    return CampaignTarget(adapter, profile, hardware_fingerprint=HARDWARE, **kwargs)


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _assert_plan_and_status(out, calls, report):
    plan = json.loads((out / "campaign-plan.json").read_text())
    assert plan.pop("plan_digest") == sha256(canonical_json(plan).encode()).hexdigest() == report["plan_digest"]
    assert [item["profile_id"] for item in plan["execution_order"]] == list("ABBA")
    assert report["status"] == "completed" and report["completed"] == 4
    assert report["skipped"] == report["failed"] == 0
    assert [request.profile.id for request in calls] == list("ABBA")
    assert len({request.request_id for request in calls}) == len(calls)


def _assert_requests_match_workload(calls, work):
    for request in calls:
        assert request.prompt == work.prompt and request.seed == 0 and request.temperature == 0.3
        assert request.context_tokens == 512 and request.max_tokens == 8 and request.prompt_mode == "rendered"


def _assert_report_profiles_and_observations(out, report):
    for profile in report["profiles"]:
        assert "measured_validation" not in profile and "accepted" not in profile
        for run in profile["runs"]:
            assert run["elapsed_seconds"] >= 0 and run["result"]["diagnostics"] == {"expert_loads": 7}
    observations = BenchmarkStore(out / "benchmarks.jsonl").query()
    assert len(observations) == 4 and len({o.workload.request_digest for o in observations}) == 1
    assert all(o.placement_evidence == "unverified" and o.hardware_fingerprint == HARDWARE
               and o.workload.cold is None and o.provenance == "simulated" for o in observations)


def _assert_campaign_report(out, calls, work, report):
    _assert_plan_and_status(out, calls, report)
    _assert_requests_match_workload(calls, work)
    _assert_report_profiles_and_observations(out, report)


def test_counterbalanced_traffic_has_an_immutable_plan_and_no_acceptance(tmp_path):
    calls = []
    work = MatrixWorkload(name="control", prompt="return 1", seed=0, repetitions=2, max_tokens=8,
                          context_tokens=512, prompt_mode="rendered", temperature=0.3)
    campaigns = []
    for directory in ("first", "repeat"):
        out = tmp_path / directory
        a, b = Adapter(out, calls), Adapter(out, calls, runtime_id="b")
        report = run_campaign([target(a, "A"), target(b, "B")], [work], out, simulated=True)
        campaigns.append(report["plan_digest"])
        _assert_campaign_report(out, calls, work, report)
        calls.clear()
    assert len(set(campaigns)) == 1


def test_fixture_order_and_observed_request_identity():
    cases = crew_workloads()
    assert crew_workloads() == cases
    by_name = {case.name: case for case in cases}
    assert {c.shape for c in cases} >= {"independent", "shared-prefix", "resumption",
                                       "engineering", "deliberation", "repository"}
    assert "Scripted independent positions" in by_name["reconcile"].prompt
    assert "convert_17.py" in by_name["investigate"].prompt
    assert by_name["plan"].prompt.splitlines()[0] == by_name["challenge"].prompt.splitlines()[0]
    assert by_name["plan"].prompt != by_name["challenge"].prompt
    case = by_name["resume"]
    timing = Timing(prompt_tokens=99, generated_tokens=18)
    workload = case.observed(timing)
    assert workload.request_digest and workload.cold is None
    for change in ({"shape": "independent"}, {"seed": 5}, {"prompt": "other"}, {"max_tokens": 7}):
        assert case.model_copy(update=change).observed(timing) != workload
    assert case.model_copy(update={"repetitions": 7}).observed(timing) == workload


def test_partial_results_survive_interrupt_and_cannot_be_overwritten(tmp_path):
    class Interrupted(Adapter):
        def execute(self, request):
            raise KeyboardInterrupt

    calls = []
    targets = [target(Adapter(tmp_path, calls), "A"), target(Interrupted(tmp_path, calls), "B")]
    with pytest.raises(KeyboardInterrupt):
        run_campaign(targets, [crew_workloads()[0]], tmp_path, simulated=True)
    journal = tmp_path / "campaign-runs.jsonl"
    previous = journal.read_bytes()
    assert [row["event"] for row in rows(journal)] == [
        "preflight", "preflight", "started", "finished", "started", "interrupted",
    ]
    assert len(rows(tmp_path / "benchmarks.jsonl")) == 1
    assert not (tmp_path / "campaign-report.json").exists()
    with pytest.raises(FileExistsError):
        run_campaign(targets, [crew_workloads()[0]], tmp_path, simulated=True)
    assert journal.read_bytes() == previous


def test_worker_interrupt_preserves_returned_peer_in_same_batch(tmp_path):
    cases = crew_workloads(1)[:2]

    class Interrupted(Adapter):
        def execute(self, request):
            if request.prompt == cases[0].prompt:
                raise KeyboardInterrupt
            return super().execute(request)

    with pytest.raises(KeyboardInterrupt):
        run_campaign([target(Interrupted(tmp_path, []), "A")], cases, tmp_path, simulated=True, parallelism=2)
    assert [row["event"] for row in rows(tmp_path / "campaign-runs.jsonl")] == [
        "preflight", "started", "started", "interrupted", "finished",
    ]
    assert [o.workload.name for o in BenchmarkStore(tmp_path / "benchmarks.jsonl").query()] == [cases[1].name]


def test_managed_timeout_stops_the_campaign_before_another_profile_starts(tmp_path):
    class Timeout(Adapter):
        def execute(self, request):
            result = super().execute(request)
            result.success, result.error_class = False, FailureClass.TIMEOUT
            return result

    calls = []
    first = target(Timeout(tmp_path, calls), "A")
    first.profile.strategy = "managed"
    second = target(Adapter(tmp_path, calls), "B")
    report = run_campaign([first, second], [crew_workloads()[0]], tmp_path, simulated=True)
    assert [r.profile.id for r in calls] == ["A"]
    assert (report["completed"], report["failed"], report["skipped"]) == (1, 1, 3)
    assert "reconciliation" in rows(tmp_path / "campaign-runs.jsonl")[-1]["reason"]


@pytest.mark.parametrize("failure", ["throw", "wrong_id", "wrong_runtime", "timeout", "bad_timing"])
def test_untrusted_results_and_failed_attempts_stay_in_history(tmp_path, failure):
    class Failing(Adapter):
        def execute(self, request):
            result = super().execute(request)
            if failure == "throw":
                raise OSError("fixture failed")
            if failure == "wrong_id":
                result.request_id = "unrelated"
            if failure == "wrong_runtime":
                result.runtime.build_id = "substitution"
            if failure == "bad_timing":
                result.timings.ttft_seconds = float("nan")
            if failure == "timeout":
                result.success, result.error_class = False, FailureClass.TIMEOUT
            return result

    calls = []
    targets = [target(Failing(tmp_path, calls), "A"), target(Adapter(tmp_path, calls), "B")]
    report = run_campaign(targets, [crew_workloads()[0]], tmp_path, simulated=True)
    assert report["status"] == "partial" and report["planned"] == 4
    assert (report["completed"], report["failed"], report["skipped"]) == (3, 1, 1)
    assert [r.profile.id for r in calls] == list("ABB")
    records = BenchmarkStore(tmp_path / "benchmarks.jsonl").query()
    assert len(records) == 3 and records[0].error.startswith("FAIL_")
    assert [r.error for r in records[1:]] == [None, None]


def test_unsupported_unbound_and_opt_in_unknown_targets(tmp_path):
    class Stale(Adapter):
        def validate(self, profile):
            result = super().validate(profile)
            result.hardware_fingerprint = "hardware-v1:" + "f" * 64
            return result

    calls = []
    targets = [target(Adapter(tmp_path, calls, "UNSUPPORTED"), "unsupported", explore_unknown=True),
               target(Adapter(tmp_path, calls, "UNKNOWN"), "unapproved"),
               target(Stale(tmp_path, calls), "different-hardware"),
               target(Adapter(tmp_path, calls, "UNKNOWN"), "exploration", explore_unknown=True)]
    report = run_campaign(targets, [crew_workloads(1)[0]], tmp_path, simulated=True)
    assert report["skipped"] == 3 and report["completed"] == 1
    assert calls[0].profile.id == "exploration" and calls[0].allow_unknown_runtime


def test_budgets_apply_before_dispatch(tmp_path, monkeypatch):
    calls = []
    now = [1.0]

    class Slow(Adapter):
        def execute(self, request):
            now[0] += request.timeout_seconds
            return super().execute(request)

    monkeypatch.setattr(campaign.time, "monotonic", lambda: now[0])
    targets = [target(Slow(tmp_path, calls), "A")]
    cases = [crew_workloads()[0]]
    for options in ({"max_requests": 1}, {"timeout_seconds": float("nan")}, {"budget_seconds": 0},
                    {"parallelism": 0}, {"parallelism": 9}, {"parallelism": True}):
        with pytest.raises(ValueError):
            run_campaign(targets, cases, tmp_path, simulated=True, **options)
    assert not calls and not list(tmp_path.iterdir())
    report = run_campaign(targets, cases, tmp_path, simulated=True, budget_seconds=2)
    assert [c.timeout_seconds for c in calls] == [2]
    assert report["skipped"] == 1


def test_only_matching_traffic_overlaps_and_records_independent_results(tmp_path):
    cases = crew_workloads(1)
    overlaps = {work.prompt for work in cases if work.shape in ("independent", "shared-prefix")}
    barrier = Barrier(2, timeout=3)

    class Concurrent(Adapter):
        def execute(self, request):
            if request.prompt in overlaps:
                barrier.wait()
            result = super().execute(request)
            if request.prompt == cases[0].prompt:
                result.success, result.error_class = False, FailureClass.EXECUTION
            return result

    report = run_campaign([target(Concurrent(tmp_path, []), "A")], cases, tmp_path,
                          parallelism=8, simulated=True)
    runs = report["profiles"][0]["runs"]
    assert [r["workload"] for r in runs] == [work.name for work in cases]
    assert [r["batch"] for r in runs] == [1, 1, 2, 2, 3, 4, 5, 6, 7]
    assert [r["width"] for r in runs] == [2] * 4 + [1] * 5
    assert all(r["batch_wall_seconds"] >= r["elapsed_seconds"] >= 0 for r in runs)
    assert runs[0]["batch_wall_seconds"] == runs[1]["batch_wall_seconds"]
    assert report["planned"] == report["completed"] == len(cases)
    assert report["failed"] == 1 and report["summary"][0]["median_elapsed_seconds"] is None
    assert report["summary"][1]["successful"] == 1
    observations = BenchmarkStore(tmp_path / "benchmarks.jsonl").query()
    assert observations[0].workload != cases[0].observed(Timing(prompt_tokens=7, generated_tokens=3))


def test_matrix_keeps_v1_report_and_binds_actual_order_to_profile_hardware(tmp_path, monkeypatch):
    calls = []
    adapter = Adapter(tmp_path, calls, runtime_id="llama.cpp")
    monkeypatch.setattr(benchmark_matrix, "LlamaCppAdapter", lambda _: adapter)
    manifest = tmp_path / "matrix.json"
    manifest.write_text(json.dumps({
        "artifact": {"foundation": "fixture"},
        "profiles": [{"id": name, "strategy": "resident", "resources": ["cpu"],
                      "hardware_fingerprint": HARDWARE} for name in "ABC"],
        "workloads": [{"name": "short", "prompt": "one", "repetitions": 3},
                      {"name": "once", "prompt": "two"}],
    }))
    report = benchmark_matrix.run("fixture", "fixture.gguf", str(manifest), str(tmp_path))
    assert report["schema"] == "long-haul-benchmark-matrix/v1"
    assert report["planned"] == report["completed"] == 12
    assert [r.profile.id for r in calls if r.prompt == "one"] == list("ABCBCACAB")
    assert [r.profile.id for r in calls if r.prompt == "two"] == list("ABC")
    for profile in report["profiles"]:
        assert profile["measured_validation"]["hardware_fingerprint"] == HARDWARE
    observations = rows(tmp_path / "benchmarks.jsonl")
    assert all(o["hardware_fingerprint"] == HARDWARE and o["workload"]["cold"] is None for o in observations)
    assert json.loads((tmp_path / "matrix-report.json").read_text()) == report
