"""Opt-in batch bridge for independent reviewed Python project members."""

from __future__ import annotations

import tempfile
from pathlib import Path

from .local_adversarial import evaluate
from .local_batch import Brief, Screening, Verdict, implement_batch
from .local_executor import selected_attempt
from .local_handoff import digest, load_record
from .local_project import compile_project, project_receipt
from .local_specified import _bound_task, _run_current, _validate, run_plan


def _independent(project):
    design = project.design
    if (
        not design
        or not design.task_checks
        or not design.adversarial
        or design.checkpoints
    ):
        raise ValueError("batching requires independent early and final checks")
    if any(m.depends_on or len(m.slots) != 1 for m in project.features):
        raise ValueError("batching requires independent single-task members")
    if len({slot.path.casefold() for slot in project.slots.values()}) != len(
        project.slots
    ):
        raise ValueError("batching requires separate files")
    if any(t.operation or t.scaffold or t.references for t in design.tasks.values()):
        raise ValueError(
            "use ordinary supervision for tasks needing tools, references or scaffolds"
        )


def _screen(git, task, slot, program, out, factory, examples):
    bound = _bound_task(git, task.model_copy(deep=True), task.revision, slot)
    key = task.contract.contract_id
    owner = task.contract.mission_id + "/"
    # A standalone probe cannot satisfy cumulative acceptance.
    bound.contract.success_predicates = [
        p
        for p in bound.contract.success_predicates
        if p.predicate_id.startswith(owner) or p.predicate_id == "@public/" + key
    ]
    if not any(
        p.predicate_id == "@public/" + key for p in bound.contract.success_predicates
    ):
        raise ValueError("missing public predicate")
    try:
        result = _run_current(git, bound, out, factory, True, None, False)
    except (ValueError, RuntimeError):
        if not (out / "usage.json").is_file():
            raise
        return Screening("generation")
    if result["disposition"] == "ACCEPTED":
        if evaluate(git, result["candidate_commit"], {key: program})[key] != "PASS":
            return Screening("private")
        return Screening(
            "verified", selected_attempt(result)["route"]["answer"]["replacement"]
        )
    hint = out / "attempt-1" / "repair.json"
    if hint.is_file():
        case = load_record(hint).get("example")
        if case:
            pair = (case["input"], case["expected"])
            if pair in examples:
                return Screening("public", public_case=examples.index(pair))
    return Screening("public")


def run_project_batch(
    git, project, out, *, kit, session, session_factory=None, retries=1
):
    """No local factory selects the direct control. Only a full plan receipt counts."""
    _independent(project)
    out.mkdir(parents=True, exist_ok=False)
    early = {}
    with tempfile.TemporaryDirectory(prefix="long-haul-batch-") as tmp:
        git.materialize(project.revision, Path(tmp))
        _, queue, _, _ = compile_project(
            Path(tmp), project, kit, task_checks=early, final_checks={}
        )
    slots = _validate(git, project, queue)
    briefs = {}
    for key, task in queue.items():
        plan = project.design.tasks[key]
        if task.slot.kind != "lines" or len(task._functions) != 1:
            raise ValueError("expected one focused Python function")
        examples = tuple(
            (e["given"], e["expected"]) for e in task._review_inputs["examples"]
        )
        briefs[key] = Brief(
            project.clarifications[key].signature,
            " ".join(
                [*plan.steps, plan.invariant, project.clarifications[key].boundary]
            ),
            examples,
        )

    def screen(key):
        return _screen(
            git,
            queue[key],
            slots[key],
            early[key],
            out / "screen" / key,
            session_factory,
            briefs[key].examples,
        )

    rounds = []

    def verify(bodies):
        folder = out / str(len(rounds))
        folder.mkdir()
        summary = run_plan(
            git,
            project,
            folder,
            kit=kit,
            session_factory=None,
            audience="agent",
            batch_answers={k: {"replacement": body} for k, body in bodies.items()},
        )
        rounds.append(summary)
        if summary["disposition"] == "ACCEPTED":
            if project_receipt(folder, summary) != summary["verification"]:
                raise ValueError("invalid batch receipt")
            return Verdict(frozenset(), summary["candidate_commit"])
        return Verdict(frozenset([summary["last_task"]]), digest(summary))

    implement_batch(
        session,
        briefs,
        verify,
        screen=screen if session_factory else None,
        retries=retries,
    )
    return rounds[-1]
