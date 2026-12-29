"""Closed local generation contracts and bounded integer computation."""
from __future__ import annotations

import ast
import operator
import re

from pydantic import BaseModel, ConfigDict, Field


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    before: str | None
    after: str


class CandidateEdits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    edits: list[Edit] = Field(min_length=1)


class Calculation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expression: str = Field(max_length=128)


def edit_schema(existing_targets: tuple[str, ...] = ()) -> dict:
    # Inline the only reference so the server needs no JSON Pointer resolution.
    schema = CandidateEdits.model_json_schema()
    item = schema.pop("$defs")["Edit"]
    if existing_targets:
        item["properties"]["path"] = {"type": "string", "enum": list(existing_targets)}
        item["properties"]["before"] = {"type": "string"}
    schema["properties"]["edits"]["items"] = item
    return schema


_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}


def _extremum(node):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("min", "max") and len(node.args) == 2 and not node.keywords)


def _value(node: ast.expr, admitted: set[str]) -> int:
    if isinstance(node, ast.Constant) and type(node.value) is int and str(node.value) in admitted:
        result = node.value
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        result = -_value(node.operand, admitted)
    elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        left, right = _value(node.left, admitted), _value(node.right, admitted)
        if not right and isinstance(node.op, (ast.FloorDiv, ast.Mod)):
            raise ValueError("division by zero")
        result = _BINARY[type(node.op)](left, right)
    elif _extremum(node):
        function = min if node.func.id == "min" else max
        result = function(_value(arg, admitted) for arg in node.args)
    else:
        raise ValueError("unsupported expression or operand absent from task data")
    if not -(2**63) <= result < 2**63:
        raise ValueError("integer outside signed 64-bit range")
    return result


def calculate(expression: str, evidence: str) -> int:
    """Interpret a small expression tree. Never compile or execute model code."""
    if not 1 <= len(expression) <= 128 or not re.fullmatch(r"(?:min|max|[0-9 +*/%(),-])+", expression):
        raise ValueError("invalid calculator input")
    try:
        node = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError("invalid integer expression") from exc
    if sum(1 for _ in ast.walk(node)) > 48:
        raise ValueError("calculator node budget exceeded")
    admitted = {"0", "1", *re.findall(r"(?<![\w.])[0-9]+(?!\w|\.[0-9])", evidence)}
    return _value(node.body, admitted)
