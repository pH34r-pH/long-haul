"""An inference method can propose an answer, never approve an edit."""

import hashlib

import pytest

from long_haul.work.local_function import FunctionAnswer, normalize_import
from long_haul.work.local_handoff import Example
from long_haul.work.local_reasoner import Abstain, Read, Request, decide
from long_haul.work.local_retrieval import Source
from long_haul.work.local_scaffold import Grouped
from long_haul.work.local_scaffold_review import solve


def test_public_decisions():
    def row(args, value):
        return Example(case="CASE-001", given=repr(args), expected=repr(value))

    op = Grouped.bind(
        "f(x: int) -> list[int]", "g(x: int) -> list[list[int]]", "x.py", "x.py"
    )
    source = [row(1, [[1, 2], [3]])]
    assert solve(op, source, [row(1, [1, 3, 2])]).answer == {"traversal": "by_depth"}
    assert solve(op, source, [row(1, [9])]).state == "inconsistent"
    assert solve(op, source, [row(2, [])]).state == "incomplete"
    assert solve(op, [row(1, [])], [row(1, [])]).state == "ambiguous"


def test_only_exact_duplicate_import():
    fn = "def f(x): return json.dumps(x)"
    module = "import json\ndef f(x): pass\n"
    assert normalize_import("import json\n\n" + fn, module) == fn
    for prefix in [
        "import os",
        "import json as j",
        "import json; print(1)",
        "import json\nimport os",
    ]:
        raw = prefix + "\n" + fn
        assert normalize_import(raw, module) == raw
    raw = "import json\n" + fn
    assert normalize_import(raw, module + "json = None\n") == raw


def test_reasoner_can_read_only_pinned_public_references():
    class Fake:
        def propose(self, request):
            assert "secret" not in request.prompt
            if "useful" not in request.prompt:
                return Read(read="1")
            return FunctionAnswer(function="def f(x): return x")

    reads = []
    answer = decide(
        Fake(),
        Request("task", {}, True),
        [Source("notes", "useful"), Source("other", "secret")],
        reads,
    )
    assert answer.function.endswith("return x")
    assert reads[0]["sha256"] == hashlib.sha256(b"useful").hexdigest()


@pytest.mark.parametrize(
    "reply", [Read(read="1"), Read(read="../x"), Abstain(abstain="unclear")]
)
def test_refuse_repeated_or_unlisted_reads_and_abstention(reply):
    class Fake:
        def propose(self, request):
            return reply

    with pytest.raises(ValueError):
        decide(Fake(), Request("task", {}, True), [Source("notes", "data")], [])


def test_solver_bypasses_session_and_conflicts_stop():
    from long_haul.work.local_context import TaskContext
    from long_haul.work.local_executor import _AttemptPolicy, _request
    from long_haul.work.local_slots import LinesSlot, resolve_slot

    core = [Source("a.py", "def f(x):\n    pass\n")]
    slot = resolve_slot(LinesSlot(kind="lines", path="a.py", start=2, end=2), core)
    op = Grouped.bind(
        "f(x: int) -> list[int]", "g(x: int) -> list[list[int]]", "a.py", "a.py"
    )
    source = [Example(case="CASE-001", given="1", expected="[[1, 2], [3]]")]
    for expected in ("[1, 2, 3]", "[7]"):
        public = [Example(case="CASE-001", given="1", expected=expected)]
        ctx = TaskContext(
            "f",
            core,
            [],
            [],
            slot=slot,
            scaffold=op,
            solution=solve(op, source, public),
        )
        args = (ctx, "targeted", None, None, None, None, _AttemptPolicy())
        if expected == "[7]":
            with pytest.raises(ValueError, match="no scaffold choices"):
                _request(*args)
        else:
            _, route = _request(*args)
            assert route["origin"] == "public_solver" and not route["calls"]


def test_count_contract_covers_private_inputs_without_disclosing_them():
    from types import SimpleNamespace

    from long_haul.work.local_design import OutputRules
    from long_haul.work.local_project import _check_counts

    rules = OutputRules(
        cardinality="one per item",
        one_per="first_input",
        order="stable",
        stopping="end",
        invalid="reject",
    )
    good = {"k": [Example(case="CASE-001", given="[1]", expected="[2]")]}
    bad = {"k": [Example(case="CASE-001", given="[4444]", expected="[]")]}
    design = SimpleNamespace(
        tasks={"k": SimpleNamespace(rules=rules)}, task_checks=good, adversarial=bad
    )
    with pytest.raises(ValueError, match="declared output count") as exc:
        _check_counts(SimpleNamespace(design=design), good)
    assert "4444" not in str(exc.value)


def test_reference_selection_is_bound_to_the_current_digest():
    from types import SimpleNamespace

    from long_haul.work.local_design import Reference
    from long_haul.work.local_executor import _task_context

    with pytest.raises(ValueError, match="40 lines"):
        Reference(path="doc", start=2, end=42, sha256="0" * 64)
    ref = Reference(
        path="doc", start=2, end=2, sha256=hashlib.sha256(b"input").hexdigest()
    )
    git = SimpleNamespace(source_text=lambda entry: entry)
    task = SimpleNamespace(
        core=[],
        evidence=[],
        research=[],
        superseded_evidence=[],
        slot=None,
        _references=(ref,),
        _functions=[],
        output_reserve=256,
        _plan_first=False,
        _function_signatures=None,
        _optional_signatures=None,
        _stages=(),
        _worker=None,
        _solution=None,
        _scaffold=None,
        _clarify=False,
        contract=SimpleNamespace(
            objective="", context="", allowed_paths=[], success_predicates=[]
        ),
    )
    ctx = _task_context(git, task, {"doc": "hidden\ninput"})
    assert ctx.references == [Source("doc:2-2", "input")]
    with pytest.raises(ValueError, match="stale"):
        _task_context(git, task, {"doc": "hidden\nstale"})


def test_malformed_response_preserves_usage_without_raw_answer(tmp_path):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from long_haul.work.local_context import TaskContext
    from long_haul.work.local_executor import _AttemptPolicy, _request
    from long_haul.work.local_slots import LinesSlot, resolve_slot

    core = [Source("a.py", "def f(x):\n    pass\n")]
    slot = resolve_slot(LinesSlot(kind="lines", path="a.py", start=2, end=2), core)
    ctx = TaskContext(
        "f", core, [], [], slot=slot, function_signatures=("f(x)", "f(x: int) -> int")
    )
    raw = '{"function": "secret"}'
    session = SimpleNamespace(
        prepare=lambda msgs: (msgs, 4),
        complete=lambda *a, **kw: (raw, {"generated_tokens": 3}),
    )
    budget = SimpleNamespace(max_tokens_per_attempt=30)
    task = SimpleNamespace(
        _worker=None, output_reserve=256, contract=SimpleNamespace(budget=budget)
    )
    with pytest.raises(ValueError):
        _request(
            ctx,
            "targeted",
            task,
            lambda *a: nullcontext(session),
            tmp_path,
            0,
            _AttemptPolicy(),
        )
    audit = (tmp_path / "generation-error.json").read_text()
    assert "secret" not in audit and hashlib.sha256(raw.encode()).hexdigest() in audit
    assert '"generated_tokens": 3' in audit


def test_counterexample_clarification_avoids_placeholder_without_changing_first_drafts():
    from long_haul.work.local_reasoner import SessionReasoner

    def ask(phase, messages, budget, schema):
        system = messages[0]["content"]
        assert '"abstain":"question"' not in system
        assert "specific question" in system
        assert schema["oneOf"][-1] == Abstain.model_json_schema()
        return '{"abstain":"Should blank fields be kept?"}'

    result = SessionReasoner(ask, "Implement the function.", 256, repairing=True).propose(
        Request("split fields", FunctionAnswer.model_json_schema(), True, clarify=True)
    )
    assert result == Abstain(abstain="Should blank fields be kept?")

    def initial(phase, messages, budget, schema):
        assert messages[0]["content"] == (
            'Implement the function. If blocked, ask for clarification with {"abstain":"question"}.'
        )
        return '{"function":"def f(x): return x"}'

    first = SessionReasoner(initial, "Implement the function.", 256).propose(
        Request("identity", FunctionAnswer.model_json_schema(), True, clarify=True)
    )
    assert first.function == "def f(x): return x"
