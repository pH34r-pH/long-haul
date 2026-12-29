"""Execute a reviewed feature or project in the Specified Development local profile."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tempfile
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

if TYPE_CHECKING:
    from .local_project import Project

from pydantic import BaseModel, ConfigDict, Field

from .contracts import WorkBudget
from .local_context import proposal
from .local_executor import (
    LocalTask,
    _json,
    _task_context,
    _validate_checks,
    run_task,
    selected_attempt,
)
from .local_git import LocalGit, windows_path
from .local_handoff import Audience, Behavior, Reply, Review, continuation, digest
from .local_slots import Slot
from .local_usage import measure

TaskId = Annotated[str, Field(pattern=r"^T[0-9]{3}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Feature(_Strict):
    """Trusted caller input, separate from the repository and generated drafts."""

    feature: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    slots: dict[TaskId, Slot] = Field(min_length=1)
    checks: dict[str, str] = Field(min_length=1)
    budget: WorkBudget


class Admission(Feature):
    revision: str


class Leaf(_Strict):
    parents: list[TaskId]
    tests: list[str] = Field(min_length=1)
    paths: list[str] = Field(min_length=1, max_length=1)
    expected: str = Field(min_length=1)
    behavior: Behavior | None = None


class Graph(_Strict):
    schema_version: Literal[1]
    feature: str
    status: Literal["local-reviewed"]
    tasks: dict[TaskId, Leaf] = Field(min_length=1)


def _kit(path: Path):
    """Only the operator supplies the trusted validator installation."""
    path = path.resolve(strict=True)
    sys.path.insert(0, str(path))
    try:
        import tools

        if not tools.__file__ or Path(tools.__file__).resolve() != path / "tools" / "__init__.py":
            raise ValueError("conflicting Specified Development tools installation")
        from tools import gaps, layout, spec_validation
    except ImportError as exc:
        raise ValueError(f"install the Specified Development validator dependencies: {exc}") from exc
    finally:
        sys.path.pop(0)
    return gaps, layout, spec_validation


def _graph(root: Path, binding: Admission, cases: dict, *, project=False) -> Graph:
    folder = root / "build" / binding.feature if project else root / "build"
    raw = (folder / "execution-contract.yaml").read_text(encoding="utf8")
    graph = Graph.model_validate(proposal(raw, strict=True))
    if graph.feature != binding.feature or graph.tasks.keys() != binding.slots.keys():
        raise ValueError("execution graph and admitted task set disagree")
    seen = set()
    for key, leaf in graph.tasks.items():
        if set(leaf.parents) - graph.tasks.keys() or len(set(leaf.parents)) != len(leaf.parents):
            raise ValueError("missing or duplicate parent")
        if leaf.paths != [binding.slots[key].path]:
            raise ValueError("admitted output disagrees with execution graph")
        if len(set(leaf.tests)) != len(leaf.tests):
            raise ValueError("duplicate case in leaf")
        seen.update(leaf.tests)
    if seen != cases.keys() or seen != binding.checks.keys():
        raise ValueError("every case needs a task and an independent check")
    return graph


def _documents(root: Path, binding: Admission, kit: Path, *, reviewed=None):
    gaps, layout, spec = _kit(kit)
    feature = binding.feature
    index = reviewed if reviewed is not None else layout.check_layout(root)["features"]
    info = index.get(feature)
    if not info or info["untested"]:
        raise ValueError("feature is missing or has untested requirements")
    hashes = gaps.requirement_texts(root, [feature])
    path = root / "spec" / "features" / feature / "index.md"
    manifest = json.loads((root / "spec/manifest.json").read_bytes())
    doc = manifest["documents"][manifest["features"][feature]["root"]]
    if doc["path"] != f"features/{feature}/index.md" or doc["normative_dependencies"]:
        raise ValueError("local profile requires a self-contained feature root")
    requirements = {}
    for table in spec.tables(spec.frontmatter(path.read_text(encoding="utf8"))[1]):
        if table.heading in gaps.REQUIREMENT_TABLES:
            for row in table.rows:
                requirements[row[0]] = row[1]
    cases = layout._test_contract(root, feature, set(requirements))
    graph = _graph(root, binding, cases, project=reviewed is not None)
    folder = root / "build" / feature
    plan, tasks = [
        spec.sections(spec.frontmatter((folder / name).read_text(encoding="utf8"))[1])
        for name in ("plan.md", "tasks.md")
    ]
    for doc in (plan, tasks):
        if {k for k in doc if re.fullmatch(r"T[0-9]{3}", k)} != graph.tasks.keys():
            raise ValueError("plan or task headings differ from the execution graph")
    return gaps, graph, hashes, requirements, cases, plan, tasks


def _section(sections, key):
    if key not in sections or not (text := sections[key].partition("\n")[2].strip()):
        raise ValueError(f"missing or empty section {key}")
    return text


def _compile(binding, graph, requirements, cases, plan, tasks):
    order = TopologicalSorter({k: v.parents for k, v in graph.tasks.items()}).static_order()
    result = {}
    checks = {}
    for key in order:
        leaf = graph.tasks[key]
        slot = binding.slots[key]
        objective = _section(tasks, key)
        step = _section(plan, key)
        refs = sorted(set().union(*(cases[c] for c in leaf.tests)))
        if set(refs) != set(re.findall(r"\b(?:[A-Z]+-)?(?:FR|SC)-\d{3}\b", step)):
            raise ValueError(f"plan {key} must cite its requirements")
        scope = f"Output: {slot.path}\nCases: {', '.join(leaf.tests)}"
        if not objective.endswith("\n" + scope):
            raise ValueError(f"task {key} must end with its exact output and cases")
        for case in leaf.tests:
            checks[case] = {
                "predicate_id": case,
                "kind": "test",
                "description": f"Preserve {case}",
                "command": ["python", windows_path(binding.checks[case])],
            }
        context = "\n".join([*(f"{r} {requirements[r]}" for r in refs), step, leaf.expected])
        if leaf.behavior:
            context += "\n" + leaf.behavior.render(leaf.tests)
        core = list(dict.fromkeys([slot.path, *(binding.slots[p].path for p in leaf.parents)]))
        result[key] = LocalTask.model_validate(
            {
                "revision": binding.revision,
                "slot": slot,
                "core": core,
                "contract": {
                    "contract_id": key,
                    "mission_id": binding.feature,
                    "objective": objective,
                    "context": context,
                    "allowed_paths": [slot.path],
                    "success_predicates": list(checks.values()),
                    "budget": binding.budget,
                },
            }
        )
    return result


def _validate(git, binding, tasks):
    entries = {path: (mode, oid) for path, mode, oid in git.entries(binding.revision)}
    protected = {p.casefold() for p in binding.checks.values()}
    if len(protected) != len(binding.checks):
        raise ValueError("each case needs its own checker entry point")
    slots = {}
    for task in tasks.values():
        path = task.contract.allowed_paths[0].casefold()
        if path in protected or path.startswith(("build/", "spec/")):
            raise ValueError("outputs may not change checks or authority")
        _validate_checks(task.contract, entries, task._scripts)
        slots[task.contract.contract_id] = _task_context(git, task, entries).slot.receipt()
    return slots


def _bound_task(git, task, base, receipt):
    current = task.model_copy(update={"revision": base})
    if current.slot.kind == "lines":
        current.slot = current.slot.model_copy(update={k: receipt[k] for k in ("start", "end")})
    entries = {path: (mode, oid) for path, mode, oid in git.entries(base)}
    if _task_context(git, current, entries).slot.receipt() != receipt:
        raise ValueError("an earlier edit invalidated the admitted slot")
    return current


def _advance(git, binding, slots, key, before, after, pending):
    """Shift only later spans of the file just edited. Keep each original span hash."""
    if isinstance(binding, Admission):
        return
    edited = slots[key]
    path = edited["path"]
    later = [slots[k] for k in pending if slots[k]["path"] == path and slots[k]["start"] > edited["end"]]
    if later:
        delta = git.run("show", f"{after}:{path}").count(b"\n") - git.run("show", f"{before}:{path}").count(b"\n")
        for slot in later:
            slot["start"] += delta
            slot["end"] += delta


def _trace(binding, graph, cases):
    return {
        "features": [binding.feature],
        "cases": {k: {"requirements": sorted(f"{binding.feature}#{r}" for r in v)} for k, v in cases.items()},
        "tasks": {k: {"cases": v.tests} for k, v in graph.tasks.items()},
    }


def _prepare(root, binding, kit, final_checks, task_checks):
    if not isinstance(binding, Admission):
        from .local_project import compile_project

        return compile_project(root, binding, kit, final_checks=final_checks, task_checks=task_checks)
    gaps, graph, hashes, requirements, cases, plan, tasks = _documents(root, binding, kit)
    queue = _compile(binding, graph, requirements, cases, plan, tasks)
    return gaps, queue, hashes, _trace(binding, graph, cases)


def _evidence(binding, graph, hashes, cases, result):
    return _observations(_trace(binding, graph, cases), hashes, result)


def _observations(trace, hashes, result):
    latest = selected_attempt(result) if result["attempts"] else None
    revision = latest["commit"] if latest else result["base_commit"]
    results = None
    if latest:
        outcomes = {
            p["predicate_id"]: p["state"].lower()
            for p in latest["evidence"]
            if p["state"] in ("PASS", "FAIL") and p["artifact_fingerprint"] == f"git:{revision}"
        }
        results = {"revision": revision, "requirement_hashes": hashes, "cases": outcomes}
    return {
        "schema_version": 1,
        "kind": "requirement-evidence",
        "revision": revision,
        **trace,
        "results": results,
    }


def _escalate(out, summary, binding, validators, key, answers, result):
    request = Review.issue(binding, validators, key, summary, answers, result)
    _json(out / "accepted-answers.json", answers)
    _json(out / "escalation.json", request.model_dump())
    summary.update(last_task=key, escalation=request.model_dump())
    _json(out / "plan-result.json", summary)
    return summary


def _direct(current, reply, key, target, retained):
    if key != target:
        return current, retained.get(key)
    if reply.guidance:
        current = current.model_copy(deep=True)
        current.contract.context += "\nReviewer guidance: " + reply.guidance
    return current, reply.answer


def _resume(resume, reply, binding, validators, audience, queue):
    retained, request = continuation(resume, reply, binding, validators, audience, queue)
    target = request.task
    rewind = getattr(reply, "retry_from", None)
    if rewind is None and reply.guidance and getattr(binding, "design", None):
        # Routing is derived from the digest-bound request, never a mutable summary.
        rewind = next((k for k in retained if "@checkpoint/" + k in request.failed_cases), None)
    if rewind is None or rewind == target:
        return retained, target
    if isinstance(binding, Admission) or rewind not in retained:
        raise ValueError("retry_from must identify a completed project task or the current escalation")
    prefix = list(retained)[:list(retained).index(rewind)]
    return {key: retained[key] for key in prefix}, rewind


def _reject_final(out, summary, binding, validators, audience, answers, results):
    # Keep the rejected revision for inspection. Only replay the prefix before the first blocker.
    order = list(answers)
    blocked = [key for key in order if results[key] != "PASS"]
    start = order.index(blocked[0])
    observations = [
        {"predicate_id": "@adversarial/" + key, "state": results[key]} for key in blocked
    ]
    summary.update(
        disposition="INCOMPLETE" if "UNKNOWN" in results.values() else "REJECTED",
        completed=order[:start], pending=order[start:],
    )
    failure = {
        "stop_reason": "adversarial_review",
        "candidate_commit": summary["candidate_commit"],
        "attempts": [{"evidence": observations}],
    }
    retained = {key: answers[key] for key in order[:start]}
    summary["audience"] = audience
    return _escalate(out, summary, binding, validators, blocked[0], retained, failure)


def _finish(out, binding, summary):
    if not summary["gaps"]:
        if not isinstance(binding, Admission):
            from .local_project import project_receipt

            summary["verification"] = project_receipt(out, summary)
        summary["disposition"] = "ACCEPTED"
    _json(out / "plan-result.json", summary)


@dataclass(frozen=True)
class _PlanOptions:
    audience: Audience = "human"
    resume: Path | None = None
    reply: Reply | None = None
    record_review_inputs: bool = False
    batch_answers: dict[str, dict] | None = None


def _begin(git, binding, kit, out, resume, reply):
    if (resume is None) != (reply is None):
        raise ValueError("continuation requires both the prior run and a reply")
    base = git.require_commit(binding.revision)
    if kit.resolve().is_relative_to(git.repo):
        raise ValueError("the trusted validator must be outside the candidate repository")
    summary = {"disposition": "INCOMPLETE", "base_commit": base, "completed": [], "pending": list(binding.slots)}
    if any(out.iterdir()):
        raise ValueError("plan output must be empty")
    validators = {
        p.relative_to(kit).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for pattern in ("tools/*.py", "schemas/*.json")
        for p in sorted(kit.glob(pattern))
    }
    _json(out / "validators.json", validators)
    _json(out / "admission.json", binding.model_dump(mode="json"))
    _json(out / "plan-result.json", summary)
    return base, summary, validators


def _complete(git, binding, out, summary, validators, answers, final_checks):
    base, audience = summary["candidate_commit"], summary["audience"]
    if final_checks and not summary["gaps"]:
        from .local_adversarial import evaluate

        try:
            results = evaluate(git, base, final_checks)
        except (OSError, RuntimeError, ValueError):
            results = dict.fromkeys(final_checks, "UNKNOWN")
        _json(out / "adversarial.json", {
            "revision": base, "admission": summary["admission"], "results": results,
        })
        if any(state != "PASS" for state in results.values()):
            return _reject_final(out, summary, binding, validators, audience, answers, results)
    _finish(out, binding, summary)
    return summary


def _run_current(git, current, dest, session_factory, record_review_inputs, supplied, revalidated):
    result = run_task(
        git,
        current,
        dest,
        mode="targeted",
        session_factory=session_factory,
        include_check_details=False,
        stop_on_repeat=True,
        review_malformed=record_review_inputs,
        supplied=supplied,
        origin="revalidated" if revalidated else "reviewer",
    )
    return result


def _record_public(root, gaps, trace, hashes, result, previous, dest):
    evidence = _observations(trace, hashes, result)
    report = gaps.build_report(root, evidence, previous)
    _json(dest / "evidence.json", evidence)
    _json(dest / "gaps.json", report)
    return report, evidence


def _localize(summary, trace, evidence, order):
    from .local_design import localize

    failed = [k for k, v in (evidence["results"] or {}).get("cases", {}).items() if v == "fail"]
    summary["localization"] = localize(trace, failed, order)


def run_plan(git: LocalGit, binding: Admission | Project, out: Path, *, kit: Path, session_factory, **options) -> dict:
    settings = _PlanOptions(**options)
    resume, reply, audience = settings.resume, settings.reply, settings.audience
    record_review_inputs = settings.record_review_inputs
    base, summary, validators = _begin(git, binding, kit, out, resume, reply)
    with measure(out, "plan", summary), tempfile.TemporaryDirectory(prefix="long-haul-spec-") as tmp:
        root = Path(tmp)
        git.materialize(base, root)
        final_checks, task_checks = {}, {}
        gaps, queue, hashes, trace = _prepare(root, binding, kit, final_checks, task_checks)
        if not isinstance(binding, Admission):
            summary.update(kind=binding.kind, features=trace["features"], admission=digest(binding.model_dump(mode="json")))
        slots = _validate(git, binding, queue)
        if record_review_inputs:
            _json(out / "review-inputs.json", {k: t._review_inputs for k, t in queue.items()})
        summary.update(pending=list(queue), audience=audience)
        _json(out / "plan-result.json", summary)
        if settings.batch_answers is not None and (
            resume is not None or isinstance(binding, Admission)
            or settings.batch_answers.keys() != queue.keys()
            or any(not isinstance(a, dict) for a in settings.batch_answers.values())
        ):
            raise ValueError("batch answers require an entire fresh project")
        retained, target = {}, None
        if resume is not None:
            retained, target = _resume(resume, reply, binding, validators, audience, queue)
            summary["reply_to"] = reply.request_id
            summary["resume_task"] = target
            _json(out / "reply.json", reply.model_dump())
        answers = {}
        previous = None
        for key, task in queue.items():
            dest = out / key
            try:
                current = _bound_task(git, task, base, slots[key])
                current, supplied = _direct(current, reply, key, target, retained)
                if settings.batch_answers is not None:
                    supplied = settings.batch_answers[key]
                result = _run_current(git, current, dest, session_factory, record_review_inputs,
                                      supplied, key in retained)
            except (ValueError, RuntimeError, OSError) as exc:
                summary.update(last_task=key, error=str(exc))
                return _escalate(
                    out, summary, binding, validators, key, answers, {"stop_reason": "execution_error"}
                )
            previous, evidence = _record_public(root, gaps, trace, hashes, result, previous, dest)
            summary.update(disposition=result["disposition"], last_task=key, gaps=previous["gaps"])
            if result["disposition"] != "ACCEPTED":
                _localize(summary, trace, evidence, [*answers, key])
                return _escalate(out, summary, binding, validators, key, answers, result)
            if key in task_checks:
                from .local_adversarial import check_task

                failure = check_task(git, dest, key, task_checks[key], summary["admission"], result["candidate_commit"])
                if failure:
                    summary.update(disposition=failure["disposition"])
                    return _escalate(out, summary, binding, validators, key, answers, failure)
            answers[key] = selected_attempt(result)["route"]["answer"]
            _advance(git, binding, slots, key, base, result["candidate_commit"], summary["pending"])
            base = result["candidate_commit"]
            summary["completed"].append(key)
            summary["pending"].remove(key)
            summary.update(candidate_commit=base, disposition="INCOMPLETE", worktree=result["worktree"])
            _json(out / "plan-result.json", summary)
        return _complete(git, binding, out, summary, validators, answers, final_checks)
