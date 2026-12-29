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


def probe(path, name, cases):
    """Run only via the isolated Python checker, never in the supervisor."""
    module = path[:-3].replace("/", ".")
    return f"""from importlib import import_module
from ast import literal_eval
from json import dumps
function = getattr(import_module({module!r}), {name!r})
for i, (_, given, wanted) in enumerate({cases!r}):
    args = literal_eval(given)
    expected = literal_eval(wanted)
    try:
        value = function(*args)
        if type(value) is not type(expected) or value != expected:
            print(dumps([i, 'actual', repr(value)]))
            break
    except Exception as exc:
        kind = type(exc).__name__
        print(dumps([i, 'exception', kind if kind in {_ERRORS!r} else 'Exception']))
        break
"""


def decode(output, cases):
    """Only a bounded value may come from the candidate. Rejoin labels on the host."""
    if not output or len(output) > 4096 or len(output.splitlines()) != 1:
        return None
    try:
        record = json.loads(output.decode("utf8"))
        if type(record) is not list or len(record) != 3:
            return None
        index, kind, value = record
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
        return result if len(json.dumps(result)) <= 1200 else None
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
        script.write_text(probe(*task._functions[0], cases), encoding="utf8")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        result = python_check(
            arena, candidate, str(script), [], timeout=min(10, remaining)
        )
        if result.status == "completed" and result.returncode == 0:
            return decode(result.stdout, cases)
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
