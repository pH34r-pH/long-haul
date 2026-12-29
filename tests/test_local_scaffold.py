"""Bounded template choices still pass through normal slot and replay checks."""

import ast
import json
import os
import runpy
import tempfile
from pathlib import Path

import pytest

from long_haul.work.local_context import TaskContext, implement, supplied_edit
from long_haul.work.local_design import Algorithm
from long_haul.work.local_retrieval import Source
from long_haul.work.local_scaffold import Grouped
from long_haul.work.local_slots import LinesSlot, resolve_slot


def grouped(result="list[int]", path="task.py", name="groups", args="items"):
    return Grouped.bind(
        f"collect({args}: list[int]) -> {result}",
        f"{name}({args}: list[int]) -> list[list[int]]",
        path,
        "task.py",
    )


def render(scaffold, answer, rows):
    calls = []

    def groups(items):
        calls.append(items)
        return items

    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp, "candidate.py")
        script.write_text(scaffold.function(answer), encoding="utf8")
        env = runpy.run_path(str(script), init_globals={"groups": groups})
    output = env["collect"](rows)
    assert len(calls) == 1 and calls[0] is rows
    return output


@pytest.mark.parametrize(
    "traversal,expected",
    [
        ("by_group", [7, 4, 7, 2, 3]),
        ("by_depth", [7, 2, 3, 4, 7]),
    ],
)
def test_ragged_rows(traversal, expected):
    selection = {"traversal": traversal}
    rows = [[], [7, 4, 7], [2], [3]]
    assert render(grouped(), selection, rows) == expected
    assert render(grouped(), selection, []) == []
    assert rows == [[], [7, 4, 7], [2], [3]]


def test_numbered_blocks():
    scaffold = grouped("list[tuple[int, int, int, int, int]]")
    answer = {
        "layout": "outside_in",
        "label": "one_based",
        "field_1": "right_1",
        "field_2": "left_1",
        "field_3": "left_2",
        "field_4": "right_2",
    }
    rows = [list(range(12)), [], [0, 0, 0, 0]]
    assert render(scaffold, answer, rows) == [
        (1, 11, 0, 1, 10),
        (1, 9, 2, 3, 8),
        (1, 7, 4, 5, 6),
        (3, 0, 0, 0, 0),
    ]
    assert rows[0] == list(range(12))
    assert render(
        scaffold, dict(answer, layout="consecutive", label="zero_based"), rows
    )[1] == (0, 7, 4, 5, 6)
    with pytest.raises(ValueError, match="incomplete"):
        render(scaffold, answer, [[1, 2, 3]])


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"traversal": ["by_group"]},
        {"replacement": "pass"},
        {"traversal": "by_depth", "extra": 1},
        {"traversal": "by_depth\npass"},
    ],
)
def test_closed_choices(answer):
    with pytest.raises(ValueError):
        grouped().function(answer)


@pytest.mark.parametrize(
    "result",
    ["list[str]", "int", "list[tuple[int, int]]", "list[tuple[int, int, str]]"],
)
def test_incompatible_types(result):
    with pytest.raises(ValueError):
        grouped(result)


def test_untrusted_names():
    for path in ("../bad.py", "not python.py", "class.py"):
        with pytest.raises(ValueError):
            grouped(path=path)
    for name in ("items", "collect", "_lh_output"):
        with pytest.raises(ValueError):
            grouped(name=name)


def test_no_fallback_to_code_or_extra_calls():
    source = Source("task.py", "def collect(items):\r\n    pass\r\n")
    slot = resolve_slot(
        LinesSlot(kind="lines", path="task.py", start=2, end=2), [source]
    )
    sc = grouped(path="lib/helpers.py")
    context = TaskContext("Collect.", [source], [], [], slot=slot, scaffold=sc)
    choice = {"traversal": "by_depth"}

    class Worker:
        def prepare(self, messages):
            assert "by_depth" in messages[-1]["content"]
            return messages, 10

        def complete(self, *args, **kwargs):
            assert kwargs["json_schema"] == sc.schema()
            assert kwargs["max_output"] == 100
            return json.dumps(choice), {"generated_tokens": 9}

    edit, route = implement(
        Worker(), context, mode="targeted", reserve=600, max_tokens=100
    )
    assert len(route["calls"]) == 1 and route["answer"] == choice
    assert "from lib.helpers import groups" in route["function"]
    ast.parse(route["function"])
    for origin in ["reviewer", "revalidated"]:
        assert supplied_edit(context, choice, origin)[0] == edit
        with pytest.raises(ValueError):
            supplied_edit(context, {"replacement": "pass"}, origin)


def test_no_implicit_scaffold():
    raw = {"state": "items", "steps": ["collect"], "invariant": "fixed"}
    assert Algorithm(**raw).model_dump() == raw
    with pytest.raises(ValueError):
        Algorithm(**raw, scaffold="grouped")


def test_public_review_requires_one_answer_and_complete_source_coverage():
    from long_haul.work.local_handoff import Example
    from long_haul.work.local_scaffold_review import suggest

    def row(value, given="([], 1)"):
        return Example(case="CASE-001", given=given, expected=repr(value))

    source = [row([[1, 2], [], [1]])]
    target = [row([1, 1, 2], "[],1")]
    assert suggest(grouped(), source, target) == {"traversal": "by_depth"}
    assert suggest(grouped(), source, [row([1, 2, 1])]) == {"traversal": "by_group"}
    assert suggest(grouped(), source, [row([1, 2, True])]) is None
    assert suggest(grouped(), source, target + [row([], "([], 2)")]) is None
    assert suggest(grouped(), [row([[1, 2]])], [row([1, 2])]) is None
    assert suggest(grouped(), [row([])], [row([])]) is None


def test_block_review_never_breaks_ties_or_ignores_conflicts():
    from long_haul.work.local_handoff import Example
    from long_haul.work.local_scaffold_review import suggest

    def row(inputs, expected):
        return Example(case="CASE-001", given=repr(inputs), expected=repr(expected))

    scaffold = grouped("list[tuple[int, int, int]]")
    source = [row(1, [[3, 4]])]
    result = [row(1, [(0, 4, 3)])]
    assert suggest(scaffold, source, result) is None
    source.append(row(2, [[1, 2, 3, 4], [5, 6]]))
    result.append(row(2, [(0, 4, 1), (0, 3, 2), (1, 6, 5)]))
    assert suggest(scaffold, source, result) == {
        "layout": "outside_in",
        "label": "zero_based",
        "field_1": "right_1",
        "field_2": "left_1",
    }
    assert suggest(scaffold, source, [row(1, [(0, 3, 4)]), result[1]]) is None
    assert suggest(scaffold, [row(1, [[3]]), source[1]], result) is None


@pytest.mark.skipif(
    not os.getenv("SPECIFIED_DEVELOPMENT_KIT"), reason="trusted kit needed"
)
def test_admission_binds_scaffold_to_direct_source():
    from long_haul.work.local_handoff import _brief, load_record
    from long_haul.work.local_project import Project, compile_project

    fixtures = Path(__file__).parent / "fixtures"
    data = load_record(fixtures / "project-admission.json")
    notes = data["clarifications"] = load_record(
        fixtures / "project-clarifications.json"
    )
    design = data["design"] = load_record(fixtures / "project-design.json")
    source, target = "agenda/T001", "agenda/T002"
    for key, output in [(source, "list[list[str]]"), (target, "list[str]")]:
        notes[key]["signature"] = (
            notes[key]["signature"].split(" ->")[0] + " -> " + output
        )
    task = design["tasks"][target]
    task["scaffold"] = "grouped"
    task["operation"] = {
        "kind": "map",
        "order": "specified",
        "source": source,
        "requires": [source],
        "boundaries": [
            {"case": "CASE-002", "given": "[], {}, set(), 2", "expected": "[]"}
        ],
    }
    kit = Path(os.environ["SPECIFIED_DEVELOPMENT_KIT"])
    binding = Project.model_validate(data)
    report = {}
    _, queue, _, _ = compile_project(fixtures / "project", binding, kit, report=report)
    assert "suggested_answer" not in report["scaffolds"][target]
    assert queue[target]._scaffold.helper == "select_today"
    assert _brief(binding, target).scaffold_choices == queue[target]._scaffold.choices()
    assert queue[source]._scaffold is None
    assert binding.model_dump()["design"]["tasks"][target]["scaffold"] == "grouped"
    task["operation"].update(source="unknown", requires=["unknown"])
    with pytest.raises(ValueError, match="direct prerequisite"):
        compile_project(fixtures / "project", Project.model_validate(data), kit)
