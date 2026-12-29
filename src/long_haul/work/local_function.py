"""Render a whole Python function as a host-bound body replacement."""

import ast
import textwrap

from pydantic import BaseModel, ConfigDict, Field


class FunctionShapeError(ValueError):
    """The model returned something other than one function definition."""


class FunctionAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    function: str = Field(min_length=1)


def _parse(source):
    tree = ast.parse(source)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise FunctionShapeError("expected a single Python function")
    node = tree.body[0]
    if node.decorator_list or getattr(node, "type_params", ()):
        raise ValueError("unexpected decorator or type parameter")
    return node


def _interface(n):
    return n.name, ast.dump(n.args), ast.dump(n.returns) if n.returns else None


def represents_function(source: str, expected: str) -> bool:
    """Route a lone definition or a redeclaration of the target through body_only."""
    if len(source) > 65536:
        raise ValueError("invalid body or function source")
    try:
        statements = ast.parse(textwrap.dedent(source)).body
    except (SyntaxError, RecursionError) as e:
        raise ValueError("malformed body or function") from e
    name = expected.partition("(")[0]
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and (len(statements) == 1 or node.name == name)
        for node in statements
    )


def _extract_body(source, node):
    first = node.body[0]
    line = min(
        [first.lineno] + [d.lineno for d in getattr(first, "decorator_list", [])]
    )
    lines = source.splitlines(keepends=True)
    # A whitespace-only line inside a docstring is data. Encode its
    # literal before dedent normalizes blank lines, then check the full AST.
    doc = ast.get_docstring(node, clean=False)
    if doc is not None and first.end_lineno > first.lineno:
        start = lines[first.lineno - 1].encode()[: first.col_offset].decode()
        end = lines[first.end_lineno - 1].encode()[first.end_col_offset :].decode()
        lines[first.lineno - 1 : first.end_lineno] = [start + repr(doc) + end]
    block = "".join(lines[line - 1 :])
    if first.lineno == line and block[: first.col_offset].strip():
        block = block.encode()[first.col_offset :].decode()
    body = textwrap.dedent(block).strip("\n")
    return body


def body_only(source: str, expected: str, typed: str, *, indent: str = "    ") -> str:
    """Accept a single definition and compare its body after reindentation."""
    if not isinstance(source, str) or len(source) > 65536:
        raise ValueError("invalid function source")
    source = source.replace("\r\n", "\n").strip("\n")
    try:
        if "\r" in source:
            raise ValueError("bare carriage return in function")
        node = _parse(source)
        approved = [_parse(f"def {x}:\n    pass") for x in [expected, typed]]
        if _interface(node) not in [_interface(x) for x in approved]:
            raise ValueError("function signature differs from both approved forms")
        body = _extract_body(source, node)
        restored = _parse("def " + expected + ":\n" + textwrap.indent(body, indent))
        if [ast.dump(x) for x in node.body] != [ast.dump(x) for x in restored.body]:
            raise ValueError("body changed during extraction")
        return body
    except (SyntaxError, RecursionError) as e:
        raise ValueError("malformed function") from e


def normalize_import(source: str, module: str) -> str:
    """Drop one plain import only in a module consisting of that import and this def."""
    if len(source) > 65536 or not module or not source.startswith("import "):
        return source
    try:
        old, new = ast.parse(module).body, ast.parse(source).body
    except (SyntaxError, RecursionError):
        return source
    if len(old) != 2 or len(new) != 2 or not isinstance(new[0], ast.Import):
        return source
    imp, fn = new
    if not isinstance(fn, ast.FunctionDef) or not isinstance(old[1], ast.FunctionDef):
        return source
    if (len(imp.names) != 1 or imp.names[0].asname or not imp.names[0].name.isidentifier()
            or old[1].decorator_list or fn.decorator_list or old[1].name != fn.name
            or imp.names[0].name == fn.name or ast.dump(old[0]) != ast.dump(imp)):
        return source
    line = "import " + imp.names[0].name
    if module.splitlines()[0] != line or source.splitlines()[0] != line:
        return source
    return source.partition("\n")[2].lstrip("\n")
