"""Review and enrich project contracts without inference or candidate execution."""

from __future__ import annotations

import ast
import re
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field

from .local_executor import _json
from .local_handoff import Example, Text, digest, load_record
from .local_specified import _Strict, _validate
from .local_worker import WorkerProfile, adapt


class Clarification(_Strict):
    signature: Text
    boundary: Text
    examples: list[Example] = Field(min_length=1, max_length=8)


def _function(root, task):
    slot = task.slot
    if slot.kind != "lines" or not slot.path.endswith(".py"):
        return None
    try:
        tree = ast.parse((root / slot.path).read_text(encoding="utf8"))
    except (SyntaxError, RecursionError) as exc:
        raise ValueError(f"cannot inspect {slot.path}") from exc
    matches = [
        fn
        for fn in tree.body
        if isinstance(fn, ast.FunctionDef)
        and fn.lineno < slot.start <= slot.end <= fn.end_lineno
    ]
    return matches[0] if len(matches) == 1 else None


def _signature(fn):
    return (
        fn.name
        + "("
        + ast.unparse(fn.args)
        + ")"
        + (" -> " + ast.unparse(fn.returns) if fn.returns else "")
    )


def _declared(text):
    try:
        tree = ast.parse(f"def {text}:\n    pass")
    except (SyntaxError, RecursionError):
        return None
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        return None
    fn = tree.body[0]
    if len(fn.body) != 1 or not isinstance(fn.body[0], ast.Pass):
        return None
    return fn


def _parameters(fn):
    args = deepcopy(fn.args)
    for node in ast.walk(args):
        if isinstance(node, ast.arg):
            node.annotation = None
    return ast.dump(args)


def _same_function(source, declared):
    return source.name == declared.name and _parameters(source) == _parameters(declared)


def _vague(annotation):
    # Names are inspected as syntax only. Do not resolve types in the target environment.
    if isinstance(annotation, ast.Subscript):
        return _vague(annotation.slice)
    if isinstance(annotation, ast.Name):
        return annotation.id in {
            "Any",
            "object",
            "list",
            "tuple",
            "set",
            "dict",
            "List",
            "Tuple",
            "Set",
            "Dict",
        }
    if isinstance(annotation, ast.Attribute):
        return _vague(ast.Name(id=annotation.attr))
    return any(_vague(child) for child in ast.iter_child_nodes(annotation))


def _annotation_conflict(source, fn, args):
    actual = {
        n.arg: ast.unparse(n.annotation)
        for n in ast.walk(source.args)
        if isinstance(n, ast.arg) and n.annotation
    }
    if any(
        actual.get(a.arg, ast.unparse(a.annotation)) != ast.unparse(a.annotation)
        for a in args
    ):
        return "input annotations conflict with the pinned function"
    if source.returns and ast.unparse(source.returns) != ast.unparse(fn.returns):
        return "return annotation conflicts with the pinned function"


def _shape(source, text):
    fn = _declared(text)
    if not fn or not fn.returns:
        return "supply a typed signature including the return shape"
    args = [node for node in ast.walk(fn.args) if isinstance(node, ast.arg)]
    if any(not arg.annotation for arg in args):
        return "annotate every input shape"
    if any(_vague(node) for node in [fn.returns, *(arg.annotation for arg in args)]):
        return "specify concrete types and the element shapes of containers"
    if issue := _annotation_conflict(source, fn, args):
        return issue
    if not _same_function(source, fn):
        return "signature disagrees with the pinned function"
    return None


def _check_examples(leaf, detail):
    allowed = set(leaf.tests)
    if {e.case for e in detail.examples} != allowed:
        return "provide boundary examples for every task case and no other cases"
    published = leaf.behavior.examples if leaf.behavior else []
    expected = {}
    for item in [*published, *detail.examples]:
        if expected.setdefault(item.given, item.expected) != item.expected:
            return "conflicting expected results for the same public input"
    public = {(x.case, x.given) for x in published}
    if {e.case for e in detail.examples if (e.case, e.given) not in public} != allowed:
        return "add a distinct boundary example"
    return None


_BOUNDARIES = (
    (r"\b(missing|empty|blank|none|absent|optional)\b", "missing or empty input"),
    (
        r"\b(duplicate\w*|ties?|first|last|order\w*|sort\w*)\b",
        "duplicates, ties and order",
    ),
    (
        r"\b(minimum|maximum|limit|negative|positive|zero|cap|interval\w*|tolerance)\b",
        "values at and outside the limit",
    ),
    (
        r"\b(cycle\w*|links?|ancestor\w*|graph|chain\w*)\b",
        "cycles and unreachable nodes",
    ),
)


def _public_issues(fn, leaf, note):
    if leaf.behavior and (public := _declared(leaf.behavior.interface)):
        if not _same_function(fn, public):
            yield "public interface disagrees with the pinned function"
        elif (
            note
            and (
                public.returns
                or any(
                    isinstance(n, ast.arg) and n.annotation
                    for n in ast.walk(public.args)
                )
            )
            and (issue := _shape(public, note.signature))
        ):
            yield "public interface: " + issue


def _issues(fn, leaf, task, note):
    if not fn:
        yield "preparation needs one top-level Python function body per slot"
        return
    yield from _public_issues(fn, leaf, note)
    if note:
        yield from filter(
            None, (_shape(fn, note.signature), _check_examples(leaf, note))
        )
    else:
        missing = _shape(fn, _signature(fn))
        concerns = [
            name
            for pattern, name in _BOUNDARIES
            if re.search(pattern, task.contract.context, re.IGNORECASE)
        ]
        boundary = ", ".join(concerns) or "a boundary relevant to this function"
        yield (
            (missing + ". " if missing else "")
            + "Provide a public case for "
            + boundary
        )


def review(root, project, queue, leaves):
    """Collect actionable gaps against the same pinned graph that execution uses."""
    notes = project.clarifications or {}
    problems = []
    template = {}
    for key, task in queue.items():
        fn = _function(root, task)
        leaf = leaves[key]
        template[key] = {
            "signature": _signature(fn) if fn else "",
            "boundary": "",
            "examples": [{"case": c, "given": "", "expected": ""} for c in leaf.tests],
        }
        problems.extend(
            [key, issue] for issue in _issues(fn, leaf, task, notes.get(key))
        )
    for key in sorted(notes.keys() - queue.keys()):
        problems.append([key, "unknown task"])
    groups = [
        {ref.partition("#")[0] for ref in check.requirements}
        for check in project.integration.values()
    ]
    for member in project.features:
        for parent in member.depends_on:
            if not any({member.feature, parent} <= group for group in groups):
                problems.append(
                    [
                        member.feature,
                        f"no integration case links this feature to {parent}",
                    ]
                )
    return {
        "revision": project.revision,
        "admission_sha256": digest(project.model_dump(mode="json")),
        "findings": [{"task": k, "issue": v} for k, v in problems],
        "template": template,
    }


def enrich(project, queue, leaves):
    parents = {member.feature: member.depends_on for member in project.features}
    for key, task in queue.items():
        name = task.contract.mission_id
        note = project.clarifications[key]
        direct = {name + "/" + k for k in leaves[key].parents}
        signatures = [
            d.signature
            for k, d in project.clarifications.items()
            if k in direct or k.partition("/")[0] in parents[name]
        ]
        lines = ["Exact interface: " + note.signature, "Boundary: " + note.boundary]
        lines.extend(f"{x.case}: {x.given} => {x.expected}" for x in note.examples)
        lines.extend("Available interface: " + item for item in signatures)
        task.contract.context += "\n" + "\n".join(lines)


def _review_input(admission, clarifications, design, worker_profile, boundary_answers):
    from .local_project import Project

    raw = load_record(admission)
    if clarifications:
        details = load_record(clarifications)
        if type(raw) is not dict or type(details) is not dict:
            raise ValueError("project and clarifications must be JSON objects")
        raw = {**raw, "clarifications": details}
    if design:
        raw = {**raw, "design": load_record(design)}
    if worker_profile:
        worker = (worker_profile if isinstance(worker_profile, WorkerProfile)
                  else WorkerProfile.model_validate(load_record(worker_profile)))
        raw = {**raw, "design": adapt(raw.get("design"), worker)}
    project = Project.model_validate(raw)
    if boundary_answers is not None:
        from .local_boundaries import approve

        project = approve(project, load_record(boundary_answers))
    return raw, project


@dataclass(frozen=True)
class Preparation:
    clarifications: Path | None = None
    design: Path | None = None
    worker_profile: Path | WorkerProfile | None = None
    suggest_boundaries: int | None = None
    boundary_answers: Path | None = None


def prepare(git, admission: Path, kit: Path, out: Path, options: Preparation):
    from .local_project import compile_project

    raw, project = _review_input(
        admission, options.clarifications, options.design, options.worker_profile, options.boundary_answers
    )
    git.require_commit(project.revision)
    if kit.resolve().is_relative_to(git.repo):
        raise ValueError("trusted kit must be outside the project")
    if out.resolve().is_relative_to(git.repo):
        raise ValueError("write the review outside the target repository")
    out.mkdir(parents=True, exist_ok=False)
    report = {}
    with tempfile.TemporaryDirectory(prefix="long-haul-review-") as tmp:
        root = Path(tmp)
        git.materialize(project.revision, root)
        _, queue, _, _ = compile_project(
            root, project, kit, report=report, suggest_boundaries=options.suggest_boundaries
        )
        _validate(git, project, queue)
    if project.design and project.design.worker:
        report["worker"] = project.design.worker.model_dump()
        report["choices"] = {
            key: {"output": task.scaffold or task.output, "stages": len(queue[key]._stages) or 1}
            for key, task in project.design.tasks.items() if key in queue
        }
    scaffolds = {
        key: {"instructions": task._scaffold.instructions(), "choices": task._scaffold.choices()}
        for key, task in queue.items() if task._scaffold
    }
    if scaffolds:
        report["scaffolds"] = scaffolds
    if worksheet := report.pop("boundary_review", None):
        worksheet["admission_sha256"] = report["admission_sha256"]
        worksheet["revision"] = project.revision
        _json(out / "boundary-review.json", worksheet)
        report["boundary_review"] = {
            "path": "boundary-review.json",
            "count": sum(map(len, worksheet["tasks"].values())),
        }
    template = report.pop("template")
    _json(out / "clarifications.json", template | (raw.get("clarifications") or {}))
    _json(out / "review.json", report)
    if not report["findings"]:
        _json(out / "prepared.json", project.model_dump(mode="json"))
    return report
