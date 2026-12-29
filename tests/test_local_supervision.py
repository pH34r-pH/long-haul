"""Automatic review stays inside the project handoff and cannot approve work."""

import argparse
import json
import os
from types import SimpleNamespace

import pytest

from long_haul import local_cli, local_job
from long_haul.local_presets import launch
from long_haul.work.local_supervision import guidance, packet, supervise


def parse(*extra, action="plan"):
    parser = argparse.ArgumentParser()
    local_cli.add_commands(parser.add_subparsers(required=True))
    return parser.parse_args(
        [
            "local",
            action,
            "--model",
            "file",
            "--llama-server",
            "server",
            "--repo",
            "src",
            "--kit",
            "kit",
            "--admission",
            "base",
            *extra,
        ]
    )


def test_experimental_default_and_forwarding(tmp_path):
    args = parse("--auto-reviews", "2", "--review-policy", "neutral", action="submit")
    assert launch(args)[0] == "single-cuda" and args.worker == "ministral"
    args.admission = tmp_path / "base"
    args.admission.write_text("{}")
    parts = local_job._arguments(args, tmp_path)
    assert parts[parts.index("--auto-reviews") + 1] == "2"
    assert parts[parts.index("--review-policy") + 1] == "neutral"
    assert parts[parts.index("--worker") + 1] == "ministral"
    assert parse("--worker").worker == "ministral"
    assert launch(parse())[0] == "resident-mtp2"
    with pytest.raises(SystemExit):
        parse("--auto-reviews", "4")
    for flags in [("--profile", "cpu"), ("--worker", "kolibri")]:
        with pytest.raises(ValueError):
            launch(parse("--auto-reviews", "1", *flags))


def inputs(key="f"):
    return {
        "helpers": ["ordered(xs: list[str]) -> list[str]"],
        "examples": [],
        "cases": [key + "/C1"],
    }


def failure():
    task = {
        "contract": {
            "contract_id": "f/T001",
            "context": "Example ([],) => 'none'\nAvailable interface: ordered(xs: list[str]) -> list[str]",
            "objective": "Select an item",
        }
    }
    attempt = {
        "commit": "abc",
        "route": {"function": "def pick(xs):\n    return None"},
        "evidence": [
            {
                "predicate_id": "f/C1",
                "state": "FAIL",
                "detail": "PRIVATE",
                "artifact_fingerprint": "git:abc",
            }
        ],
    }
    return task, {"disposition": "REJECTED", "attempts": [attempt]}


def test_projection_and_refusal():
    task, result = failure()
    data = packet(task, result, "f/T001", inputs())
    assert data["uncalled"] == ["ordered"] and "PRIVATE" not in json.dumps(data)
    result["attempts"][0]["route"]["function"] = "def pick(xs): return ordered(xs)[0]"
    assert not packet(task, result, "f/T001", inputs())["uncalled"]
    for field, value in [
        ("state", "UNKNOWN"),
        ("artifact_fingerprint", "git:wrong"),
        ("predicate_id", "@project/test"),
    ]:
        task, result = failure()
        result["attempts"][0]["evidence"][0][field] = value
        assert packet(task, result, "f/T001", inputs()) is None


def test_guidance_reuses_an_element_and_distinguishes_string_sentinels():
    task, result = failure()
    task["contract"]["context"] = (
        "Select the largest record by score.\n"
        "Available interface: ranked(xs: list[int]) -> list[tuple[int, int]]\n"
        "CASE-001: ([],) => None"
    )
    data = packet(task, result, "f/T001", inputs())
    data["helpers"] = ["ranked(xs: list[int]) -> list[tuple[int, int]]"]
    note = SimpleNamespace(signature="pick(xs: list[int]) -> tuple[int, int] | None")
    plan = SimpleNamespace(steps=["Select by score."], invariant="Keep first tie.")
    text = guidance(data, note, plan)
    assert (
        "ranked(xs: list[int])" in text
        and "one element" in text
        and "Keep first tie" in text
    )
    note.signature = "render(xs: list[int]) -> str"
    data["public_contract"] = (
        "CASE-001: ([],) => 'missing'\nCASE-002: ([1, 2],) => 'x,y=3'"
    )
    data["examples"] = [{"expected": "'missing'"}, {"expected": "'x,y=3'"}]
    data["uncalled"] = []
    text = guidance(data, note, plan)
    assert "'missing'" in text and "'x,y=3'" in text and "string" in text


def test_order_finding_requires_sort_and_order_contract():
    task, result = failure()
    data = packet(task, result, "f/T001", inputs())
    note = SimpleNamespace(signature="keep(xs: list[int]) -> list[int]")
    plan = SimpleNamespace(steps=["Filter."], invariant="Preserve input order.")
    data.update(
        public_contract="Preserve input order.",
        uncalled=[],
        rejected_function="def keep(xs): return sorted(xs)",
    )
    assert "sort" in guidance(data, note, plan)
    data["public_contract"] = "Ascending values."
    assert guidance(data, note, plan) is None


def test_unprepared_projects_cannot_use_reviewer(tmp_path):
    with pytest.raises(ValueError, match="focused"):
        supervise(
            None, SimpleNamespace(design=None), tmp_path, limit=1, session_factory=None
        )


@pytest.mark.parametrize(
    "limit,keys,rounds,policy",
    [
        (1, ["a", "b"], 1, "guided"),
        (3, ["a", "a"], 1, "guided"),
        (2, ["a", "b", None], 2, "guided"),
        (3, ["a", "a", "a"], 2, "guided-then-neutral"),
        (2, ["a", "a", None], 2, "neutral-then-guided"),
        (3, ["a", "a"], 1, "neutral"),
        (3, ["gated", "gated"], 1, "guided-then-neutral"),
    ],
)
def test_guidance_only_continuation_bounds_and_receipts(
    tmp_path, monkeypatch, limit, keys, rounds, policy
):

    from long_haul.work import local_supervision as review

    def binding_note():
        return SimpleNamespace(signature="pick(xs: list[str]) -> str")

    project = SimpleNamespace(
        design=SimpleNamespace(
            mode="focused",
            worker=object(),
            task_checks=keys[0] == "gated",
            tasks={
                k + "/T001": SimpleNamespace(
                    steps=["Use ordered."], invariant="Take the first."
                )
                for k in keys
                if k
            },
        ),
        clarifications={k + "/T001": binding_note() for k in keys if k},
    )
    run = tmp_path / "run"
    run.mkdir()
    seen = []

    def plan(
        git, binding, folder, *, resume, reply, session_factory, record_review_inputs
    ):
        n = len(seen)
        assert folder == run / f"round-{n}" and binding is project
        if n:
            assert resume == seen[-1]
            assert reply.request_id == str(n - 1) * 64 and reply.answer is None
            style = policy.split("-then-")[keys[:n].count(keys[n - 1]) - 1]
            assert ("ordered" in reply.guidance) == (style == "guided")
        key = keys[n]
        seen.append(folder)
        if key:
            tag = key + "/T001"
            task, result = failure()
            task["contract"]["contract_id"] = tag
            result["attempts"][0]["evidence"][0]["predicate_id"] = key + "/C1"
            local_job._publish(folder / "review-inputs.json", {tag: inputs(key)})
            (folder / tag).mkdir(parents=True)
            local_job._publish(folder / tag / "task.json", task)
            local_job._publish(folder / tag / "result.json", result)
            request = {
                "task": tag,
                "reason": "checks_failed",
                "candidate": "abc",
                "failed_cases": [key + "/C1"],
                "request_id": str(n) * 64,
            }
            summary = {
                "disposition": "REJECTED",
                "escalation": request,
                "pending": [tag],
            }
        else:
            summary = {"disposition": "ACCEPTED", "gaps": [], "pending": []}
        local_job._publish(folder / "plan-result.json", summary)
        return summary

    monkeypatch.setattr(review, "run_plan", plan)
    result = supervise(None, project, run, limit=limit, policy=policy, session_factory=None)
    assert len(seen) == rounds + 1
    assert result["review_round"] == rounds
    assert "PRIVATE" not in (seen[0] / "review.json").read_text()
    _check_wait_receipt(tmp_path, seen, result)


def _check_wait_receipt(tmp_path, seen, result):
    from long_haul.work.local_handoff import digest

    local_job._publish(tmp_path / "job.json", {"job_id": "j"})
    code = int(result["disposition"] != "ACCEPTED")
    local_job._publish(
        tmp_path / "finished.json",
        {"job_id": "j", "exit_code": code, "result_sha256": digest(result)},
    )
    rc, receipt = local_job.wait(tmp_path, None)
    assert rc == code and receipt["run"] == str(seen[-1])
    local_job._publish(seen[-1] / "plan-result.json", {})
    with pytest.raises(ValueError, match="changed"):
        local_job.wait(tmp_path, None)


def test_infrastructure_failure_never_invokes_reviewer(tmp_path, monkeypatch):
    from long_haul.work import local_supervision as review

    binding = SimpleNamespace(design=SimpleNamespace(mode="focused", worker=object()))
    stop = {
        "disposition": "INCOMPLETE",
        "error": "server unavailable",
        "escalation": {"reason": "execution_error", "task": "a/T001"},
    }
    monkeypatch.setattr(review, "run_plan", lambda *a, **k: stop)
    result = supervise(
        None, binding, tmp_path, limit=3, session_factory=lambda *a: pytest.fail()
    )
    assert result == dict(stop, review_round=0)
    assert not (tmp_path / "round-0/review-error.json").exists()


def test_supervised_progress_tracks_current_round(tmp_path):
    current = tmp_path / "run/round-1"
    current.mkdir(parents=True)
    local_job._publish(
        current / "plan-result.json",
        {
            "kind": "local-project-v1",
            "features": ["a", "b"],
            "completed": ["a/T001"],
            "pending": ["b/T001"],
        },
    )
    result = local_job._running(tmp_path, {"job_id": "j", "auto_reviews": 2})
    assert result["progress"]["completed_tasks"] == 1 and result["review_round"] == 1


@pytest.mark.parametrize("reason", ["malformed_retry", "execution_error"])
def test_only_verified_malformed_retries_can_reuse_prior_rejection(tmp_path, reason):
    from long_haul.work.local_supervision import _review

    key = "f/T001"
    summary = {
        "error": "expected a single Python function",
        "escalation": {
            "task": key,
            "request_id": "f" * 64,
            "candidate": "abc",
            "failed_cases": ["f/C1"],
            "reason": reason,
        },
    }
    task, result = failure()
    (tmp_path / key).mkdir(parents=True)
    local_job._publish(tmp_path / key / "task.json", task)
    local_job._publish(tmp_path / key / "result.json", result)
    local_job._publish(tmp_path / "review-inputs.json", {key: inputs()})
    binding = SimpleNamespace(
        clarifications={key: SimpleNamespace(signature="pick(xs: list[str]) -> str")},
        design=SimpleNamespace(
            tasks={
                key: SimpleNamespace(
                    steps=["Use ordered."], invariant="Take the first."
                )
            }
        ),
    )
    reply = _review(tmp_path, summary, binding)
    assert bool(reply) == (reason == "malformed_retry")
    if reply:
        local_job._publish(tmp_path / "review-inputs.json", {key: {**inputs(), "helpers": []}})
        binding.design.tasks[key].steps = ["Read values."]
        binding.design.tasks[key].invariant = "Keep values."
        binding.clarifications[key].signature = "pick(xs: list[str]) -> int"
        assert _review(tmp_path, summary, binding, ("guided", "neutral")).guidance.startswith("Retry")
        assert json.loads((tmp_path / "review.json").read_text())["style"] == "neutral"
    summary["escalation"]["candidate"] = "another"
    assert _review(tmp_path, summary, binding) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows AppContainer")
def test_malformed_second_response_preserves_checked_rejection(tmp_path):
    from contextlib import nullcontext

    from long_haul.work.local_executor import demo, run_task
    from long_haul.work.local_slots import LinesSlot

    git, task = demo(tmp_path / "repo")
    task.slot = LinesSlot(kind="lines", path="counter.py", start=2, end=2)
    signature = "counter_label(count: int) -> str"
    task._function_signatures = (signature, signature)

    class Worker:
        replies = iter([f"def {signature}: return 'wrong'", "import math"])

        def prepare(self, messages):
            return "prompt", 200

        def complete(self, *args, **kwargs):
            return json.dumps({"function": next(self.replies)}), {
                "generated_tokens": 15
            }

    worker = Worker()
    result = run_task(
        git,
        task,
        tmp_path / "run",
        mode="targeted",
        session_factory=lambda *a: nullcontext(worker),
        review_malformed=True,
    )
    assert (
        result["stop_reason"] == "malformed_retry"
        and result["disposition"] == "REJECTED"
    )
    assert len(result["attempts"]) == 1
    assert result["candidate_commit"] == result["attempts"][0]["commit"]
    assert result["attempts"][0]["evidence"][0]["state"] == "FAIL"


def test_explicit_operation_guidance_preserves_order_and_approved_helpers():
    from long_haul.work.local_design import Algorithm

    task, result = failure()
    available = inputs()
    available["helpers"].append("optional(xs: list[str]) -> str")
    available["required"] = ["ordered"]
    data = packet(task, result, "f/T001", available)
    plan = Algorithm.model_validate(
        {
            "state": "Rows",
            "steps": ["Keep matching rows."],
            "invariant": "Keep ties.",
            "operation": {
                "kind": "filter",
                "order": "input",
                "requires": ["g/T001"],
                "boundaries": [{"case": "C1", "given": "[2,1,2]", "expected": "[2,2]"}],
            },
        }
    )
    note = SimpleNamespace(signature="pick(xs: list[int]) -> list[int]")
    reply = guidance(data, note, plan)
    assert "Preserve input order" in reply
    assert "existing ordered" in reply and "optional" not in reply
    assert "[2,1,2] => [2,2]" in reply
    assert "PRIVATE" not in reply and len(reply) <= 1024
