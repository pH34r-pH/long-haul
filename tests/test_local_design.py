"""Reviewed designs, executable examples, and evidence-driven retry routing."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from long_haul.work import local_specified as sd
from long_haul.work.local_context import _budgeted_completion
from long_haul.work.local_design import focus, localize, public_check
from long_haul.work.local_handoff import Example, load_record
from long_haul.work.local_project import Project, ProjectReply, compile_project
from long_haul.work.local_retrieval import Source

ROOT = Path(__file__).parent / "fixtures"
KIT = os.environ.get("SPECIFIED_DEVELOPMENT_KIT")


def test_focus_is_direct_and_excludes_unrelated_bodies():
    file = Source("a.py", "def a():\n    pass\n\ndef b():\n    return 'unrelated'\n")
    (view,) = focus([file], [("a.py", "a")])
    assert view.text == "def a():\n    pass\n"
    assert "unrelated" in file.text
    with pytest.raises(ValueError, match="one top-level"):
        focus([file], [("a.py", "missing")])


def test_example_types_and_literal_inputs(monkeypatch, tmp_path):
    import runpy
    import sys

    monkeypatch.setitem(sys.modules, "stub", SimpleNamespace(identity=lambda x: x))

    def check(raw, result):
        return public_check(
            "stub.py", "identity", [Example(case="A", given=raw, expected=result)]
        )

    def run(script):
        probe = tmp_path / "probe.py"
        probe.write_text(script, encoding="utf8")
        runpy.run_path(str(probe))

    run(check("None", "None"))
    run(check("((1, 2),)", "(1, 2)"))
    with pytest.raises(AssertionError):
        run(check("(1,)", "True"))
    for invalid in ("__import__('sys')", "1e999", "lambda: 42"):
        with pytest.raises(ValueError):
            check(invalid, "None")


def test_plan_spends_one_shared_budget():
    session = SimpleNamespace(
        prepare=lambda m: (m, 8),
        complete=lambda *a, **kw: (kw["max_output"], {"generated_tokens": 64}),
    )
    calls = []
    ask = _budgeted_completion(session, 640, calls)
    assert ask("design", [], 100) == 224
    assert ask("implementation", [], 100) == 576
    assert [c["phase"] for c in calls] == ["design", "implementation"]


@pytest.fixture
def project():
    data = load_record(ROOT / "project-admission.json")
    data["clarifications"] = load_record(ROOT / "project-clarifications.json")
    data["design"] = load_record(ROOT / "project-design.json")
    data["design"]["mode"] = "plan-first"
    return Project.model_validate(data)


@pytest.mark.skipif(not KIT, reason="trusted kit needed")
def test_coverage_and_private_probes(project):
    def compile_now():
        return compile_project(ROOT / "project", project, Path(KIT))

    _, queue, _, trace = compile_now()
    first, *_, last = queue.values()
    assert first._plan_first and len(first._scripts) == 1
    assert len(last._scripts) == 7 and "  Two   words " not in last.contract.context
    assert "@checkpoint/capture/T001" in last._scripts
    assert localize(trace, ["@project/flow"], queue)["retry_from"] is None
    failure = localize(trace, ["@project/flow", "@checkpoint/capture/T001"], queue)
    assert failure["direct_owners"] == ["capture/T001"]
    project.design.checkpoints["capture/T001"][0].case = "oops"
    with pytest.raises(ValueError, match="not owned"):
        compile_now()
    project.design.tasks.pop("agenda/T002")
    with pytest.raises(ValueError, match="exact admitted"):
        compile_now()


def test_probe_guidance_rewinds_only_failed_producers(monkeypatch, project):
    request = SimpleNamespace(task="C", failed_cases=["@project/mixed"])
    monkeypatch.setattr(sd, "continuation", lambda *a: ({"A": 1, "B": 2}, request))

    def resume(**options):
        reply = ProjectReply(request_id="0" * 64, **options)
        return sd._resume(None, reply, project, {}, "agent", ["A", "B", "C"])

    assert resume(guidance="check order")[1] == "C"
    request.failed_cases.append("@checkpoint/B")
    assert resume(guidance="check order") == ({"A": 1}, "B")
    assert resume(answer={"replacement": "pass"})[1] == "C"
    assert resume(guidance="check order", retry_from="A") == ({}, "A")
