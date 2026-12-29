"""Data flow, public state matrices and separation of owner-only probes."""

import ast
from types import SimpleNamespace

import pytest

from long_haul.work import local_adversarial as gate
from long_haul.work.local_design import Design, Operation, _definition
from long_haul.work.local_handoff import Example, load_record

SIGNATURE = "update(events: list[tuple[str, str]], end: int) -> list[tuple[str, str]]"
HELPERS = {"log/T001": SimpleNamespace(signature=SIGNATURE.replace("update", "valid"))}


def operation(**flow):
    return Operation.model_validate(
        {
            "kind": "group",
            "order": "input",
            "requires": ["log/T001"],
            "source": "log/T001",
            "source_fields": ["id", "status"],
            "fields": {"events": ["id", "status"]},
            "boundaries": [{"case": "C", "given": "([], 0)", "expected": "[]"}],
            "flow": {"consume": "all", "key": ["id"], **flow},
        }
    )


def matrix(given="([('x', 'ok'), ('y', 'ok')], 2)"):
    return {
        "case": "C",
        "argument": "events",
        "field": "status",
        "given": given,
        "states": ["ok", "fail", "skip"],
    }


def test_every_transition_including_intervening_key():
    op = operation(last_write=matrix())
    lines = " ".join(op.describe(SIGNATURE, HELPERS))
    assert "valid" in lines and "always replace" in lines
    probes = list(op.flow.last_write.examples(op, _definition(SIGNATURE)))
    assert len({p.given for p in probes}) == 18
    transitions = set()
    for probe in probes:
        rows, end = ast.literal_eval(probe.given)
        assert end == 2
        expected = ast.literal_eval(probe.expected)
        assert expected == [rows[-1], *rows[1:-1]]
        transitions.add((rows[0][1], rows[-1][1], len(rows)))
    assert ("fail", "ok", 2) in transitions and ("skip", "fail", 3) in transitions


def test_validate_flow_against_source():
    op = operation(exclusive_stop="id")
    assert "id - 1" in " ".join(op.describe(SIGNATURE, HELPERS))
    with pytest.raises(ValueError, match="stop"):
        operation(exclusive_stop="bad").describe(SIGNATURE, HELPERS)
    with pytest.raises(ValueError, match="distinct"):
        operation(key=["id", "id"]).describe(SIGNATURE, HELPERS)
    with pytest.raises(ValueError, match="shadows"):
        op.describe(
            SIGNATURE,
            {"log/T001": SimpleNamespace(signature=SIGNATURE.replace("update", "id"))},
        )
    with pytest.raises(ValueError, match="consume"):
        operation(last_write=matrix(), consume="filtered").describe(SIGNATURE, HELPERS)
    with pytest.raises(ValueError, match="differ"):
        op = operation(last_write=matrix("([('x', 'ok'), ('x', 'fail')], 1)"))
        list(op.flow.last_write.examples(op, _definition(SIGNATURE)))


@pytest.mark.parametrize("state", ["FAIL", "UNKNOWN", "bad", None])
def test_private_check_fails_closed(monkeypatch, tmp_path, state):
    def probe(*args):
        if state is None:
            raise RuntimeError("PRIVATE")
        return {"key": state}

    monkeypatch.setattr(gate, "evaluate", probe)
    failure = gate.check_task(None, tmp_path, "key", "PRIVATE", "hash", "revision")
    assert failure["disposition"] == ("REJECTED" if state == "FAIL" else "INCOMPLETE")
    record = load_record(tmp_path / "task-check.json")
    assert record["state"] in ("FAIL", "UNKNOWN")
    assert "PRIVATE" not in str(record) + str(failure)


def test_no_overlap_or_partial_private_suite():
    example = Example(case="C", given="1", expected="1")
    suite = {"a": [example]}
    with pytest.raises(ValueError, match="separate final"):
        Design(
            mode="focused",
            tasks={"a": {"state": "x", "steps": ["s"], "invariant": "i"}},
            task_checks=suite,
        )
    project = SimpleNamespace(
        design=SimpleNamespace(
            task_checks=suite,
            adversarial={"a": [Example(case="C", given="(1,)", expected="1")]},
            checkpoints={},
        )
    )
    task = SimpleNamespace(
        contract=SimpleNamespace(mission_id="m"),
        _review_inputs={"cases": ["m/C"], "examples": []},
    )
    with pytest.raises(ValueError, match="overlap"):
        gate.compile_checks(project, {"a": task}, early=True)
    with pytest.raises(ValueError, match="cover every"):
        gate.compile_checks(project, {"a": task, "b": task}, early=True)
