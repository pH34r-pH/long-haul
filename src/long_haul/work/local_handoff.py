"""Public task details and review exchanges for the pinned local plan runner."""

from __future__ import annotations

import hashlib
import json
import uuid
from itertools import product
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_serializer,
    model_validator,
)

from .local_context import proposal

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
Audience = Literal["agent", "human"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Example(_Record):
    case: Text
    given: Text
    expected: Text


class Transition(_Record):
    case: Text
    state: Text
    event: Text
    target: Text
    effect: Text


class Machine(_Record):
    states: list[Text] = Field(min_length=1, max_length=32)
    events: list[Text] = Field(min_length=1, max_length=32)
    transitions: list[Transition] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def deterministic(self):
        for labels in (self.states, self.events):
            if len(labels) != len(set(labels)):
                raise ValueError("duplicate state or event")
        cells = {(t.state, t.event) for t in self.transitions}
        if len(cells) != len(self.transitions) or cells != set(product(self.states, self.events)):
            raise ValueError("supply exactly one transition per state and event")
        if any(t.target not in self.states for t in self.transitions):
            raise ValueError("unknown transition target")
        return self


class Behavior(_Record):
    interface: Text
    invariants: list[Text] = Field(default_factory=list, max_length=16)
    examples: list[Example] = Field(default_factory=list, max_length=16)
    machine: Machine | None = None

    def render(self, cases: list[str]) -> str:
        rows = self.machine.transitions if self.machine else []
        if {item.case for item in [*self.examples, *rows]} != set(cases):
            raise ValueError("public examples and transitions must trace exactly the task cases")
        lines = [f"Interface: {self.interface}", *self.invariants]
        for item in self.examples:
            lines.append(f"{item.case}: {item.given} => {item.expected}")
        for t in rows:
            lines.append(f"{t.case}: {t.state} + {t.event} -> {t.target}. {t.effect}")
        return "\n".join(lines)


class Reply(_Record):
    request_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    guidance: Text | None = None
    answer: dict | None = None

    @model_validator(mode="after")
    def single_action(self):
        if (self.guidance is None) == (self.answer is None):
            raise ValueError("provide either guidance or a proposed slot answer")
        return self


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Brief(_Record):
    """Only the public material needed for an owner to guide a blocked producer."""

    signature: Text
    boundary: Text
    steps: list[Text]
    invariant: Text
    helpers: list[Text]
    examples: list[Example]
    rules: dict[str, str] | None = None
    scaffold_choices: dict[str, list[str]] | None = None

    @model_serializer(mode="wrap")
    def _record(self, handler):
        record = handler(self)
        if not self.rules:
            record.pop('rules', None)
        if self.scaffold_choices is None:
            record.pop("scaffold_choices", None)
        return record


def _brief(binding, key):
    design = getattr(binding, "design", None)
    if not design or (not design.task_checks and not design.tasks[key].scaffold and not design.tasks[key].rules):
        return None
    note = binding.clarifications[key]
    plan = design.tasks[key]
    required = plan.operation.requires if plan.operation else []
    choices = None
    if plan.scaffold:
        from .local_scaffold import Grouped

        choices = Grouped.for_task(binding, key).choices()
    return Brief(
        rules=plan.rules.model_dump() if plan.rules else None,
        scaffold_choices=choices,
        signature=note.signature, boundary=note.boundary, steps=plan.steps, invariant=plan.invariant,
        helpers=[binding.clarifications[k].signature for k in required], examples=note.examples[:2],
    )


class Review(_Record):
    run: str
    audience: Audience
    admission: str
    validators: str
    task: str
    reason: str
    failed_cases: list[str]
    unverified_cases: list[str]
    completed: list[str]
    remaining: list[str]
    candidate: str | None
    answers_sha256: str
    request_id: str = ""
    brief: Brief | None = None

    @model_serializer(mode="wrap")
    def _record(self, handler):
        record = handler(self)
        if self.brief is None:
            record.pop("brief", None)
        return record

    @classmethod
    def issue(cls, binding, validators, key, summary, answers, result):
        attempts = result.get("attempts", [])
        evidence = attempts[-1]["evidence"] if attempts else []
        reason = result.get(
            "stop_reason", "checks_failed" if result.get("disposition") == "REJECTED" else "incomplete"
        )
        request = cls(
            run=uuid.uuid4().hex,
            brief=_brief(binding, key),
            audience=summary["audience"],
            admission=digest(binding.model_dump(mode="json")),
            validators=digest(validators),
            task=key,
            reason=reason,
            failed_cases=[e["predicate_id"] for e in evidence if e["state"] == "FAIL"],
            unverified_cases=[e["predicate_id"] for e in evidence if e["state"] == "UNKNOWN"],
            completed=summary["completed"],
            remaining=summary["pending"],
            candidate=result.get("candidate_commit"),
            answers_sha256=digest(answers),
        )
        request.request_id = digest(request.model_dump(exclude={"request_id"}))
        return request


def load_record(path: Path):
    return proposal(path.read_text(encoding="utf8"), strict=True)


def continuation(folder: Path, reply: Reply, binding, validators, audience, order):
    request = Review.model_validate(load_record(folder / "escalation.json"))
    answers = load_record(folder / "accepted-answers.json")
    if (
        request.request_id != reply.request_id
        or digest(request.model_dump(exclude={"request_id"})) != reply.request_id
    ):
        raise ValueError("reply does not match escalation")
    if (
        request.audience != audience
        or request.admission != digest(binding.model_dump(mode="json"))
        or request.validators != digest(validators)
    ):
        raise ValueError("review owner, binding or validators changed")
    if (
        not isinstance(answers, dict)
        or request.answers_sha256 != digest(answers)
        or list(answers) != request.completed
        or request.completed + request.remaining != list(order)
        or not request.remaining
        or request.remaining[0] != request.task
    ):
        raise ValueError("invalid accepted prefix")
    return answers, request
