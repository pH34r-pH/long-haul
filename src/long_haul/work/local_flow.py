"""Owner-declared semantics for rows produced by a prerequisite."""

import ast
from itertools import product
from typing import Literal

from pydantic import Field, model_validator

from .local_handoff import Example, Text, _Record


class LastWrite(_Record):
    """Two distinct, valid seed rows. All other fields comprise the key."""

    case: Text
    argument: Text
    given: Text
    field: Text
    states: list[Text] = Field(min_length=2, max_length=8)

    @model_validator(mode="after")
    def unique_states(self):
        if len(set(self.states)) != len(self.states):
            raise ValueError("transition states must be distinct")
        return self

    def examples(self, operation, target):
        labels = operation.source_fields
        if self.field not in labels or operation.fields.get(self.argument) != labels:
            raise ValueError("last-write probes require identical labeled input and source rows")
        key = [label for label in labels if label != self.field]
        if not key or operation.flow.key != key or operation.order != "input":
            raise ValueError("last-write key must include all other columns in order and preserve first appearance")
        index = labels.index(self.field)
        position = [arg.arg for arg in target.args.args].index(self.argument)
        args, first, other = self._seeds(position, len(labels), index)
        for old, new in product(self.states, repeat=2):
            before = (*first[:index], old, *first[index + 1:])
            after = (*first[:index], new, *first[index + 1:])
            for between in ([], [other]):
                rows = [before, *between, after]
                given = (*args[:position], rows, *args[position + 1:])
                yield Example(case=self.case, given=repr(given), expected=repr([after, *between]))

    def _seeds(self, position, width, index):
        try:
            args = ast.literal_eval(self.given)
        except (ValueError, RecursionError, SyntaxError) as exc:
            raise ValueError("provide literal positional arguments for transitions") from exc
        if not isinstance(args, tuple) or position >= len(args):
            raise ValueError("provide a positional argument tuple for transitions")
        rows = args[position]
        if not isinstance(rows, list) or len(rows) != 2 or any(
            not isinstance(r, tuple) or len(r) != width or r[index] not in self.states for r in rows
        ):
            raise ValueError("supply two valid transition seed rows")
        first, other = rows
        if first[:index] + first[index + 1:] == other[:index] + other[index + 1:]:
            raise ValueError("transition seed keys must differ")
        return args, first, other


class Flow(_Record):
    consume: Literal["all", "filtered"]
    key: list[Text] = Field(default_factory=list, max_length=32)
    exclusive_stop: Text | None = None
    last_write: LastWrite | None = None

    def describe(self, operation, helper):
        labels = operation.source_fields
        if len(self.key) != len(set(self.key)) or set(self.key) - set(labels):
            raise ValueError("key must name distinct source fields")
        if helper in labels:
            raise ValueError("source field shadows the required helper")
        lines = [f"Work only from the rows returned by {helper}. Input order means that result's order."]
        if self.consume == "all":
            lines.append("Process every returned row. Do not filter again using the original arguments.")
        if self.key:
            lines.append("Use the complete key (" + ", ".join(self.key) + ").")
        if self.exclusive_stop:
            if self.exclusive_stop not in labels:
                raise ValueError("exclusive stop must name a source field")
            lines.append(f"{self.exclusive_stop} is excluded. The last included index is {self.exclusive_stop} - 1.")
        if self.last_write:
            if self.consume != "all" or operation.kind != "group":
                raise ValueError("last-write groups must consume all rows")
            lines.append("For each key always replace the previous row, regardless of its state. Keep first key order.")
        return lines
