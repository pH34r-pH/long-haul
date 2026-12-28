"""Compile reviewed task designs and executable public examples for Python projects."""

from __future__ import annotations

import ast
import re
from typing import Literal

from pydantic import Field, model_serializer

from .contracts import AcceptancePredicate
from .local_handoff import Example, Text, _Record
from .local_retrieval import Source


class Algorithm(_Record):
    state: Text
    steps: list[Text] = Field(min_length=1, max_length=12)
    invariant: Text


class Design(_Record):
    mode: Literal["focused", "plan-first"]
    tasks: dict[str, Algorithm] = Field(min_length=1)
    checkpoints: dict[str, list[Example]] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def _record(self, handler):
        record = handler(self)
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


def attach(project, queue, leaves, cases, traces):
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
