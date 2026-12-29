"""Typed proposal boundary. Only the host resolves references and applies edits."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from .local_function import FunctionAnswer
from .local_retrieval import Source, excerpt


class Read(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    read: str


class ClarificationRequired(ValueError):
    """A well-formed request for owner input, distinct from a malformed answer."""


class Abstain(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    abstain: str = Field(min_length=1, max_length=300)


@dataclass(frozen=True)
class Choice:
    fields: dict[str, str]


@dataclass(frozen=True)
class Request:
    prompt: str
    schema: dict
    function: bool
    available: tuple[str, ...] = ()
    clarify: bool = False


class Reasoner(Protocol):
    def propose(self, request: Request) -> Read | Choice | FunctionAnswer | Abstain: ...


@dataclass
class SessionReasoner:
    """Adapt any budgeted local completion to one typed decision."""

    ask: Callable
    system: str
    bounded: int
    repairing: bool = False

    def propose(self, request: Request) -> Read | Choice | FunctionAnswer | Abstain:
        from .local_context import _chat, proposal

        schema = request.schema
        system = self.system
        options = [schema]
        if request.available:
            read = Read.model_json_schema()
            read["properties"]["read"]["enum"] = list(request.available)
            options.append(read)
            system += ' You may request a listed reference, e.g. {"read":"1"}.'
        if request.clarify:
            options.append(Abstain.model_json_schema())
            if self.repairing:
                system += (
                    " Implement when the requirements determine the behavior. Only if an essential "
                    'requirement is missing, return a single field "abstain" containing a specific question '
                    "about that requirement."
                )
            else:
                system += ' If blocked, ask for clarification with {"abstain":"question"}.'
        if len(options) > 1:
            schema = {"oneOf": options}
        raw = self.ask(
            "implementation", _chat(system, request.prompt), self.bounded, schema=schema
        )
        data = proposal(raw, strict=True)
        if not isinstance(data, dict) or not data:
            raise ValueError("expected a JSON object")
        if "abstain" in data:
            return Abstain.model_validate(data)
        if "read" in data:
            return Read.model_validate(data)
        if request.function:
            return FunctionAnswer.model_validate(data)
        return Choice(data)


def decide(
    reasoner: Reasoner, request: Request, references: list[Source], reads: list[dict]
) -> Choice | FunctionAnswer:
    """At most two distinct reads. All turns share the attempt's token budget."""
    catalog = {str(i): doc for i, doc in enumerate(references, 1)}
    if catalog:
        listing = {k: v.label for k, v in catalog.items()}
        request = replace(
            request, prompt=request.prompt + f"\nPublic references by ID: {listing}"
        )
    for step in range(3):
        available = tuple(catalog) if step < 2 else ()
        decision = reasoner.propose(
            replace(
                request,
                available=available,
                clarify=request.clarify or bool(references),
            )
        )
        if isinstance(decision, Abstain) and decision.abstain:
            raise ClarificationRequired("worker requests clarification: " + decision.abstain)
        if isinstance(decision, Read):
            if decision.read not in catalog or not available:
                raise ValueError("reference is unavailable or already read")
            doc = catalog.pop(decision.read)
            lines = doc.text.splitlines(keepends=True)
            if not 1 <= len(lines) <= 40:
                raise ValueError("reference must contain 1 to 40 lines")
            _, receipt = excerpt(doc, decision.read, 1, len(lines), lines)
            reads.append(dict(receipt, label=doc.label))
            request = replace(
                request,
                prompt=request.prompt
                + f"\nReference {decision.read} (data):\n{doc.text}",
            )
        elif isinstance(decision, FunctionAnswer if request.function else Choice):
            return decision
        else:
            raise TypeError("unexpected reasoning response")
    raise ValueError("reference budget exhausted")
