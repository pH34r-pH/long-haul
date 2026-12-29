"""Compile reviewed task designs and executable public examples for Python projects."""

from __future__ import annotations

import ast
import re
from typing import Literal

from pydantic import Field, model_serializer, model_validator

from .contracts import AcceptancePredicate
from .local_handoff import Example, Text, _Record
from .local_retrieval import Source
from .local_worker import WorkerProfile


class Algorithm(_Record):
    state: Text
    steps: list[Text] = Field(min_length=1, max_length=12)
    invariant: Text
    output: Literal["body", "function", "body-or-function"] = "body"

    @model_serializer(mode="wrap")
    def _record(self, handler):
        data = handler(self)
        if self.output == "body":
            data.pop("output", None)
        return data


class Design(_Record):
    mode: Literal["focused", "plan-first"]
    tasks: dict[str, Algorithm] = Field(min_length=1)
    worker: WorkerProfile | None = None
    checkpoints: dict[str, list[Example]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def focused_worker(self):
        if self.worker and self.mode != "focused":
            raise ValueError("worker comparisons require focused mode")
        return self

    @model_serializer(mode="wrap")
    def _record(self, handler):
        record = handler(self)
        if not self.worker:
            record.pop("worker", None)
        if not self.checkpoints:
            record.pop("checkpoints", None)
        return record


def _literal(text):
    try:
        return ast.literal_eval(text)
    except (SyntaxError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise ValueError("public examples require Python literal values") from exc


def public_check(path, name, examples, signature=None):
    """Build a separate AppContainer script. Only canonical literals enter its data."""
    if not re.fullmatch(r"[A-Za-z_]\w*(/[A-Za-z_]\w*)*\.py", path):
        raise ValueError("executable examples require an importable Python module")
    cases = []
    for example in examples:
        args = _literal(example.given)
        expected = _literal(example.expected)
        if type(args) is not tuple:
            args = (args,)
        if signature:
            params = ast.parse(f"def {signature}:\n    pass").body[0].args
            positional = len(params.args) + len(params.posonlyargs)
            if (
                len(args) < positional - len(params.defaults)
                or (not params.vararg and len(args) > positional)
                or None in params.kw_defaults
            ):
                raise ValueError(f"example argument count disagrees with {name}")
        cases.append((args, expected))
    if not cases:
        raise ValueError("missing public examples")
    try:
        ast.literal_eval(repr(cases))
    except (ValueError, RecursionError, SyntaxError) as exc:
        raise ValueError("example values must round-trip as finite literals") from exc
    return f"""from importlib import import_module
from ast import literal_eval
function = getattr(import_module({path[:-3].replace("/", ".")!r}), {name!r})
for number, (args, expected) in enumerate(literal_eval({repr(cases)!r}), 1):
    actual = function(*args)
    if type(actual) is not type(expected) or actual != expected:
        raise AssertionError('public example %d failed' % number)
"""


def focus(sources, functions):
    """Resolve functions on the current revision. The slot still binds the full file."""
    texts = {s.label: s.text for s in sources}
    result = []
    for path, name in functions:
        text = texts[path]
        try:
            nodes = [
                n
                for n in ast.parse(text).body
                if isinstance(n, ast.FunctionDef) and n.name == name
            ]
        except (SyntaxError, RecursionError) as exc:
            raise ValueError("cannot inspect selected function") from exc
        if len(nodes) != 1:
            raise ValueError(f"expected one top-level definition of {name} in {path}")
        node = nodes[0]
        lines = text.splitlines(keepends=True)
        result.append(
            Source(f"{path}#{name}", "".join(lines[node.lineno - 1 : node.end_lineno]))
        )
    return result


def _function(project, key):
    signature = project.clarifications[key].signature
    return project.slots[key].path, ast.parse(f"def {signature}:\n    pass").body[
        0
    ].name


def _use_function(root, task, signature, *, optional=False):
    from .local_review import _function as selected_function
    from .local_review import _signature

    fn = selected_function(root, task)
    if (
        not fn
        or getattr(fn, "type_params", ())
        or task.slot.start != fn.body[0].lineno
        or task.slot.end != fn.end_lineno
        or getattr(fn.body[0], "decorator_list", None)
    ):
        raise ValueError("function output requires the complete function body slot")
    if optional:
        task._optional_signatures = (_signature(fn), signature)
        return
    task._function_signatures = (_signature(fn), signature)
    for instruction in (
        "Replace only the body without repeating the header.",
        "Replace only the body. Do not repeat the function header.",
    ):
        task.contract.objective = task.contract.objective.replace(
            instruction,
            "Write the complete Python function including its definition.",
            1,
        )


def attach(project, queue, leaves, cases, traces, root):
    if project.design.tasks.keys() != queue.keys():
        raise ValueError("design must cover the exact admitted tasks")
    parents = {m.feature: m.depends_on for m in project.features}
    scripts = {}
    public = []
    for key, task in queue.items():
        name = task.contract.mission_id
        direct = {name + "/" + k for k in leaves[key].parents}
        visible = [key] + [
            k for k in queue if k in direct or k.partition("/")[0] in parents[name]
        ]
        task._functions = [_function(project, k) for k in visible]
        task._plan_first = project.design.mode == "plan-first"
        plan = project.design.tasks[key]
        task._worker = project.design.worker
        if task._worker and task._worker.staged and len(plan.steps) > 1:
            width = (len(plan.steps) + 2) // 3
            task._stages = tuple(
                " ".join(plan.steps[i : i + width]) for i in range(0, len(plan.steps), width)
            )
        if plan.output != "body":
            _use_function(root, task, project.clarifications[key].signature,
                          optional=plan.output == "body-or-function")
        task.contract.context += "\n" + "\n".join(
            [
                "State: " + plan.state,
                *[f"{i}. {s}" for i, s in enumerate(plan.steps, 1)],
                "Invariant: " + plan.invariant,
            ]
        )
        examples = list(project.clarifications[key].examples)
        if leaves[key].behavior:
            examples.extend(leaves[key].behavior.examples)
        task._review_inputs = {
            "helpers": [project.clarifications[k].signature for k in visible[1:]],
            "examples": [example.model_dump() for example in examples],
            "cases": [name + "/" + case for case in leaves[key].tests],
        }
        case = "@public/" + key
        scripts[case] = public_check(
            *task._functions[0], examples, project.clarifications[key].signature
        )
        refs = {
            r for c in leaves[key].tests for r in cases[name + "/" + c]["requirements"]
        }
        cases[case] = {"requirements": sorted(refs)}
        traces[key]["cases"].append(case)
        public.append(
            AcceptancePredicate(
                predicate_id=case,
                kind="test",
                description="Check examples for " + key,
                command=["public-examples", key],
            )
        )
        task._scripts = scripts.copy()
        task.contract.success_predicates.extend(public)
    _checkpoints(project, queue, leaves, cases, traces)


def _checkpoints(project, queue, leaves, cases, traces):
    # Probe intermediate values on the final revision, outside the model context.
    final = queue[next(reversed(queue))]
    for key, examples in project.design.checkpoints.items():
        if key not in leaves or not examples or len(examples) > 16:
            raise ValueError("checkpoint needs a known producer and 1 to 16 examples")
        if {e.case for e in examples} - set(leaves[key].tests):
            raise ValueError("checkpoint case is not owned by its producer")
        case = "@checkpoint/" + key
        name = queue[key].contract.mission_id
        refs = {r for e in examples for r in cases[name + "/" + e.case]["requirements"]}
        cases[case] = {"requirements": sorted(refs)}
        traces[key]["cases"].append(case)
        final._scripts[case] = public_check(
            *_function(project, key), examples, project.clarifications[key].signature
        )
        final.contract.success_predicates.append(
            AcceptancePredicate(
                predicate_id=case,
                kind="test",
                description="Verify intermediate result for " + key,
                command=["public-examples", key],
            )
        )


def localize(trace, failed, order):
    """Identify producers by direct case ownership. Never guess from a shared requirement."""
    direct = set(failed) - {c for c in failed if c.startswith("@project/")}
    owners = [k for k in order if direct.intersection(trace["tasks"][k]["cases"])]
    return {
        "direct_owners": owners,
        "integration": [c for c in failed if c.startswith("@project/")],
        "retry_from": owners[0] if owners else None,
    }
