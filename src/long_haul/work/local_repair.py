"""Bounded public example replay for local Python repair. Never acceptance evidence."""

from __future__ import annotations

import ast
import hashlib
import json
import tempfile
import time
from pathlib import Path

_ERRORS = (
    "AssertionError",
    "AttributeError",
    "IndexError",
    "KeyError",
    "OverflowError",
    "TypeError",
    "ValueError",
    "ZeroDivisionError",
    "NameError",
    "Exception",
)


def samples(examples):
    """Use the shortest admitted arguments first, preserving ties and exact labels."""
    cases = []
    for row in examples:
        args = ast.literal_eval(row["given"])
        args = args if type(args) is tuple else (args,)
        expected = ast.literal_eval(row["expected"])
        cases.append((row["case"], repr(args), repr(expected)))
    return sorted(cases, key=lambda item: len(item[1].encode()))


_TRACE = """
import sys
from collections import deque
lines = deque(maxlen=16)
def record(frame, event, arg):
    if frame.f_code is not function.__code__:
        return None
    if event == 'line':
        lines.append(frame.f_lineno)
    return record
def invoke(args):
    lines.clear()
    sys.settrace(record)
    try:
        return function(*args)
    finally:
        sys.settrace(None)
"""


def probe(path, name, cases, *, trace=False):
    """Run only via the isolated Python checker, never in the supervisor."""
    module = path[:-3].replace("/", ".")
    extra = ", list(lines)" if trace else ""
    return f"""from importlib import import_module
from ast import literal_eval
from json import dumps
function = getattr(import_module({module!r}), {name!r})
{_TRACE if trace else ""}
for i, (_, given, wanted) in enumerate({cases!r}):
    args = literal_eval(given)
    expected = literal_eval(wanted)
    try:
        value = {"invoke(args)" if trace else "function(*args)"}
        if type(value) is not type(expected) or value != expected:
            print(dumps([i, 'actual', repr(value){extra}]))
            break
    except Exception as exc:
        kind = type(exc).__name__
        print(dumps([i, 'exception', kind if kind in {_ERRORS!r} else 'Exception'{extra}]))
        break
"""


def _executed(source, name, lines):
    """Resolve line numbers only against the pinned function. Never inspect frame data."""
    if len(source) > 65536:
        return []
    try:
        functions = [
            n
            for n in ast.parse(source).body
            if isinstance(n, ast.FunctionDef) and n.name == name
        ]
        if len(functions) != 1:
            return []
        labels = {}
        pending = list(functions[0].body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            pending.extend(ast.iter_child_nodes(node))
            if not isinstance(node, ast.stmt) or node.lineno not in lines:
                continue
            if isinstance(node, ast.Raise):
                label = "raise"
            elif isinstance(node, (ast.If, ast.While)):
                label = type(node).__name__.lower() + " " + ast.unparse(node.test)
            elif isinstance(node, ast.For):
                label = f"for {ast.unparse(node.target)} in {ast.unparse(node.iter)}"
            elif isinstance(
                node,
                (
                    ast.Return,
                    ast.Assign,
                    ast.AugAssign,
                    ast.Expr,
                    ast.Continue,
                    ast.Break,
                ),
            ):
                label = ast.unparse(node)
            else:
                label = type(node).__name__
            labels[node.lineno] = f"{node.lineno}: {label[:96]}"
        return [labels[n] for n in lines if n in labels]
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return []


def decode(output, cases, *, source=None, name=None):
    """Only a bounded value may come from the candidate. Rejoin labels on the host."""
    if not output or len(output) > 4096 or len(output.splitlines()) != 1:
        return None
    try:
        record = json.loads(output.decode("utf8"))
        if type(record) is not list or len(record) != (4 if source is not None else 3):
            return None
        index, kind, value = record[:3]
        if source is not None:
            lines = record[3]
            if (
                not isinstance(lines, list)
                or len(lines) > 16
                or any(type(n) is not int or n < 1 or n > 65536 for n in lines)
            ):
                return None
        if type(index) is not int or not 0 <= index < len(cases):
            return None
        case, args, expected = cases[index]
        if kind == "actual" and isinstance(value, str) and len(value) <= 512:
            actual = ast.literal_eval(value)
            wanted = ast.literal_eval(expected)
            if type(actual) is type(wanted) and actual == wanted:
                return None
            value = repr(actual)
        elif kind != "exception" or value not in _ERRORS:
            return None
        result = {"case": case, "input": args, "expected": expected, kind: value}
        if len(json.dumps(result)) > 1200:
            return None
        if source is not None:
            steps = _executed(source, name, lines)
            while steps and len(json.dumps(steps)) > 640:
                steps.pop(0)
            if steps:
                result["executed"] = steps
        return result
    except (ValueError, TypeError, SyntaxError, RecursionError, OverflowError):
        return None


def counterexample(git, task, commit, deadline):
    """Reproduce a public failure on its exact revision, under the original budget."""
    from .windows_local_check import python_check

    if not task._functions or deadline <= time.monotonic():
        return None
    cases = samples(task._review_inputs.get("examples", ()))
    if not cases:
        return None
    with tempfile.TemporaryDirectory(prefix="long-haul-repair-") as directory:
        arena = Path(directory)
        candidate = arena / "candidate"
        candidate.mkdir()
        git.materialize(commit, candidate)
        script = arena / "counterexample.py"
        path, name = task._functions[0]
        trace = getattr(task, "_trace_repair", False)
        source = (candidate / path).read_text(encoding="utf8") if trace else None
        script.write_text(probe(path, name, cases, trace=trace), encoding="utf8")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        result = python_check(
            arena, candidate, str(script), [], timeout=min(10, remaining)
        )
        if result.status == "completed" and result.returncode == 0:
            return decode(result.stdout, cases, source=source, name=name)
    return None


def fingerprint(replacements):
    """Ignore comments, formatting and function documentation in Python retries."""
    parts = []
    for path, (mode, data) in sorted(replacements.items()):
        if path.endswith(".py"):
            try:
                tree = ast.parse(data.decode("utf8"))
                for node in ast.walk(tree):
                    if (
                        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and ast.get_docstring(node) is not None
                    ):
                        node.body.pop(0)
                data = ast.dump(tree).encode()
            except (SyntaxError, ValueError, RecursionError):
                pass
        parts.append((path, mode, hashlib.sha256(data).hexdigest()))
    return tuple(parts)
