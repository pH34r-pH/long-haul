"""Compile reviewed task designs and executable public examples for Python projects."""

from __future__ import annotations

import ast
import keyword
import re
from typing import Annotated, Literal

from pydantic import Field, model_serializer, model_validator

from .contracts import AcceptancePredicate
from .local_flow import Flow
from .local_handoff import Example, Text, _Record
from .local_retrieval import Source
from .local_scaffold import Grouped
from .local_worker import WorkerProfile


def _row_fields(annotation, labels):
    if not (
        isinstance(annotation, ast.Subscript)
        and ast.unparse(annotation.value) == "list"
        and isinstance(row := annotation.slice, ast.Subscript)
        and ast.unparse(row.value) == "tuple"
        and isinstance(row.slice, ast.Tuple)
        and len(row.slice.elts) == len(labels) == len(set(labels))
        and all(label.isidentifier() and not keyword.iskeyword(label) for label in labels)
        and not any(isinstance(t, ast.Constant) and t.value is Ellipsis for t in row.slice.elts)
    ):
        raise ValueError("fields require unique names matching a fixed list of tuples")
    return ", ".join(f"row[{i}] = {label}" for i, label in enumerate(labels))


class Operation(_Record):
    kind: Literal["filter", "map", "group", "select", "aggregate", "sort", "format"]
    order: Literal["input", "specified", "irrelevant"]
    requires: list[Text] = Field(default_factory=list, max_length=12)
    fields: dict[Text, list[Text]] = Field(default_factory=dict, max_length=12)
    source: Text | None = None
    source_fields: list[Text] = Field(default_factory=list, max_length=32)
    flow: Flow | None = None
    boundaries: list[Example] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def consistent(self):
        if len(set(self.requires)) != len(self.requires):
            raise ValueError("duplicate required prerequisite")
        if self.flow and not self.source_fields:
            raise ValueError("flow requires labeled source rows")
        if self.source_fields and not self.source:
            raise ValueError("source_fields require a source helper")
        if self.kind == "sort" and self.order != "specified":
            raise ValueError("sorting requires a specified order")
        return self

    @model_serializer(mode="wrap")
    def _record(self, handler):
        record = handler(self)
        for key in ("fields", "source", "source_fields", "flow"):
            if not getattr(self, key):
                record.pop(key, None)
        return record

    def describe(self, signature, helpers):
        """Bind row labels and an optional first transform to the reviewed signatures."""
        target = _definition(signature)
        params = {arg.arg: arg.annotation for arg in target.args.args}
        lines = [
            f"Each row in {name}: {_row_fields(params.get(name), labels)}."
            for name, labels in self.fields.items()
        ]
        if self.source:
            if self.source not in self.requires:
                raise ValueError("source must be a required helper")
            helper = _definition(helpers[self.source].signature)
            if ast.dump(target.args) != ast.dump(helper.args) or any(
                (target.args.kwonlyargs, target.args.vararg, target.args.kwarg,
                 target.args.posonlyargs, target.args.defaults)
            ):
                raise ValueError("source requires matching fixed positional parameters")
            lines.append(
                f"First call {helper.name}({', '.join(params)}) with the original arguments unchanged "
                f"on every input. Apply the {self.kind} operation to its result."
            )
            if self.source_fields:
                positions = _row_fields(helper.returns, self.source_fields)
                lines.append(f"Each row returned by {helper.name}: {positions}.")
            if self.flow:
                lines.extend(self.flow.describe(self, helper.name))
        return lines

    def instructions(self):
        action = {
            "filter": "Keep qualifying elements unchanged.",
            "map": "Transform each input element.",
            "group": "Group items as specified.",
            "select": "Pick one item or use the specified empty result.",
            "aggregate": "Combine inputs into the requested result.",
            "sort": "Sort using the declared keys and tie rules.",
            "format": "Match the exact output format.",
        }[self.kind]
        order = {
            "input": " Preserve input order. Do not sort.",
            "specified": " Follow the ordering rules in the plan.",
            "irrelevant": "",
        }[self.order]
        return f"Operation {self.kind}: {action}{order}"


class OutputRules(_Record):
    cardinality: Text
    one_per: Literal['first_input', 'source'] | None = None
    order: Text
    stopping: Text
    invalid: Text

    @model_serializer(mode="wrap")
    def _record(self, handler):
        record = handler(self)
        if self.one_per is None:
            record.pop("one_per", None)
        return record

    def instructions(self):
        return [f"{name.title()}: {value}" for name, value in self.model_dump().items()]


class Reference(_Record):
    path: Text
    start: int = Field(ge=1)
    end: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def bounded(self):
        if not self.start <= self.end < self.start + 40:
            raise ValueError("reference must span 1 to 40 lines")
        return self


class Algorithm(_Record):
    trace_repair: bool = False
    candidates: Literal["serial", "compare", "adaptive"] = "serial"
    selection_examples: list[Example] = Field(default_factory=list, max_length=16)
    rules: OutputRules | None = None
    references: list[Reference] = Field(default_factory=list, max_length=8)
    operation: Operation | None = None
    scaffold: Literal["grouped"] | None = None
    state: Text
    steps: list[Text] = Field(min_length=1, max_length=12)
    invariant: Text
    output: Literal["body", "function", "body-or-function"] = "body"

    @model_validator(mode="after")
    def scaffold_source(self):
        if self.scaffold and (
            not self.operation or self.operation.kind != "map" or not self.operation.source
            or self.operation.requires != [self.operation.source]
        ):
            raise ValueError("grouped scaffold requires a map with one required source")
        return self

    @model_serializer(mode="wrap")
    def _record(self, handler):
        data = handler(self)
        if not self.trace_repair:
            data.pop("trace_repair", None)
        if self.candidates == "serial":
            data.pop("candidates", None)
        if not self.selection_examples:
            data.pop("selection_examples", None)
        if self.rules is None:
            data.pop("rules", None)
        if not self.references:
            data.pop("references", None)
        if self.operation is None:
            data.pop("operation", None)
        if self.scaffold is None:
            data.pop("scaffold", None)
        if self.output == "body":
            data.pop("output", None)
        return data


PrivateSuite = dict[str, Annotated[list[Example], Field(min_length=1, max_length=1024)]]


class Design(_Record):
    mode: Literal["focused", "plan-first"]
    tasks: dict[str, Algorithm] = Field(min_length=1)
    worker: WorkerProfile | None = None
    adversarial: PrivateSuite | None = None
    task_checks: PrivateSuite | None = None
    checkpoints: dict[str, list[Example]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def focused_worker(self):
        if self.task_checks is not None and self.adversarial is None:
            raise ValueError("task checks require a separate final adversarial suite")
        if self.worker and self.mode != "focused":
            raise ValueError("worker comparisons require focused mode")
        return self

    @model_serializer(mode="wrap")
    def _record(self, handler):
        record = handler(self)
        if not self.worker:
            record.pop("worker", None)
        if self.adversarial is None:
            record.pop("adversarial", None)
        if self.task_checks is None:
            record.pop("task_checks", None)
        if not self.checkpoints:
            record.pop("checkpoints", None)
        return record


def _literal(text):
    try:
        return ast.literal_eval(text)
    except (SyntaxError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise ValueError("public examples require Python literal values") from exc


def _module(path):
    if not re.fullmatch(r"[A-Za-z_]\w*(/[A-Za-z_]\w*)*\.py", path):
        raise ValueError("executable examples require an importable Python module")
    return path[:-3].replace("/", ".")


def _literal_cases(examples, signature, name):
    cases = []
    outcomes = {}
    params = _definition(signature).args if signature else None
    for example in examples:
        args = _literal(example.given)
        expected = _literal(example.expected)
        if type(args) is not tuple:
            args = (args,)
        if params:
            positional = len(params.args) + len(params.posonlyargs)
            if (
                len(args) < positional - len(params.defaults)
                or (not params.vararg and len(args) > positional)
                or None in params.kw_defaults
            ):
                raise ValueError(f"example argument count disagrees with {name}")
        # Compare normalized positional arguments, including scalar vs singleton tuple.
        previous = outcomes.setdefault(repr(args), expected)
        if type(previous) is not type(expected) or previous != expected:
            raise ValueError("conflicting expected results for the same public input")
        cases.append((args, expected))
    if not cases:
        raise ValueError("missing public examples")
    try:
        ast.literal_eval(repr(cases))
    except (ValueError, RecursionError, SyntaxError) as exc:
        raise ValueError("example values must round-trip as finite literals") from exc
    return cases


def public_check(path, name, examples, signature=None, *, required=(), source=None, independent=False):
    """Compile literal checks and optionally observe required helper calls."""
    module = _module(path)
    cases = _literal_cases(examples, signature, name)
    script = f"""from importlib import import_module
from ast import literal_eval
function = getattr(import_module({module!r}), {name!r})
"""
    if independent:
        # A separate process per producer, with fresh inputs for each call.
        return script + f"""from copy import deepcopy
for line in {tuple(map(repr, cases))!r}:
    args, expected = literal_eval(line)
    original = deepcopy(args)
    actual = function(*args)
    if type(actual) is not type(expected) or actual != expected or args != original:
        raise AssertionError('independent example failed')
print('checks completed')
"""
    if required:
        helpers = [(_module(path), symbol) for path, symbol in required]
        source_index = list(required).index(source) if source else None
        script += f"""import sys
from copy import deepcopy
helpers = [getattr(import_module(mod), symbol) for mod, symbol in {helpers!r}]
missing = {{id(fn.__code__): fn.__name__ for fn in helpers}}
source_index = {source_index!r}
source = helpers[source_index].__code__ if source_index is not None else None
def observe(frame, event, arg):
    if event == 'call':
        missing.pop(id(frame.f_code), None)
        if source is frame.f_code and frame.f_back.f_code is function.__code__:
            values = tuple(frame.f_locals[k] for k in source.co_varnames[:source.co_argcount])
            calls.append(values == original)
def invoke(*args):
    global calls, original
    calls = []
    original = deepcopy(args) if source else None
    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        result = function(*args)
        if source and (not calls or not all(calls)):
            raise AssertionError('source must receive original arguments on every example')
        return result
    finally:
        sys.setprofile(previous)
"""
    script += f"""for number, (args, expected) in enumerate(literal_eval({repr(cases)!r}), 1):
    actual = {"invoke" if required else "function"}(*args)
    if type(actual) is not type(expected) or actual != expected:
        raise AssertionError('public example %d failed' % number)
"""
    if required:
        script += """if missing:
    raise AssertionError('required helpers not exercised: ' + ', '.join(missing.values()))
"""
    return script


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


def _definition(signature):
    return ast.parse(f"def {signature}:\n    pass").body[0]


def _function(project, key):
    signature = project.clarifications[key].signature
    return project.slots[key].path, _definition(signature).name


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


def _apply_plan(project, key, task, root):
    task._plan_first = project.design.mode == "plan-first"
    plan = project.design.tasks[key]
    task._worker = project.design.worker
    task._clarify = plan.rules is not None
    if plan.references:
        from .local_git import windows_path

        if not plan.scaffold and plan.output != "function":
            raise ValueError("references require a function or scaffold task")
        blocked = {windows_path(p).casefold() for p in project.checks.values()}
        blocked.update(windows_path(slot.path).casefold() for slot in project.slots.values())
        for ref in plan.references:
            if windows_path(ref.path).casefold() in blocked:
                raise ValueError("references may not expose checks or task outputs")
        task._references = tuple(plan.references)
    if task._worker and task._worker.staged and len(plan.steps) > 1:
        width = (len(plan.steps) + 2) // 3
        task._stages = tuple(
            " ".join(plan.steps[i : i + width]) for i in range(0, len(plan.steps), width)
        )
    if plan.scaffold or plan.output != "body":
        _use_function(root, task, project.clarifications[key].signature,
                      optional=not plan.scaffold and plan.output == "body-or-function")
    task.contract.context += "\n" + "\n".join(
        [
            "State: " + plan.state,
            *[f"{i}. {s}" for i, s in enumerate(plan.steps, 1)],
            "Invariant: " + plan.invariant,
            *(plan.rules.instructions() if plan.rules else []),
        ]
    )
    return plan


def _apply_operation(project, key, task, leaf, functions, examples):
    required = []
    if operation := project.design.tasks[key].operation:
        if set(operation.requires) - (functions.keys() - {key}):
            raise ValueError("required helper must be a direct prerequisite")
        if {e.case for e in operation.boundaries} - set(leaf.tests):
            raise ValueError("boundary case is not owned by its task")
        required = [functions[k] for k in operation.requires]
        lines = operation.describe(project.clarifications[key].signature, project.clarifications)
        lines.append(operation.instructions())
        lines.extend(f"Call {symbol} from {path}." for path, symbol in required)
        lines.extend(f"Boundary {e.case}: {e.given} => {e.expected}" for e in operation.boundaries)
        task.contract.context += "\n" + "\n".join(lines)
        examples.extend(operation.boundaries)
        if operation.flow and (matrix := operation.flow.last_write):
            if matrix.case not in leaf.tests:
                raise ValueError("transition case is not owned by its task")
            examples.extend(matrix.examples(operation, _definition(project.clarifications[key].signature)))
    return required


def _visible_functions(project, key, name, queue, leaves, parents):
    direct = {name + "/" + k for k in leaves[key].parents}
    visible = [key] + [
        k for k in queue if k in direct or k.partition("/")[0] in parents[name]
    ]
    functions = {k: _function(project, k) for k in visible}
    return visible, functions


def attach(project, queue, leaves, cases, traces, root):
    if project.design.tasks.keys() != queue.keys():
        raise ValueError("design must cover the exact admitted tasks")
    parents = {m.feature: m.depends_on for m in project.features}
    scripts = {}
    public = []
    for key, task in queue.items():
        name = task.contract.mission_id
        visible, functions = _visible_functions(project, key, name, queue, leaves, parents)
        task._functions = list(functions.values())
        plan = _apply_plan(project, key, task, root)
        examples = list(project.clarifications[key].examples)
        if leaves[key].behavior:
            examples.extend(leaves[key].behavior.examples)
        operation = plan.operation
        required = _apply_operation(project, key, task, leaves[key], functions, examples)
        task._compare = plan.candidates in ("compare", "adaptive")
        task._trace_repair = plan.trace_repair
        task._adaptive = plan.candidates == "adaptive"
        if task._compare and task.contract.budget.max_attempts < 3:
            raise ValueError("candidate comparison requires a budget of at least three attempts")
        if {e.case for e in plan.selection_examples} - set(leaves[key].tests):
            raise ValueError("selection example is not owned by its task")
        examples.extend(plan.selection_examples)
        if plan.scaffold:
            task._scaffold = Grouped.for_task(project, key)
        task._review_inputs = {
            "helpers": [project.clarifications[k].signature for k in visible[1:]],
            "examples": [example.model_dump() for example in examples],
            "cases": [name + "/" + case for case in leaves[key].tests],
        }
        if required:
            task._review_inputs["required"] = [symbol for _, symbol in required]
        case = "@public/" + key
        scripts[case] = public_check(
            *task._functions[0], examples, project.clarifications[key].signature,
            required=required, source=functions[operation.source] if operation and operation.source else None,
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
