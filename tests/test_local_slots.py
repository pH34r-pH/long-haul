"""Pinned edit slots, tool routing and host materialization."""
import json
import os
import shutil
from contextlib import contextmanager

import pytest

from long_haul.work.local_context import Source, TaskContext, implement
from long_haul.work.local_executor import LocalTask, _task_context, demo, run_task
from long_haul.work.local_slots import IntegerSlot, LinesSlot, resolve_slot


class Session:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def prepare(self, messages):
        return json.dumps(messages), 100

    def complete(self, prompt, count, **options):
        self.calls.append(options)
        return json.dumps(next(self.replies)), {"generated_tokens": 12}


def context(kind="calculate", text="VALUE = -1\n"):
    core = [Source("config.py", text)]
    spec = (LinesSlot(kind=kind, path="config.py", start=2, end=2) if kind == "lines"
            else IntegerSlot(kind=kind, path="config.py", name="VALUE"))
    return TaskContext("Compute payout for 139 units", core, [Source("rules", "29 per 13 units")],
                       [], slot=resolve_slot(spec, core))


def test_calculated_value_cannot_be_overwritten_by_the_editor():
    session = Session({"expression": "(139//13)*29"})
    packet, route = implement(session, context(text="VALUE  = -1  # café\r\n"), mode="auto",
                              reserve=1024, max_tokens=384)
    assert len(session.calls) == 1 and session.calls[0]["max_output"] == 96
    assert route["mode"] == "targeted" and route["calculation"]["result"] == 290
    assert packet["edits"] == [{"path": "config.py", "before": "VALUE  = -1  # café",
                                "after": "VALUE  = 290  # café"}]
    assert "café" not in json.dumps(route, ensure_ascii=False)


@pytest.mark.parametrize("expr", ["", "999", "1//0", "139**29"])
def test_failed_calculation_never_falls_through_to_an_editor(expr):
    s = Session({"expression": expr})
    with pytest.raises(ValueError):
        implement(s, context(), mode="targeted", reserve=1024)
    assert len(s.calls) == 1


@pytest.mark.parametrize("value", ["3", True, 1.0, 2**63, None])
def test_integer_slot_is_strict(value):
    with pytest.raises(ValueError):
        implement(Session({"value": value}), context("integer"), mode="targeted", reserve=1024)


def test_integer_slot_never_calls_calculator():
    s = Session({"value": 37})
    packet, report = implement(s, context("integer"), mode="targeted", reserve=1024)
    assert packet["edits"][0]["after"] == "VALUE = 37"
    assert report["slot"]["kind"] == "integer"
    assert list(s.calls[0]["json_schema"]["properties"]) == ["value"]
    with pytest.raises(ValueError, match="slot"):
        implement(Session(), context(), mode="structured", reserve=1024)


@pytest.mark.parametrize("text", ["VALUE = 1\nVALUE = 2", "VALUE = get()", "VALUE = 3.5",
                                  "OTHER = 99", '"""\nVALUE = 1\n"""', "if True:\n    VALUE = 1"])
def test_assignment_requires_a_unique_module_integer_literal(text):
    with pytest.raises(ValueError):
        context(text=text)


def test_code_slot_preserves_indent_and_excludes_model_selected_paths():
    ctx = context("lines", "def f(x):\r\n    return 0\r\n")
    s = Session({"replacement": "v = x + 1\nreturn v"})
    packet, route = implement(s, ctx, mode="targeted", reserve=1024)
    assert packet["edits"] == [{"path": "config.py", "before": "    return 0",
                                "after": "    v = x + 1\n    return v"}]
    assert [c["phase"] for c in route["calls"]] == ["implementation"]
    for bad in [{"replacement": "return x", "path": "unapproved"}, {"replacement": "return x }"}]:
        with pytest.raises(ValueError):
            implement(Session(bad), ctx, mode="targeted", reserve=1024)


@pytest.mark.skipif(not shutil.which("git"), reason="Requires Git")
def test_slots_require_approved_pinned_core(tmp_path):
    git, t = demo(tmp_path / "repo")
    entries = {p: (m, oid) for p, m, oid in git.entries(t.revision)}
    for path, start in [("verify.py", 1), ("counter.py", 3)]:
        task = LocalTask.model_validate({**t.model_dump(), "slot": {
            "kind": "lines", "path": path, "start": start, "end": start}})
        with pytest.raises(ValueError):
            _task_context(git, task, entries)


@pytest.mark.parametrize("text", ["a\nsame\nsame\n", "a\r\nb\n", "a\n  \n"])
def test_invalid_source_ranges_are_rejected_before_generation(text):
    with pytest.raises(ValueError):
        context("lines", text)


def test_slot_binds_to_the_whole_admitted_file():
    spec = LinesSlot(kind="lines", path="policy.py", start=1, end=1)
    with pytest.raises(ValueError):
        resolve_slot(spec, [Source("policy.py:1-3", "line one\n")])
    with pytest.raises(ValueError):
        implement(Session(), TaskContext("edit", [], [], []), mode="targeted", reserve=1024)


@pytest.mark.skipif(os.name != "nt" or not shutil.which("git"), reason="Requires Windows and Git")
def test_crlf_calculation_uses_result_in_git_and_has_to_pass_checks(tmp_path):
    git, task = demo(tmp_path / "repo")
    (git.repo / "counter.py").write_bytes(b"# Start\r\nVALUE = -1  # keep\r\n# End")
    (git.repo / "verify.py").write_bytes(b"from counter import VALUE\nassert VALUE == 290\n")
    git.run("add", "--", "counter.py", "verify.py")
    git.run("commit", "--quiet", "-m", "Pin integer slot")
    task.revision = git.run("rev-parse", "HEAD").decode().strip()
    task.contract.objective = "For 139 units, set VALUE to 29 for every complete group of 13."
    task.contract.success_predicates[0].description = "Correct total"
    task.slot = IntegerSlot(kind="calculate", path="counter.py", name="VALUE")
    expressions = iter(["139", "(139//13)*29"])

    @contextmanager
    def factory(attempt, deadline):
        yield Session({"expression": next(expressions)})

    result = run_task(git, task, tmp_path / "out", mode="auto", session_factory=factory)
    assert [a["evaluation"]["disposition"] for a in result["attempts"]] == ["REJECTED", "ACCEPTED"]
    assert git.run("show", result["candidate_commit"] + ":counter.py") == b"# Start\r\nVALUE = 290  # keep\r\n# End"


@pytest.mark.skipif(os.name != "nt" or not shutil.which("git"), reason="Requires Windows and Git")
def test_targeted_repair_keeps_pinned_source_and_scope(tmp_path):
    git, t = demo(tmp_path / "repo")
    t.slot = LinesSlot(kind="lines", path="counter.py", start=2, end=2)
    edits = iter(['return "bad"', 'return "1 item" if count == 1 else f"{count} items"'])

    @contextmanager
    def factory(attempt, deadline):
        yield Session({"replacement": next(edits)})

    result = run_task(git, t, tmp_path / "run", mode="auto", session_factory=factory)
    assert [a["evaluation"]["disposition"] for a in result["attempts"]] == ["REJECTED", "ACCEPTED"]
    assert all(a["route"]["mode"] == "targeted" for a in result["attempts"])
