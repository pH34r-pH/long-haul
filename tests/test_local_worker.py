"""Worker choices are planning inputs, never extra edit authority."""

from types import SimpleNamespace

import pytest

from long_haul.work.local_context import TaskContext, implement
from long_haul.work.local_design import Design
from long_haul.work.local_retrieval import Source
from long_haul.work.local_slots import LinesSlot, resolve_slot
from long_haul.work.local_worker import WorkerProfile, adapt


def profile(**overrides):
    return WorkerProfile.model_validate({
        "artifact_key": "artifact-v2:" + "b" * 64,
        "build_id": "deadbeef", "profile_id": "single-cuda",
        "evidence": "study/1", "planned": 24, "body": 2, "function": 7,
        "stage_below_percent": 50, **overrides,
    })


def design():
    step = {"state": "n", "steps": ["Read n.", "Return n."], "invariant": "exact"}
    return {"mode": "focused", "tasks": {"a": step, "b": dict(step, output="body")}}


def test_choose_only_measured_and_preserve_overrides():
    d = Design.model_validate(adapt(design(), profile()))
    assert d.tasks["a"].output == "function"
    assert d.tasks["b"].output == "body"
    assert d.worker.staged
    assert Design.model_validate_json(d.model_dump_json()) == d
    assert profile(function=None, body=13).output == "body"
    assert profile(function=2).output == "body"
    assert not profile(function=12).staged
    assert not profile(stage_below_percent=0).staged
    assert "worker" not in Design.model_validate(design()).model_dump()


def test_reject_invalid_counts_missing_and_mismatched_evidence():
    for kwargs in ({"body": 25}, {"planned": 0}, {"body": -1}, {"function": True}):
        with pytest.raises(ValueError):
            profile(**kwargs)
    with pytest.raises(ValueError):
        adapt(dict(design(), mode="plan-first"), profile())
    with pytest.raises(ValueError):
        adapt(adapt(design(), profile()), profile())
    worker = profile()
    binding = SimpleNamespace(artifact_key=worker.artifact_key, profile_id=worker.profile_id,
                              runtime=SimpleNamespace(build_id=worker.build_id))
    worker.verify(binding)
    for field in ("artifact_key", "profile_id", "build_id"):
        with pytest.raises(ValueError, match="worker"):
            worker.model_copy(update={field: "other"}).verify(binding)


def test_stages_share_budget_and_have_no_edit_authority():
    class Model:
        def prepare(self, messages):
            return messages[-1]["content"], 80

        def complete(self, prompt, count, **options):
            if "fragment" in options["json_schema"]["required"]:
                assert "Read n" in prompt
                assert options["max_output"] <= 50
                return '{"fragment":"return None"}', {"generated_tokens": 13}
            assert "return None" in prompt and "Return n" in prompt
            assert options["max_output"] == 87
            return '{"replacement":"return n"}', {"generated_tokens": 12}

    core = [Source("x.py", "def f(n):\n    pass\n")]
    slot = resolve_slot(LinesSlot(kind="lines", path="x.py", start=2, end=2), core)
    ctx = TaskContext("Implement f", core, [], [], slot=slot,
                      stages=("Read n.", "Return n."))
    answer, route = implement(Model(), ctx, mode="targeted", reserve=100, max_tokens=100)
    assert answer["edits"][0]["after"] == "    return n"
    assert route["fragments"] == ["return None"]
    assert [c["phase"] for c in route["calls"]] == ["fragment", "implementation"]



def test_profile_changes_drafts_without_changing_checks():
    import os
    from pathlib import Path

    from long_haul.work.local_handoff import digest, load_record
    from long_haul.work.local_project import Project, compile_project

    if not (kit := os.getenv("SPECIFIED_DEVELOPMENT_KIT")):
        pytest.skip("trusted kit required")
    root = Path(__file__).parent / "fixtures"
    raw = load_record(root / "project-admission.json")
    raw["clarifications"] = load_record(root / "project-clarifications.json")
    raw["design"] = load_record(root / "project-design.json")

    def compile_now(data):
        return compile_project(root / "project", Project.model_validate(data), Path(kit))

    _, original, _, trace = compile_now(raw)
    before = digest(raw)
    raw["design"] = adapt(raw["design"], profile())
    assert before != digest(raw)
    _, adapted, _, current = compile_now(raw)
    assert current == trace
    for key, task in adapted.items():
        assert task._function_signatures and task._worker == profile()
        assert 2 <= len(task._stages) <= 3
        assert task._scripts == original[key]._scripts
        assert task.contract.success_predicates == original[key].contract.success_predicates
        assert task.slot == original[key].slot


@pytest.mark.parametrize("reply", ['{"fragment":""}', '{"fragment":"x","edit":"y"}', '[]'])
def test_invalid_fragment_never_reaches_final_edit(reply):
    from long_haul.work.local_context import _draft_steps

    with pytest.raises(ValueError, match="fragment"):
        _draft_steps(("one", "two"), "", lambda *a, **kw: reply, 200, {})
