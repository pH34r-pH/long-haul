"""Controller computations, request-scoped grammar and independent edit validation."""
import json

import pytest

from long_haul.work.local_context import Source, TaskContext, implement
from long_haul.work.local_tools import calculate


@pytest.mark.parametrize("formula, expected", [
    ("(23 // 4) * 12", 60), ("23 % 4", 3), ("4 - 23", -19),
    ("min(23, max(12, 4) + 4)", 16), ("-23 // 4", -6),
])
def test_calculator_exact_integer_semantics(formula, expected):
    assert calculate(formula, "23 items in packs of 4 costing 12") == expected


@pytest.mark.parametrize("formula", [
    "999", "2", "True", "0x17", "4/4", "23**4", "1 << 4", "4//0", "23%0", "min(1)",
    "4.0", "4 # ignored", "min.__class__", "abs(-4)", "__import__('os')", "1+" * 90 + "1",
    "23*" * 15 + "23", "23+(",
])
def test_calculator_rejects_unsupported_or_ungrounded_input(formula):
    with pytest.raises(ValueError):
        calculate(formula, "23 items, size 4, price 12. v2")


class Session:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def prepare(self, messages):
        return json.dumps(messages), 100

    def complete(self, prompt, count, **options):
        self.calls.append((prompt, options))
        return json.dumps(next(self.replies)), {"generated_tokens": 20}


TASK = TaskContext("Set total for 23 crates", [Source("a", "old")],
                   [Source("rules.md", "12 per complete group of 4 crates")], ["Calculate total"])
EDIT = {"edits": [{"path": "a", "before": "old", "after": "60"}]}


def test_compute_shares_budget_and_includes_verified_value():
    session = Session([{"expression": "(23//4)*12"}, EDIT])
    result, route = implement(session, TASK, mode="compute", reserve=1024, max_tokens=384)
    assert result == EDIT
    assert [opts["max_output"] for _, opts in session.calls] == [96, 364]
    assert [list(opts["json_schema"]["properties"]) for _, opts in session.calls] == [["expression"], ["edits"]]
    assert "60" in session.calls[1][0]
    assert route["calculation"]["result"] == 60
    assert [c["phase"] for c in route["calls"]] == ["calculate", "implementation"]


def test_compute_skip_and_structured_reasoning_are_separate():
    session = Session([{"expression": ""}, EDIT])
    _, route = implement(session, TASK, mode="compute", reserve=1024)
    assert route["calculation"] == {"status": "skipped"}
    session = Session(["The total is 60", EDIT])
    implement(session, TASK, mode="structured", reserve=1024)
    assert "json_schema" not in session.calls[0][1]
    assert "json_schema" in session.calls[1][1]


@pytest.mark.parametrize("reply", [{"edits": []}, {"edits": [dict(EDIT["edits"][0], extra=1)]},
                                   {"edits": [{"path": "a", "after": "text"}]}])
def test_schema_is_rechecked_even_if_server_ignores_it(reply):
    with pytest.raises(ValueError):
        implement(Session(["ok", reply]), TASK, mode="structured", reserve=1024)


def test_exact_existing_target_is_constrained_at_decode_and_after():
    task = TaskContext(TASK.specification, TASK.core, TASK.evidence, [], ("allowed.py",))
    session = Session([EDIT])
    with pytest.raises(ValueError, match="target schema"):
        implement(session, task, mode="structured", reserve=1024)
    schema = session.calls[0][1]["json_schema"]["properties"]["edits"]["items"]
    assert schema["properties"]["path"]["enum"] == ["allowed.py"]
    assert schema["properties"]["before"] == {"type": "string"}
    assert schema["additionalProperties"] is False


def test_core_only_compute_and_strict_envelope():
    ctx = TaskContext("4 plus 12", TASK.core, [], [])
    worker = Session([{"expression": "4+12"}, EDIT])
    _, route = implement(worker, ctx, mode="compute", reserve=1024, max_tokens=48)
    assert worker.calls[0][1]["max_output"] == 24
    assert route["reads"] == [] and route["calculation"]["result"] == 16
    # A computed value is evidence. It cannot certify the editor's different answer.
    assert "edits" not in route
    with pytest.raises(ValueError):
        implement(Session([{"expression": "4+12", "result": 9}]), ctx, mode="compute", reserve=1024)


def test_compute_cannot_use_numbers_from_unselected_lines():
    ctx = TaskContext("Find FEE", TASK.core, [Source("table", "FEE 23\n" + "other\n" * 10 + "secret 999")], [])
    worker = Session([{"expression": "999+23"}])
    with pytest.raises(ValueError, match="operand"):
        implement(worker, ctx, mode="compute", reserve=1024)
    assert len(worker.calls) == 1 and "999" not in worker.calls[0][0]
