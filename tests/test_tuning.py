"""Scripted campaigns exercise the tuning policy without issuing real model requests."""
from copy import deepcopy
from hashlib import sha256

import pytest

from long_haul.benchmarks.campaign import CampaignTarget, crew_workloads, run_campaign
from long_haul.experiments.tuning import Review, SearchGrid, recommend
from long_haul.models import InferenceProfile, ModelArtifact, canonical_json
from long_haul.runtime import ExecutionResult, ProfileValidation, RuntimeIdentity


def _profile():
    return InferenceProfile(id="base", runtime_id="llama.cpp", strategy="resident",
                            artifact=ModelArtifact(foundation="fixture"), participating_resources=["cpu"],
                            options={"context_size": 4096, "nested": {"keep": 7}})


def test_grid_is_bounded_repeatable_and_independent_of_axis_order():
    axes = {"threads": [1, 2, 4, 8], "kv_cache": ["q8_0", "f16"], "draft_depth": [0, 1, 2]}
    base = _profile()
    grid = SearchGrid(axes=axes, budget=6, seed=9)
    trials = grid.expand(base)
    assert trials == SearchGrid(axes=dict(reversed(axes.items())), budget=6, seed=9).expand(base)
    assert trials != SearchGrid(axes=axes, budget=6, seed=8).expand(base)
    assert len({trial.id for trial in trials}) == len(trials) == 6
    assert all(trial.artifact == base.artifact and trial.participating_resources == ["cpu"]
               and trial.options["context_size"] == 4096 for trial in trials)
    trials[0].options["nested"]["keep"] = 8
    assert trials[1].options["nested"]["keep"] == base.options["nested"]["keep"] == 7


def test_grid_prunes_incompatible_expert_io_and_never_invents_trials():
    grid = SearchGrid(axes={"cpu_moe_layers": [0, 2], "expert_io": ["mmap", "direct"]}, budget=8)
    trials = grid.expand(_profile())
    assert sorted((t.options["cpu_moe_layers"], t.options["expert_io"]) for t in trials) == [
        (2, "direct"), (2, "mmap"),
    ]
    with pytest.raises(ValueError):
        grid.expand(_profile().model_copy(update={"runtime_id": "magnitude"}))


@pytest.mark.parametrize("axes", [
    {}, {"threads": []}, {"threads": [1, 1]}, {"gpu_layers": [True]}, {"threads": [2.0]},
    {"threads": [0]}, {"draft_depth": [3]}, {"context_size": [2**31]}, {"expert_io": ["direct"]},
    {"threads": list(range(1, 66)), "gpu_layers": list(range(65))}, {"unknown": [1]},
])
def test_invalid_or_unbounded_grids_are_refused(axes):
    with pytest.raises(ValueError):
        SearchGrid(axes=axes, budget=1).expand(_profile())


class _Fixture:
    runtime_id = "llama.cpp"

    def identity(self):
        return RuntimeIdentity(runtime_id=self.runtime_id, build_id="simulated")

    def validate(self, profile):
        return ProfileValidation.for_profile(profile, runtime=self.identity(), state="SUPPORTED",
                                             rationale="fixture", provenance="simulated")

    def execute(self, request):
        return ExecutionResult(request_id=request.request_id, runtime=self.identity(), success=True, output="fixture")


@pytest.fixture
def report(tmp_path):
    profiles = SearchGrid(axes={"threads": [1, 2]}, budget=2).expand(_profile())
    targets = [CampaignTarget(_Fixture(), profile) for profile in profiles]
    result = run_campaign(targets, crew_workloads(repetitions=3)[:2], tmp_path, parallelism=2, simulated=True)
    # Two simultaneous calls per batch. Fixed synthetic timings keep assertions
    # independent of the test machine. The persisted run stays untouched.
    for record, wall in zip(result["profiles"], [(1, 1, 9), (2, 2, 2)], strict=True):
        for run in record["runs"]:
            assert run["provenance"] == "simulated"
            run["batch_wall_seconds"] = wall[run["repetition"] - 1]
    return result


def _reviews(report):
    return [Review(request_id=run["request_id"], result_sha256=sha256(canonical_json(run["result"]).encode()).hexdigest(),
                   evaluator="independent-fixture", passed=True, verification_seconds=1 if index == 0 else 0)
            for index, profile in enumerate(report["profiles"]) for run in profile["runs"]]


def test_batch_time_counts_once_and_review_time_counts_per_check(report):
    original = deepcopy(report)
    elapsed = recommend(report)
    assert elapsed["provenance"] == "simulated"
    assert elapsed["promotion"] == "none" and elapsed["eligible_for_dispatch"] is False
    assert elapsed["candidate_for_retest"] == report["profiles"][0]["profile"]["id"]
    assert [p["median_round_seconds"] for p in elapsed["profiles"]] == [1, 2]
    reviews = _reviews(report)
    assert elapsed["result_sha256"] == {r.request_id: r.result_sha256 for r in reviews}
    checked = recommend(report, reviews[::-1])
    assert checked["basis"] == "elapsed_plus_external_checks"
    assert [p["median_round_seconds"] for p in checked["profiles"]] == [3, 2]
    assert checked["candidate_for_retest"] == report["profiles"][1]["profile"]["id"]
    assert all("expert_cache_hit_rate" not in review for review in checked["reviews"])
    assert report == original


@pytest.mark.parametrize("problem", ["omitted", "failed", "blank", "rejected", "tied"])
def test_a_single_eligible_profile_or_tie_cannot_win(report, problem):
    runs = report["profiles"][0]["runs"]
    if problem == "omitted":
        runs.pop()
    if problem == "failed":
        runs[0]["result"]["success"] = False
    if problem == "blank":
        runs[0]["result"]["output"] = "  "
    if problem == "tied":
        for run in runs:
            run["batch_wall_seconds"] = 2
    reviews = None
    if problem == "rejected":
        reviews = _reviews(report)
        reviews[0].passed = False
    result = recommend(report, reviews)
    assert result["candidate_for_retest"] is None
    if problem != "tied":
        assert result["profiles"][0]["median_round_seconds"] is None
    if problem == "omitted":
        assert not result["profiles"][0]["complete"]


@pytest.mark.parametrize("problem", ["missing", "empty", "duplicate", "extra", "superseded", "evaluator"])
def test_review_requires_an_exact_bijection_to_completed_requests(report, problem):
    reviews = _reviews(report)
    if problem == "missing":
        reviews.pop()
    if problem == "empty":
        reviews.clear()
    if problem == "duplicate":
        reviews.append(reviews[0])
    if problem == "extra":
        reviews.append(reviews[0].model_copy(update={"request_id": "extra"}))
    if problem == "superseded":
        report["profiles"][0]["runs"][0]["result"]["output"] = "different response"
    if problem == "evaluator":
        reviews[0].evaluator = "unrelated-evaluator"
    with pytest.raises(ValueError):
        recommend(report, reviews)


def test_no_returned_requests_supply_no_provenance_or_recommendation(report):
    for profile in report["profiles"]:
        profile["runs"].clear()
    result = recommend(report)
    assert result["candidate_for_retest"] is None and result["provenance"] is None


@pytest.mark.parametrize("problem", [
    "assignments", "ambiguous", "wall", "inconsistent", "request",
    "mixed", "estimated", "missing_profile", "duplicate_profile", "duplicate_assignment",
])
def test_invalid_campaigns_are_refused(report, problem):
    runs = report["profiles"][0]["runs"]
    if problem == "assignments":
        report["summary"][0]["planned"] += 1
    if problem == "ambiguous":
        runs.append(runs[0])
    if problem == "wall":
        runs[0]["batch_wall_seconds"] = float("inf")
    if problem == "inconsistent":
        runs[0]["batch_wall_seconds"] += 1
    if problem == "request":
        runs[0]["result"]["request_id"] = "substituted"
    if problem == "mixed":
        runs[0]["provenance"] = "measured"
    if problem == "estimated":
        for target in report["profiles"]:
            for run in target["runs"]:
                run["provenance"] = "estimated"
    if problem == "missing_profile":
        report["profiles"].pop()
    if problem == "duplicate_profile":
        report["profiles"].append({"profile": report["profiles"][0]["profile"], "runs": []})
    if problem == "duplicate_assignment":
        report["summary"].append(report["summary"][0])
    with pytest.raises(ValueError):
        recommend(report)
