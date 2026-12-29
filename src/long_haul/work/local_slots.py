"""Bind one owner-selected edit to pinned source before model interaction."""
from __future__ import annotations

import ast
import hashlib
import re
import textwrap
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .local_retrieval import Source
from .local_tools import CandidateEdits, Edit


class IntegerSlot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["integer", "calculate"]
    path: str
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z_0-9]*$")


class LinesSlot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["lines"]
    path: str
    start: int = Field(ge=1)
    end: int = Field(ge=1)


Slot = Annotated[IntegerSlot | LinesSlot, Field(discriminator="kind")]


class IntegerAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    value: int

    @field_validator("value")
    @classmethod
    def signed_integer(cls, value: int) -> int:
        # Keep the decoder grammar simple. Enforce the range independently.
        if not -(2**63) <= value < 2**63:
            raise ValueError("integer outside signed 64-bit range")
        return value


class Replacement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    replacement: str = Field(min_length=1)


def _parse(text: str) -> ast.Module:
    try:
        return ast.parse(text)
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("slot requires syntactically valid Python") from exc


def _assignment(text: str, name: str) -> tuple[int, int]:
    nodes = [node for node in _parse(text).body if isinstance(node, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)]
    if len(nodes) != 1:
        raise ValueError("slot requires a unique module-level assignment")
    return nodes[0].lineno, nodes[0].lineno


@dataclass(frozen=True)
class BoundSlot:
    spec: Slot
    source: str
    before: str
    start: int
    end: int

    def receipt(self) -> dict:
        return {**self.spec.model_dump(), "start": self.start, "end": self.end,
                "sha256": hashlib.sha256(self.before.encode()).hexdigest()}

    def materialize(self, value: int | str) -> dict:
        if isinstance(self.spec, IntegerSlot):
            number = IntegerAnswer(value=value).value
            after = re.sub(r"(?<==)([ \t]*)-?[0-9]+", lambda m: m[1] + str(number), self.before, count=1)
        else:
            fragment = Replacement(replacement=value).replacement
            if "\r" in fragment.replace("\r\n", ""):
                raise ValueError("bare carriage return in slot replacement")
            indent = self.before[:len(self.before) - len(self.before.lstrip(" \t"))]
            body = textwrap.dedent(fragment.replace("\r\n", "\n").strip("\n"))
            if not body.strip():
                raise ValueError("empty slot replacement")
            after = textwrap.indent(body, indent)
        if after == self.before.replace("\r\n", "\n"):
            raise ValueError("unchanged slot")
        if self.spec.path.casefold().endswith(".py"):
            _parse(self.source.replace(self.before, after, 1))
        edit = Edit(path=self.spec.path, before=self.before, after=after)
        return CandidateEdits(edits=[edit]).model_dump()


def _slot_source(spec, core):
    sources = [s.text for s in core if s.label == spec.path]
    if len(sources) != 1:
        raise ValueError("slot requires one complete file in core")
    text = sources[0]
    if "\r" in text.replace("\r\n", "") or ("\r\n" in text and "\n" in text.replace("\r\n", "")):
        raise ValueError("slot requires uniform line endings")
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    return text, lines


def resolve_slot(spec: Slot, core: list[Source]) -> BoundSlot:
    text, lines = _slot_source(spec, core)
    if isinstance(spec, IntegerSlot):
        if not spec.path.casefold().endswith(".py"):
            raise ValueError("integer slots require Python source")
        start, end = _assignment(text, spec.name)
    else:
        start, end = spec.start, spec.end
    if not 1 <= start <= end <= len(lines):
        raise ValueError("invalid slot range")
    before = ("\r\n" if "\r\n" in text else "\n").join(lines[start - 1:end])
    if not before.strip() or text.find(before) != text.rfind(before):
        raise ValueError("slot must identify a unique nonempty span")
    if isinstance(spec, IntegerSlot) and not re.fullmatch(
        re.escape(spec.name) + r"[ \t]*=[ \t]*-?[0-9]+[ \t]*(?:#.*)?", before
    ):
        raise ValueError("slot must be a single decimal integer assignment")
    return BoundSlot(spec, text, before, start, end)
