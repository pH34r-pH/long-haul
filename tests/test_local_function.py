"""A model can return an entire definition. The host still owns the header."""

import os
from pathlib import Path

import pytest

from long_haul.work.local_context import TaskContext, implement
from long_haul.work.local_function import body_only
from long_haul.work.local_handoff import load_record
from long_haul.work.local_project import Project, compile_project
from long_haul.work.local_retrieval import Source
from long_haul.work.local_slots import LinesSlot, resolve_slot

ROOT = Path(__file__).parent / "fixtures"
KIT = os.getenv("SPECIFIED_DEVELOPMENT_KIT")


@pytest.mark.parametrize(
    "bad",
    [
        "def other(x): return x",
        "def f(x=1): return x",
        "def f(y): return y",
        "def f(x: str) -> int: return x",
        "def f(x): return 2\nprint(3)",
        "def f(x): pass\ndef g(): pass",
        "@call\ndef f(x): return x",
        "return x",
        "def f(x):\n    return '''start\nend'''",
    ],
)
def test_fail_closed(bad):
    with pytest.raises(ValueError):
        body_only(bad, "f(x)", "f(x: int) -> int")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_only_body_written(newline):
    import json

    class Worker:
        def prepare(self, messages):
            assert "complete function" in messages[-1]["content"]
            return messages, 5

        def complete(self, *args, **kwargs):
            assert kwargs["json_schema"]["required"] == ["function"]
            return json.dumps(
                {"function": "def f(x: int) -> int:\n    return x + 1"}
            ), {"generated_tokens": 32}

    core = [Source("x.py", newline.join(["def f(x):", "    pass", "other = 42", ""]))]
    slot = resolve_slot(LinesSlot(kind="lines", path="x.py", start=2, end=2), core)
    ctx = TaskContext(
        "Implement f.",
        core,
        [],
        [],
        slot=slot,
        function_signatures=("f(x)", "f(x: int) -> int"),
    )
    proposal, route = implement(
        Worker(), ctx, mode="targeted", reserve=100, max_tokens=70
    )
    assert route["answer"] == {"replacement": "return x + 1"}
    assert proposal["edits"][0]["before"] == "    pass"
    assert proposal["edits"][0]["after"] == "    return x + 1"


@pytest.mark.skipif(not KIT, reason="trusted kit required")
def test_opt_in_preserves_legacy_admission():
    data = load_record(ROOT / "project-admission.json")
    data["clarifications"] = load_record(ROOT / "project-clarifications.json")
    data["design"] = load_record(ROOT / "project-design.json")
    assert Project.model_validate(data).model_dump()["design"] == data["design"]
    data["design"]["tasks"]["capture/T001"]["output"] = "function"
    binding = Project.model_validate(data)
    _, queue, _, _ = compile_project(ROOT / "project", binding, Path(KIT))
    assert queue["capture/T001"]._function_signatures[0] == "normalize(title)"
    assert "only the body" not in queue["capture/T001"].contract.objective
    assert queue["capture/T002"]._function_signatures is None


def test_partial_body_is_ineligible(tmp_path):
    from types import SimpleNamespace

    from long_haul.work.local_design import _use_function

    (tmp_path / "a.py").write_text("def f(x):\n    y = x + 1\n    return y\n")
    task = SimpleNamespace(slot=LinesSlot(kind="lines", path="a.py", start=3, end=3))
    with pytest.raises(ValueError, match="complete function body"):
        _use_function(tmp_path, task, "f(x: int) -> int")


@pytest.mark.parametrize("indent", ["    ", "\t"])
def test_multiline_docstring_survives_slot_materialization(indent):
    import ast

    source = 'def f(n):\n    """Cost in \u20ac.\n    \n    Keep this whitespace.\n    """\n    return n'
    core = [Source("x.py", "def f(n):\r\n" + indent + "pass\r\n")]
    slot = resolve_slot(LinesSlot(kind="lines", path="x.py", start=2, end=2), core)
    body = body_only(source, "f(n)", "f(n: int) -> int", indent=indent)
    edit = slot.materialize(body)["edits"][0]
    restored = "def f(n):\n" + edit["after"]
    assert ast.dump(ast.parse(restored)) == ast.dump(ast.parse(source))


@pytest.mark.parametrize(
    "answer,expected",
    [
        ("return x + 1", "return x + 1"),
        ("def f(x):\r\n    return x + 1", "return x + 1"),
        ("def f(x: int) -> int: return x + 1", "return x + 1"),
        (
            "def inc(y): return y+1\nreturn inc(x)",
            "def inc(y): return y+1\nreturn inc(x)",
        ),
        ("def f(y): return y", None),
        ("def other(x): return x", None),
        ("def f(x): return x\nextra = 42", None),
        ("@decorator\ndef f(x): return x", None),
    ],
)
def test_optional_wrapper_at_body_boundary(answer, expected):
    import json

    class Worker:
        def prepare(self, messages):
            return messages, 5

        def complete(self, *args, **kwargs):
            assert kwargs["json_schema"]["required"] == ["replacement"]
            return json.dumps({"replacement": answer}), {"generated_tokens": 30}

    core = [Source("x.py", "def f(x):\r\n    pass\r\nother = 42\r\n")]
    slot = resolve_slot(LinesSlot(kind="lines", path="x.py", start=2, end=2), core)
    ctx = TaskContext(
        "Implement f.",
        core,
        [],
        [],
        slot=slot,
        optional_signatures=("f(x)", "f(x: int) -> int"),
    )

    def run():
        return implement(Worker(), ctx, mode="targeted", reserve=100, max_tokens=70)

    if expected is None:
        with pytest.raises(ValueError):
            run()
        return
    proposal, route = run()
    assert route["answer"] == {"replacement": expected}
    assert route.get("function") == (answer if answer != expected else None)
    assert proposal["edits"][0]["after"] == "    " + expected.replace("\n", "\n    ")


@pytest.mark.skipif(not KIT, reason="trusted kit required")
def test_body_or_function_is_an_explicit_design_choice():
    data = load_record(ROOT / "project-admission.json")
    data["clarifications"] = load_record(ROOT / "project-clarifications.json")
    data["design"] = load_record(ROOT / "project-design.json")
    data["design"]["tasks"]["capture/T001"]["output"] = "body-or-function"
    binding = Project.model_validate(data)
    assert binding.model_dump()["design"] == data["design"]
    _, queue, _, _ = compile_project(ROOT / "project", binding, Path(KIT))
    assert queue["capture/T001"]._optional_signatures[0] == "normalize(title)"
    assert queue["capture/T001"]._function_signatures is None
    assert queue["capture/T002"]._optional_signatures is None
