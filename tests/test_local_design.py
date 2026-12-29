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
def test_order_review_is_advisory_and_preserves_admission(project):
    from long_haul.work.local_design import Operation

    key = "capture/T002"
    op = Operation(
        kind="map", order="input",
        boundaries=[Example(
            case="CASE-002", given="[('a', 'one'), ('b', 'two')]",
            expected="[('b', 'two'), ('a', 'one')]",
        )],
    )
    project.design.tasks[key].operation = op
    original = project.model_dump()
    report = {}
    _, queue, _, _ = compile_project(ROOT / "project", project, Path(KIT), report=report)
    warning, = report["order_warnings"]
    assert warning["task"] == key and warning["given"] == op.boundaries[0].given
    assert not report["findings"] and project.model_dump() == original
    assert "Preserve input order" in queue[key].contract.context
    op.order = "specified"
    corrected = {}
    compile_project(ROOT / "project", project, Path(KIT), report=corrected)
    assert "order_warnings" not in corrected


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


@pytest.mark.skipif(not KIT, reason="trusted kit needed")
def test_operation_contract(project, monkeypatch, tmp_path):
    import runpy
    import sys

    from long_haul.work.local_design import Operation

    key = "capture/T002"
    plan = project.design.tasks[key]
    assert "operation" not in plan.model_dump()
    plan.operation = Operation.model_validate(
        {
            "kind": "group",
            "order": "input",
            "requires": ["capture/T001"],
            "boundaries": [
                {"case": "CASE-002", "given": "([('x', '')],)", "expected": "[]"}
            ],
        }
    )

    def compile_task():
        return compile_project(ROOT / "project", project, Path(KIT))[1][key]

    task = compile_task()
    assert "Preserve input order" in task.contract.context
    assert "Call normalize" in task.contract.context
    assert "([('x', '')],) => []" in task.contract.context
    assert task._review_inputs["examples"][-1]["given"] == "([('x', '')],)"
    probe = tmp_path / "test_probe.py"
    probe.write_text(task._scripts["@public/" + key], encoding="utf8")

    def normalize(text):
        return " ".join((text or "").split())

    def collect(rows):
        accepted = {}
        for k, v in rows:
            if text := clean(v):
                accepted.setdefault(k, text)
        return list(accepted.items())

    monkeypatch.setitem(sys.modules, "collect", SimpleNamespace(collect=collect))
    monkeypatch.setitem(sys.modules, "normalize", SimpleNamespace(normalize=normalize))

    def duplicate(text):
        return " ".join((text or "").split())

    clean = duplicate
    with pytest.raises(AssertionError, match="normalize"):
        runpy.run_path(str(probe))
    clean = normalize
    runpy.run_path(str(probe))
    plan.operation.boundaries[0].given = "([('z', None)],)"
    plan.operation.boundaries[0].expected = "None"
    with pytest.raises(ValueError, match="conflicting expected"):
        compile_task()
    plan.operation.boundaries[0].given = "([], 3)"
    with pytest.raises(ValueError, match="argument count"):
        compile_task()
    plan.operation.boundaries[0].given = "([('x', '')],)"
    plan.operation.boundaries[0].expected = "[('x', '')]"
    probe.write_text(compile_task()._scripts["@public/" + key], encoding="utf8")
    with pytest.raises(AssertionError, match="public example"):
        runpy.run_path(str(probe))
    plan.operation.boundaries[0].case = "absent"
    with pytest.raises(ValueError, match="case"):
        compile_task()
    plan.operation.boundaries[0].case = "CASE-002"
    plan.operation.requires = ["dependencies/T001"]
    with pytest.raises(ValueError, match="direct prerequisite"):
        compile_task()


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "sort", "order": "input"},
        {"requires": ["a/T001", "a/T001"]},
        {"boundaries": []},
        {"kind": "invented"},
        {"order": "unsure"},
    ],
)
def test_invalid_operation(change):
    from long_haul.work.local_design import Operation

    data = {
        "kind": "filter",
        "order": "input",
        "boundaries": [{"case": "C1", "given": "[]", "expected": "[]"}],
    }
    with pytest.raises(ValueError):
        Operation.model_validate({**data, **change})


def test_public_helper_probe_restores_profile_on_error(tmp_path, monkeypatch):
    import runpy
    import sys

    def broken():
        raise ValueError("failed in target")

    monkeypatch.setitem(
        sys.modules, "stub", SimpleNamespace(target=broken, helper=broken)
    )
    script = public_check(
        "stub.py",
        "target",
        [Example(case="C1", given="()", expected="None")],
        required=[("stub.py", "helper")],
    )
    probe = tmp_path / "probe.py"
    probe.write_text(script, encoding="utf8")
    previous = sys.getprofile()
    with pytest.raises(ValueError, match="failed in target"):
        runpy.run_path(str(probe))
    assert sys.getprofile() is previous


def test_equivalent_helper_copy_does_not_count(tmp_path, monkeypatch):
    import runpy
    import sys
    from types import FunctionType

    def helper(x):
        return x

    copy = FunctionType(helper.__code__.replace(), globals())
    monkeypatch.setitem(
        sys.modules, "stub", SimpleNamespace(target=copy, helper=helper)
    )
    script = public_check(
        "stub.py",
        "target",
        [Example(case="C1", given="1", expected="1")],
        required=[("stub.py", "helper")],
    )
    probe = tmp_path / "probe.py"
    probe.write_text(script, encoding="utf8")
    with pytest.raises(AssertionError, match="helper"):
        runpy.run_path(str(probe))


@pytest.mark.skipif(not KIT, reason="trusted kit needed")
def test_record_fields_bind_to_positional_types(project):
    from long_haul.work.local_design import Operation

    key = "capture/T002"
    plan = project.design.tasks[key]
    plan.operation = Operation(
        kind="filter", order="input", fields={"records": ["item_id", "title"]},
        boundaries=project.clarifications[key].examples,
    )

    def compile_now():
        return compile_project(ROOT / "project", project, Path(KIT))[1][key]

    assert "row[1] = title" in compile_now().contract.context
    for fields in ({"wrong": ["a", "b"]}, {"records": ["a"]}, {"records": ["a", "a"]}):
        with pytest.raises(ValueError):
            plan.operation = plan.operation.model_copy(update={"fields": fields})
            compile_now()


def test_source_receives_unmodified_arguments_per_example(tmp_path, monkeypatch):
    import runpy
    import sys

    def clipped(rows):
        return list(rows)

    module = SimpleNamespace(clipped=clipped, target=lambda rows: sorted(clipped(rows)))
    monkeypatch.setitem(sys.modules, "stub", module)
    script = public_check(
        "stub.py", "target",
        [Example(case="C1", given=rows, expected="[1, 2]") for rows in ("[1, 2]", "[2, 1]")],
        required=[("stub.py", "clipped")], source=("stub.py", "clipped"),
    )
    path = tmp_path / "probe.py"
    path.write_text(script)
    runpy.run_path(str(path))
    module.target = lambda rows: clipped(sorted(rows))
    with pytest.raises(AssertionError, match="original"):
        runpy.run_path(str(path))
    module.target = lambda rows: clipped(rows) if rows[0] == 1 else sorted(rows)
    with pytest.raises(AssertionError, match="original"):
        runpy.run_path(str(path))


@pytest.mark.skipif(not KIT, reason="trusted kit needed")
def test_private_suite_is_complete_disjoint_and_outside_worker(project):
    data = project.model_dump()
    suite = data["design"]["adversarial"] = {
        key: [{"case": note.examples[0].case, "given": given, "expected": "None"}]
        for (key, note), given in zip(project.clarifications.items(), [
            "'SENTINEL'", "[('SENTINEL', None)]", "'SENTINEL', {}, set()",
            "['SENTINEL'], {}, set()", "[('SENTINEL', None)], {}, set(), 1",
            "[('SENTINEL', None)], {}, set(), 1",
        ])
    }

    def compile_now():
        return compile_project(ROOT / "project", Project.model_validate(data), Path(KIT))[1]

    for task in compile_now().values():
        assert "SENTINEL" not in str((task.contract, task._scripts, task._review_inputs))
    suite["capture/T001"][0]["given"] = "(None,)"
    with pytest.raises(ValueError, match="overlap"):
        compile_now()
    del suite["capture/T001"]
    with pytest.raises(ValueError, match="every task"):
        compile_now()


def test_source_requires_matching_helper_and_parameters():
    from long_haul.work.local_design import Operation

    op = Operation(
        kind="sort", order="specified", source="clip/T001",
        boundaries=[Example(case="C", given="([], 0)", expected="[]")],
    )
    target = "ordered(xs: list[int], end: int) -> list[int]"
    with pytest.raises(ValueError, match="required helper"):
        op.describe(target, {})
    op.requires.append(op.source)
    helper = SimpleNamespace(signature="clip(xs: list[int]) -> list[int]")
    with pytest.raises(ValueError, match="matching"):
        op.describe(target, {op.source: helper})
    helper.signature = target.replace("ordered", "clip")
    assert "First call clip(xs, end)" in op.describe(target, {op.source: helper})[0]


def test_legacy_operation_has_no_implicit_constraints(project):
    from long_haul.work.local_design import Operation

    data = {
        "kind": "filter", "order": "input", "requires": [],
        "boundaries": [{"case": "C", "given": "[]", "expected": "[]"}],
    }
    assert Operation.model_validate(data).model_dump() == data
    assert "adversarial" not in project.design.model_dump()


def test_independent_check_rejects_input_mutation(tmp_path, monkeypatch):
    import runpy
    import sys

    def mutate(rows):
        rows.clear()
        return []

    monkeypatch.setitem(sys.modules, "stub", SimpleNamespace(target=mutate))
    code = public_check(
        "stub.py", "target", [Example(case="C", given="[1]", expected="[]")],
        independent=True,
    )
    probe = tmp_path / "check.py"
    probe.write_text(code)
    with pytest.raises(AssertionError, match="independent"):
        runpy.run_path(str(probe))


def test_field_labels_follow_the_source_result():
    from long_haul.work.local_design import Operation

    config = {
        "kind": "format", "order": "input", "requires": ["rank/T001"],
        "boundaries": [{"case": "C", "given": "[]", "expected": "''"}],
        "source_fields": ["position", "post_id"],
    }
    target = "render(posts: list[str]) -> str"
    helper = SimpleNamespace(signature="rank(posts: list[str]) -> list[tuple[int, str]]")
    helpers = {"rank/T001": helper}
    with pytest.raises(ValueError, match="source"):
        Operation.model_validate(config).describe(target, helpers)
    config["source"] = "rank/T001"
    op = Operation.model_validate(config)
    assert "row[1] = post_id" in op.describe(target, helpers)[-1]
    helper.signature = "rank(posts: list[str]) -> list[str]"
    with pytest.raises(ValueError, match="fields"):
        op.describe(target, helpers)


def test_unknown_private_evidence_requires_manual_review(project, tmp_path):
    order = list(project.design.tasks)
    results = dict.fromkeys(order, "PASS")
    results[order[1]] = "UNKNOWN"
    results[order[3]] = "FAIL"
    summary = {"completed": order, "pending": [], "candidate_commit": "c"}
    answers = {key: {"replacement": "pass"} for key in order}
    summary = sd._reject_final(tmp_path, summary, project, {}, "agent", answers, results)
    assert summary["disposition"] == "INCOMPLETE"
    assert summary["pending"] == order[1:]
    request = summary["escalation"]
    assert request["unverified_cases"] == ["@adversarial/" + order[1]]
    assert request["failed_cases"] == ["@adversarial/" + order[3]]
    assert request["task"] == order[1]
    assert list(load_record(tmp_path / "accepted-answers.json")) == order[:1]
