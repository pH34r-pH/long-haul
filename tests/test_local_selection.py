"""Compare independently generated and repaired drafts without using private verdicts."""

import json
import os
from pathlib import Path
from types import SimpleNamespace as Record

import pytest

from long_haul.work import local_executor as ex
from long_haul.work import local_specified as sd
from long_haul.work.local_context import TaskContext, _budgeted_completion
from long_haul.work.local_design import Algorithm
from long_haul.work.local_handoff import load_record
from long_haul.work.local_project import Project, compile_project

ROOT = Path(__file__).parent / "fixtures"


def test_serial_design_identity_unchanged():
    raw = load_record(ROOT / "project-design.json")["tasks"]["capture/T001"]
    assert Algorithm.model_validate(raw).model_dump(mode="json") == raw


@pytest.mark.skipif(not os.getenv("SPECIFIED_DEVELOPMENT_KIT"), reason="trusted kit")
def test_distinguishing_examples_are_public_and_scoped():
    raw = load_record(ROOT / "project-admission.json")
    raw["clarifications"] = load_record(ROOT / "project-clarifications.json")
    raw["design"] = load_record(ROOT / "project-design.json")
    key = "capture/T001"
    plan = raw["design"]["tasks"][key]
    sample = {"case": "CASE-001", "given": "' extra    input '", "expected": "'extra input'"}
    plan.update(candidates="compare", selection_examples=[sample])
    for member in raw["features"]:
        member["budget"]["max_attempts"] = 3

    def compile_now():
        return compile_project(
            ROOT / "project",
            Project.model_validate(raw),
            Path(os.environ["SPECIFIED_DEVELOPMENT_KIT"]),
        )[1][key]

    plan["candidates"] = "adaptive"
    task = compile_now()
    assert task._adaptive and not task._trace_repair
    plan["trace_repair"] = True
    assert compile_now()._trace_repair
    assert task._compare and sample in task._review_inputs["examples"]
    assert "extra input" in task._scripts["@public/" + key]
    assert "extra input" not in task.contract.context
    sample["case"] = "CASE-999"
    with pytest.raises(ValueError, match="not owned"):
        compile_now()
    sample.update(case="CASE-001", given="None")
    with pytest.raises(ValueError, match="conflicting expected"):
        compile_now()


def test_fresh_seed_is_scoped_to_request():
    calls = []
    session = Record(
        prepare=lambda msg: (msg, 5),
        complete=lambda *a, **kw: (calls.append(kw) or "ok", {"generated_tokens": 2}),
    )
    _budgeted_completion(session, 64, [], seed=84)("implementation", [], 128)
    _budgeted_completion(session, 64, [])("implementation", [], 128)
    assert calls == [{"max_output": 64, "seed": 84}, {"max_output": 64}]


@pytest.mark.parametrize(
    "answers,winner",
    [
        (["pass"], 1),
        (["fail", "pass", "fail"], 2),
        (["fail", "pass", "pass"], 2),
        (["fail", "fail", "pass"], 3),
        (["fail", "duplicate", "pass"], 3),
        (["fail", "malformed", "pass"], 3),
        (["fail", "pass", "malformed"], 2),
        (["fail", "pass", "abstain"], 2),
        (["fail", "pass", "timeout"], 2),
        (["fail", "abstain", "pass"], 3),
        (["fail", "fail", "fail"], None),
        (["fail", "fail", "unknown"], None),
    ],
)
@pytest.mark.parametrize("adaptive", [False, True])
def test_compare_candidates(tmp_path, monkeypatch, answers, winner, adaptive):
    task = Record(
        _compare=True,
        _adaptive=adaptive,
        _functions=[("x.py", "f")],
        _scripts={},
        model_dump=lambda **kw: {},
    )
    contract = Record(contract_id="t", budget=Record(max_attempts=3, wall_seconds=40))
    initial = TaskContext("spec", [], [], [])
    monkeypatch.setattr(ex, "_admit_task", lambda *a: ("base", contract, {}))
    monkeypatch.setattr(ex, "_task_context", lambda *a: initial)
    monkeypatch.setattr(ex, "resolve_mode", lambda *a: "targeted")
    seen = []

    def request(context, *a):
        seen.append(context)
        i = len(seen)
        if answers[i - 1] == "abstain":
            raise ex.ClarificationRequired("missing rule")
        if answers[i - 1] == "timeout":
            raise RuntimeError("timeout")
        if answers[i - 1] == "malformed":
            raise ex.FunctionShapeError("invalid function")
        return {"id": 1 if answers[i - 1] == "duplicate" else i}, {"answer": i}

    monkeypatch.setattr(ex, "_request", request)
    monkeypatch.setattr(
        ex,
        "_replacements",
        lambda *a: {"x.py": ("100644", f"x={a[-1]['id']}".encode())},
    )

    def check(*a):
        i = len(seen)
        state = answers[i - 1].upper()
        verdict = {"PASS": "ACCEPTED", "FAIL": "REJECTED", "UNKNOWN": "INCOMPLETE"}[
            state
        ]
        ev = Record(
            predicate_id="public", state=ex.EvidenceState(state), detail="not sent"
        )
        record = {
            "predicate_id": "public",
            "state": state,
            "artifact_fingerprint": f"git:c{i}",
        }
        return (
            f"c{i}",
            [ev],
            Record(disposition=ex.WorkDisposition(verdict)),
            {"commit": f"c{i}", "evidence": [record]},
        )

    monkeypatch.setattr(ex, "_check_edit", check)
    trees = []
    git = Record(review_worktree=lambda c, p: trees.append(c))
    result = ex.run_task(
        git,
        task,
        tmp_path,
        mode="targeted",
        session_factory=None,
        stop_on_repeat=True,
        include_check_details=False,
    )
    if adaptive and winner == 2:
        assert len(seen) == 2 and not (tmp_path / "attempt-3").exists()
        assert result["selection"]["independent_skipped"] == "repair_passed"
    else:
        assert len(seen) == len(answers)
    assert trees == ([f"c{winner}"] if winner else [])
    assert result["selection"]["winner"] == winner
    assert json.loads((tmp_path / "result.json").read_text()) == result
    if len(seen) == 3:
        assert "Failed case public" in seen[1].specification
        assert (
            seen[2].specification == "spec" and not seen[2].core and seen[2].seed == 84
        )
    if winner:
        assert result["candidate_commit"] == f"c{winner}"
        assert ex.selected_attempt(result)["route"]["answer"] == winner
        assert sd._observations({}, {}, result)["results"]["revision"] == f"c{winner}"
    else:
        assert result["disposition"] != "ACCEPTED"
