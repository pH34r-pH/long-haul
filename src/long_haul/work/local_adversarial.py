"""Private, owner-supplied examples. Never put these programs in the task queue."""

from __future__ import annotations

import tempfile
from pathlib import Path

from .local_design import _function, _literal, public_check
from .local_handoff import digest, load_record


def _input(text):
    args = _literal(text)
    return repr(args if type(args) is tuple else (args,))


def compile_checks(project, queue, *, early=False):
    suite = project.design.task_checks if early else project.design.adversarial
    if suite.keys() != queue.keys() or sum(map(len, suite.values())) > 16384:
        raise ValueError("adversarial checks must cover every task within 16384 examples")
    scripts = {}
    for key, task in queue.items():
        examples = suite[key]
        public = task._review_inputs
        if any(task.contract.mission_id + "/" + e.case not in public["cases"] for e in examples):
            raise ValueError("adversarial case is not owned by its producer")
        used = {_input(e["given"]) for e in public["examples"]}
        used.update(_input(e.given) for e in project.design.checkpoints.get(key, ()))
        if early:
            used.update(_input(e.given) for e in project.design.adversarial[key])
        for example in examples:
            value = _input(example.given)
            if value in used:
                raise ValueError("adversarial inputs overlap public examples, checkpoints or one another")
            used.add(value)
        scripts[key] = public_check(
            *_function(project, key), examples, project.clarifications[key].signature,
            independent=True,
        )
    return scripts


def evaluate(git, revision, scripts):
    from .windows_local_check import python_check

    results = {}
    with tempfile.TemporaryDirectory(prefix="long-haul-final-") as directory:
        arena = Path(directory)
        candidate = arena / "candidate"
        candidate.mkdir()
        git.materialize(revision, candidate)
        runner = arena / "check.py"
        for key, code in scripts.items():
            runner.write_text(code, encoding="utf8")
            result = python_check(arena, candidate, str(runner), [], timeout=120)
            state = "UNKNOWN"
            if result.status == "completed":
                if result.returncode != 0:
                    state = "FAIL"
                elif result.stdout.splitlines()[-1:] == [b"checks completed"]:
                    state = "PASS"
            results[key] = state
    return results


def receipt(out, project, summary):
    suite = project.design.adversarial
    expected = {
        "revision": summary["candidate_commit"],
        "admission": summary["admission"],
        "results": dict.fromkeys(project.slots, "PASS"),
    }
    if load_record(out / "adversarial.json") != expected:
        raise ValueError("missing or inconsistent adversarial evidence")
    return {
        **(_task_receipt(out, project, summary) if project.design.task_checks else {}),
        "adversarial_sha256": digest(expected),
        "adversarial_examples": sum(map(len, suite.values())),
    }

def check_task(git, dest, key, program, admission, revision):
    """Check one producer before its answer can enter the resumable prefix."""
    from .local_executor import _json

    try:
        state = evaluate(git, revision, {key: program}).get(key)
    except (OSError, RuntimeError, ValueError):
        state = "UNKNOWN"
    if state not in ("PASS", "FAIL"):
        state = "UNKNOWN"
    _json(dest / "task-check.json", {
        "revision": revision, "admission": admission, "task": key, "state": state,
    })
    if state == "PASS":
        return None
    return {
        "disposition": "REJECTED" if state == "FAIL" else "INCOMPLETE",
        "stop_reason": "task_review",
        "candidate_commit": revision,
        "attempts": [{"evidence": [{"predicate_id": "@task/" + key, "state": state}]}],
    }


def _task_receipt(out, project, summary):
    records = []
    base = project.revision
    for key in summary["completed"]:
        dest = out / key
        result = load_record(dest / "result.json")
        record = load_record(dest / "task-check.json")
        if result["base_commit"] != base or result["disposition"] != "ACCEPTED":
            raise ValueError("inconsistent task evidence chain")
        base = result["candidate_commit"]
        if record != {"revision": base, "admission": summary["admission"], "task": key, "state": "PASS"}:
            raise ValueError("inconsistent task evidence")
        records.append(record)
    if base != summary["candidate_commit"]:
        raise ValueError("task evidence does not reach final revision")
    return {
        "task_checks_sha256": digest(records),
        "task_examples": sum(map(len, project.design.task_checks.values())),
    }
