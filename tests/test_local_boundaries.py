"""Boundary suggestions are review material only."""

import ast
import sys

import pytest

from long_haul.work.local_handoff import Example


def example(value):
    return Example(case="C1", given=value, expected="None")


def test_missing_extra_is_actionable(monkeypatch):
    from long_haul.work.local_boundaries import suggest

    monkeypatch.setitem(sys.modules, "hypothesis", None)
    with pytest.raises(ValueError, match="long-haul"):
        suggest({"task": [example("1")]}, 3)


def test_nested_identifiers_and_ties_are_reviewed_without_an_oracle():
    pytest.importorskip("hypothesis")
    from long_haul.work.local_boundaries import suggest

    seeds = {"a/T1": [example("([('a', 1), ('z', 1)], 0)"), example("([],0)")]}
    data = suggest(seeds, 6)
    assert data == suggest(seeds, 6)
    cases = data["tasks"]["a/T1"]
    inputs = [ast.literal_eval(c["given"]) for c in cases]
    assert 0 < len(set(map(repr, inputs))) == len(inputs) <= 6
    assert any(any(k == "" for k, _ in rows) for rows, _ in inputs)
    assert all(len(args) == 2 and args != ([], 0) for args in inputs)
    assert all(c["expected"] is None and c["case"] == "C1" for c in cases)


def test_no_code_execution_or_literal_coercion(tmp_path):
    pytest.importorskip("hypothesis")
    from long_haul.work.local_boundaries import suggest

    target = tmp_path / "flag"
    seeds = {
        "bad": [example(f"open({str(target)!r},'w')")],
        "empty": [],
        "valid": [example("1"), example("(0,)")],
    }
    data = suggest(seeds, 4)
    assert data["tasks"]["bad"] == data["tasks"]["empty"] == []
    assert not target.exists()
    cases = data["tasks"]["valid"]
    assert cases and all(
        ast.literal_eval(c["given"]) not in [(0,), (1,)] for c in cases
    )
    for invalid in (True, -1, 0, 9):
        with pytest.raises(ValueError):
            suggest(seeds, invalid)


def test_blank_field_can_come_first_in_a_tie():
    pytest.importorskip("hypothesis")
    from long_haul.work.local_boundaries import suggest

    seeds = {"rows": [example("([('b', 9), ('a', 6), ('b', 11)], 5)")]}
    cases = suggest(seeds, 3)["tasks"]["rows"]
    assert any(
        len(rows) == 2
        and rows[0][0] == ""
        and rows[1][0]
        and rows[0][1] == rows[1][1] > now
        for rows, now in (ast.literal_eval(c["given"]) for c in cases)
    )


def test_text_probes_preserve_prefix_and_distinguish_internal_positions():
    pytest.importorskip("hypothesis")
    from long_haul.work.local_boundaries import suggest

    cases = suggest(
        {
            "identifier": [example("'ab-7'")],
            "paragraph": [example(repr("one\n\ntwo"))],
            "path": [example("'src/lib/a.kt'")],
        },
        6,
    )["tasks"]
    inputs = {k: [ast.literal_eval(c["given"])[0] for c in v] for k, v in cases.items()}
    assert "aé-7" in inputs["identifier"]
    assert "ab-٢" in inputs["identifier"]
    assert "one\n \ntwo" in inputs["paragraph"]
    assert "src/lib\\a.kt" in inputs["path"]
    assert all(c["expected"] is None for values in cases.values() for c in values)


def test_approved_probe_without_an_operation_is_public():
    from pathlib import Path

    from long_haul.work.local_boundaries import approve
    from long_haul.work.local_handoff import digest, load_record
    from long_haul.work.local_project import Project

    root = Path(__file__).parent / "fixtures"
    data = load_record(root / "project-admission.json")
    data["clarifications"] = load_record(root / "project-clarifications.json")
    data["design"] = load_record(root / "project-design.json")
    key = "capture/T001"
    task = data["design"]["tasks"][key]
    task.pop("operation", None)
    task["rules"] = {
        "cardinality": "one",
        "order": "input",
        "stopping": "end",
        "invalid": "skip",
    }
    project = Project.model_validate(data)
    before = project.clarifications[key].examples
    sheet = {
        "admission_sha256": digest(project.model_dump(mode="json")),
        "revision": project.revision,
        "generator": "test",
        "limit": 1,
        "tasks": {
            key: [
                {
                    "case": before[0].case,
                    "given": "('aé',)",
                    "expected": "'aé'",
                    "reason": "non-ASCII letter after prefix",
                }
            ]
        },
    }
    changed = approve(project, sheet)
    assert changed.clarifications[key].examples[:-1] == before
    assert changed.clarifications[key].examples[-1].given == "('aé',)"
    with pytest.raises(ValueError, match="does not match"):
        approve(changed, sheet)
