"""Local execution of a reviewed feature. The model has no authority over checks."""

import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest

from long_haul.work import local_specified as sd
from long_haul.work.local_git import LocalGit

FIXTURES = Path(__file__).parent / "fixtures"
KIT = os.environ.get("SPECIFIED_DEVELOPMENT_KIT")
TRACES = {"CASE-001": {"FR-001", "SC-001"}, "CASE-002": {"FR-002", "SC-001"}}


@pytest.fixture
def sample(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(FIXTURES / "specified", root)
    b = sd.Admission.model_validate_json((FIXTURES / "specified-admission.json").read_bytes())
    return root, b


def graph_file(root):
    return root / "build/execution-contract.yaml"


def compile_tasks(root, binding, plan=None, tasks=None):
    graph = sd._graph(root, binding, TRACES)
    requirements = {"FR-001": "helper", "FR-002": "price", "SC-001": "all pass"}
    plan = plan or {"T001": "## T001\nFR-001 SC-001", "T002": "## T002\nFR-002 SC-001"}
    tasks = tasks or {
        k: f"## {k}\nWrite code\nOutput: {v.paths[0]}\nCases: {v.tests[0]}" for k, v in graph.tasks.items()
    }
    return sd._compile(binding, graph, requirements, TRACES, plan, tasks)


def test_reversed_graph_is_ordered_and_prior_cases_are_retested(sample):
    root, binding = sample
    path = graph_file(root)
    raw = json.loads(path.read_bytes())
    raw["tasks"] = dict(reversed(list(raw["tasks"].items())))
    path.write_text(json.dumps(raw))
    queue = compile_tasks(root, binding)
    assert list(queue) == ["T001", "T002"]
    assert queue["T002"].core == ["app.py", "helper.py"]
    assert "FR-002 price" in queue["T002"].contract.context
    assert "FR-001" not in queue["T002"].contract.context
    assert [p.command for p in queue["T002"].contract.success_predicates] == [
        ["python", "check1.py"],
        ["python", "check2.py"],
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"parents": ["T002"]},
        {"parents": ["T009"]},
        {"parents": ["T002", "T002"]},
        {"paths": ["check2.py"]},
        {"tests": ["UNKNOWN"]},
        {"tests": ["CASE-002"]},
        {"tests": ["CASE-001", "CASE-001"]},
        {"commands": ["anything"]},
    ],
)
def test_invalid_graph_blocks_before_inference(sample, change):
    root, binding = sample
    path = graph_file(root)
    raw = json.loads(path.read_bytes())
    raw["tasks"]["T001"].update(change)
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError):
        compile_tasks(root, binding)


def test_incomplete_or_inconsistent_authority(sample):
    root, binding = sample
    with pytest.raises(ValueError, match="cite"):
        compile_tasks(root, binding, plan={"T001": "## T001\nFR-002"})
    with pytest.raises(ValueError, match="exact output"):
        compile_tasks(root, binding, tasks={"T001": "## T001\nOverwrite tests"})
    del binding.checks["CASE-002"]
    with pytest.raises(ValueError, match="independent check"):
        compile_tasks(root, binding)


def test_unobserved_or_unrelated_results_are_not_positive_evidence(sample):
    root, binding = sample
    graph = sd._graph(root, binding, TRACES)
    attempt = {
        "commit": "abc",
        "evidence": [
            {"predicate_id": "CASE-001", "state": "PASS", "artifact_fingerprint": "git:other"},
            {"predicate_id": "CASE-002", "state": "UNKNOWN", "artifact_fingerprint": "git:abc"},
        ],
    }
    evidence = sd._evidence(binding, graph, {}, TRACES, {"attempts": [attempt]})
    assert evidence["results"]["cases"] == {}


def pin(root, binding):
    git = LocalGit(root)
    git.run("init", "--quiet", "--template=")
    git.run("add", "--", ".")
    git.run("commit", "--quiet", "-m", "Freeze feature")
    binding.revision = git.run("rev-parse", "HEAD").decode().strip()
    return git


@pytest.mark.skipif(not shutil.which("git"), reason="Needs Git")
def test_stale_span_and_checker_overlap_are_rejected(sample, tmp_path):
    root, binding = sample
    git = pin(root, binding)
    queue = compile_tasks(root, binding)
    receipts = sd._validate(git, binding, queue)
    newer = git.commit(
        binding.revision, {"helper.py": ("100644", b"def units(grams):\n    return 42\n")}, tmp_path / "index"
    )
    with pytest.raises(ValueError, match="invalidated"):
        sd._bound_task(git, queue["T001"], newer, receipts["T001"])
    binding.checks["CASE-002"] = "helper.py"
    with pytest.raises(ValueError, match="authority"):
        sd._validate(git, binding, queue)


@pytest.mark.skipif(
    not KIT or os.name != "nt" or not shutil.which("git"), reason="Needs Windows, Git and trusted kit"
)
@pytest.mark.parametrize(
    "first,second,completed",
    [
        ("return 0", None, 0),
        ("return (grams + 249) // 250", "return 1", 1),
        ("return (grams + 249) // 250", "return min(180, 40 + 17 * units(grams)) if grams else 0", -1),
        ("return (grams + 249) // 250", "return min(180, 40 + 17 * units(grams)) if grams else 0", 2),
    ],
)
def test_pinned_kit_chain_and_evidence(sample, tmp_path, first, second, completed):
    root, binding = sample
    regression = completed == -1
    if regression:
        # A downstream implementation breaks the earlier independent check.
        completed = 1
        with (root / "check1.py").open("a") as f:
            f.write("\nfrom app import quote\nassert quote(0) is None\n")
    git = pin(root, binding)
    (root / "check1.py").write_text("raise AssertionError('dirty source')")
    replies = iter([first, second])
    prompts = []

    class Session:
        def prepare(self, messages):
            prompts.append(json.dumps(messages))
            return "prompt", 90

        def complete(self, *args, **kwargs):
            reply = next(replies)
            assert reply is not None
            return json.dumps({"replacement": reply}), {"generated_tokens": 12}

    @contextmanager
    def session(*args):
        yield Session()

    out = tmp_path / "output"
    out.mkdir()
    result = sd.run_plan(git, binding, out, kit=Path(KIT), session_factory=session)
    assert len(result["completed"]) == completed
    assert (result["disposition"] == "ACCEPTED") == (completed == 2)
    assert (out / "T002").exists() == bool(completed)
    assert not any("check1.py" in p or "3001" in p for p in prompts)
    report = json.loads((out / result["last_task"] / "gaps.json").read_bytes())
    assert bool(report["gaps"]) == (completed < 2)
    if completed:
        assert first in prompts[-1]
        assert len(json.loads((out / "T002/evidence.json").read_bytes())["results"]["cases"]) == 2
    if regression:
        assert report["requirements"]["freight#FR-001"]["status"] == "regressed"
        assert report["requirements"]["freight#FR-002"]["status"] == "satisfied"
    if completed == 2:
        assert report["revision"] == result["candidate_commit"]


@pytest.mark.skipif(
    not KIT or os.name != "nt" or not shutil.which("git"), reason="Needs Windows, Git and trusted kit"
)
def test_cli_repairs_with_case_id_only(sample, tmp_path, monkeypatch):
    import argparse

    from long_haul import local_cli
    from long_haul.adapters import local_llama

    root, binding = sample
    pin(root, binding)
    binding.budget.max_attempts = 2
    admission = tmp_path / "admission.json"
    admission.write_text(binding.model_dump_json())
    replies = iter(
        ["return 0", "return (grams + 249) // 250", "return min(180, 40 + 17 * units(grams)) if grams else 0"]
    )
    prompts = []

    class Session:
        def prepare(self, messages):
            prompts.append(json.dumps(messages))
            return "prompt", 90

        def complete(self, *args, **kwargs):
            return json.dumps({"replacement": next(replies)}), {"generated_tokens": 12}

    @contextmanager
    def session(**kwargs):
        yield Session()

    monkeypatch.setattr(local_llama, "local_completion", session)
    parser = argparse.ArgumentParser()
    local_cli.add_commands(parser.add_subparsers())
    out = tmp_path / "out"
    args = parser.parse_args(
        [
            "local",
            "plan",
            "--repo",
            str(root),
            "--kit",
            KIT,
            "--out",
            str(out),
            "--admission",
            str(admission),
            "--model",
            "example.gguf",
            "--llama-server",
            "server.exe",
        ]
    )
    assert local_cli.run(args) == 0
    assert "Failed case CASE-001" in prompts[1]
    assert "AssertionError" not in prompts[1] and "check1.py" not in prompts[1]
    assert "AssertionError" in (out / "T001/attempt-1/check-1.stderr").read_text()
    assert json.loads((out / "plan-result.json").read_bytes())["gaps"] == []


def machine_rows():
    return [
        {
            "case": "CASE-001",
            "state": state,
            "event": event,
            "target": "done" if event == "complete" or state == "done" else "open",
            "effect": "retain once",
        }
        for state in ("open", "done")
        for event in ("complete", "reopen")
    ]


@pytest.mark.parametrize("change", ["duplicate", "absent", "unknown", "foreign"])
def test_transition_contract_is_total_and_case_bound(change):
    rows = machine_rows()
    if change == "duplicate":
        rows.append(rows[0])
    elif change == "absent":
        rows.pop()
    elif change == "foreign":
        rows[1]["case"] = "other"
    else:
        rows[0]["target"] = "missing"
    with pytest.raises(ValueError):
        sd.Behavior(
            interface="step(event)",
            machine={"states": ["open", "done"], "events": ["complete", "reopen"], "transitions": rows},
        ).render(["CASE-001"])


def test_public_rules_are_scoped_to_the_leaf(sample):
    root, binding = sample
    path = graph_file(root)
    raw = json.loads(path.read_bytes())
    raw["tasks"]["T001"]["behavior"]["machine"] = {
        "states": ["open", "done"],
        "events": ["complete", "reopen"],
        "transitions": machine_rows(),
    }
    path.write_text(json.dumps(raw))
    queue = compile_tasks(root, binding)
    assert "done + reopen -> done" in queue["T001"].contract.context
    assert "501 grams" in queue["T001"].contract.context
    assert "501 grams" not in queue["T002"].contract.context


def test_answer_or_guidance_required():
    for value in [{}, {"guidance": " "}, {"guidance": "help", "answer": {"value": 3}}]:
        with pytest.raises(ValueError):
            sd.Reply(request_id="a" * 64, **value)


@pytest.mark.skipif(
    not KIT or os.name != "nt" or not shutil.which("git"), reason="Needs Windows, Git and trusted kit"
)
def test_duplicate_escalation_and_rechecked_continuation(sample, tmp_path):
    root, binding = sample
    git = pin(root, binding)
    binding.budget.max_attempts = 3
    prompts = []
    replies = iter(
        [
            "return (grams+249)//250",
            "return 1",
            "return 1",
            "return min(180, 40 + 17 * units(grams)) if grams else 0",
        ]
    )

    class Session:
        def prepare(self, messages):
            prompts.append(json.dumps(messages))
            return "prompt", 90

        def complete(self, *args, **kwargs):
            return json.dumps({"replacement": next(replies)}), {"generated_tokens": 12}

    @contextmanager
    def session(*args):
        yield Session()

    def run(name, audience="agent", **kwargs):
        dest = tmp_path / name
        dest.mkdir()
        return sd.run_plan(git, binding, dest, kit=Path(KIT), session_factory=session, audience=audience, **kwargs)

    failed = run("first")
    request = failed["escalation"]
    assert request["reason"] == "repeated_edit" and request["failed_cases"] == ["CASE-002"]
    assert request["completed"] == ["T001"] and request["remaining"] == ["T002"]
    assert len(prompts) == 3
    prior = tmp_path / "first"
    original = (prior / "plan-result.json").read_bytes()
    reply = sd.Reply(request_id=request["request_id"], guidance="Include handling once.")
    with pytest.raises(ValueError, match="match escalation"):
        run("stale", resume=prior, reply=reply.model_copy(update={"request_id": "0" * 64}))
    with pytest.raises(ValueError, match="owner"):
        run("owner", audience="human", resume=prior, reply=reply)
    success = run("continued", resume=prior, reply=reply)
    assert success["disposition"] == "ACCEPTED"
    assert "Include handling once." in prompts[-1] and len(prompts) == 4
    assert (prior / "plan-result.json").read_bytes() == original
    replay = json.loads((tmp_path / "continued/T001/result.json").read_bytes())["attempts"][0]
    assert replay["route"]["origin"] == "revalidated" and replay["evidence"][0]["state"] == "PASS"
    bad = run(
        "wrong", resume=prior, reply=sd.Reply(request_id=request["request_id"], answer={"replacement": "return 2"})
    )
    assert bad["disposition"] == "REJECTED" and len(prompts) == 4
    (prior / "accepted-answers.json").write_text("{}")
    with pytest.raises(ValueError, match="prefix"):
        run("tamper", resume=prior, reply=reply)
