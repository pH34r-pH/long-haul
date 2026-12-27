"""Disposable, scope-filtered support and refutation over trusted observation events.

Callers supply a verified log prefix and current permitted sources. This
experiment grants no access and never materializes an acceptance decision.
"""
from __future__ import annotations

import time
import tracemalloc
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..events import Event

_SOURCE = "claim-evidence-v1"


class EvidenceChange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    claim_id: str = Field(min_length=1)
    scope: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    operation: Literal["support", "refute", "retract", "revoke"]
    justification_id: str | None = None


class ClaimView:
    """One rebuildable projection. IDs come from events, independently of storage."""

    def __init__(self, claim_id: str, scope: str, permitted_sources: Iterable[str]):
        if not claim_id.strip() or not scope.strip() or isinstance(permitted_sources, str):
            raise ValueError("explicit claim, scope and permitted sources are required")
        self.claim_id, self.scope = claim_id, scope
        self.permitted = frozenset(permitted_sources)
        self._seen: dict[str, EvidenceChange] = {}
        self._active: dict[str, EvidenceChange] = {}
        self._revoked: set[str] = set()

    def apply(self, event: Event) -> None:
        if event.event_type != "observation" or event.source != _SOURCE:
            return
        if (event.payload.get("scope") != self.scope or event.payload.get("claim_id") != self.claim_id
                or event.payload.get("source_id") not in self.permitted):
            return
        change = EvidenceChange.model_validate(event.payload)
        if not event.id.strip() or not change.source_id.strip():
            raise ValueError("missing evidence identity")
        if event.id in self._seen:
            if self._seen[event.id] != change:
                raise ValueError("conflicting evidence event ID")
            return
        self._update(event.id, change)
        self._seen[event.id] = change

    def _update(self, event_id: str, change: EvidenceChange) -> None:
        if change.operation == "retract":
            original = self._seen.get(change.justification_id)
            if (original is None or original.source_id != change.source_id
                    or original.operation not in {"support", "refute"}):
                raise ValueError("retraction must name an earlier justification by the same source")
            self._active.pop(change.justification_id, None)
        elif change.justification_id is not None:
            raise ValueError("only a retraction can target a justification")
        elif change.operation == "revoke":
            self._revoked.add(change.source_id)
            self._active = {key: item for key, item in self._active.items() if item.source_id != change.source_id}
        elif change.source_id not in self._revoked:
            self._active[event_id] = change

    def snapshot(self) -> dict:
        def evidence(operation):
            return [{"source_id": item.source_id, "event_id": key} for key, item in self._active.items()
                    if item.operation == operation]

        support, refutation = evidence("support"), evidence("refute")
        if support and refutation:
            state = "conflict"
        elif support:
            state = "supported"
        else:
            state = "refuted" if refutation else "unknown"
        return {"claim_id": self.claim_id, "scope": self.scope, "state": state,
                "support": support, "refutation": refutation}


def project_claim(events: Iterable[Event], *, claim_id: str, scope: str, permitted_sources: Iterable[str]) -> dict:
    view = ClaimView(claim_id, scope, permitted_sources)
    for event in events:
        view.apply(event)
    return view.snapshot()


def claim_events() -> list[Event]:
    sequence = (("support", "a"), ("support", "b"), ("refute", "c"),
                ("retract", "a"), ("revoke", "b"), ("revoke", "c"))
    return [Event(id=f"e{i}", timestamp=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=i),
                  source=_SOURCE, event_type="observation",
                  payload=EvidenceChange(claim_id="fixture", scope="evaluation", source_id=source, operation=op,
                                         justification_id="e1" if op == "retract" else None).model_dump())
            for i, (op, source) in enumerate(sequence, start=1)]


def _snapshots(events, *, incremental):
    config = {"claim_id": "fixture", "scope": "evaluation", "permitted_sources": ("a", "b", "c")}
    view = ClaimView(**config)
    result = []
    for i, event in enumerate(events, start=1):
        if incremental:
            view.apply(event)
            result.append(view.snapshot())
        else:
            result.append(project_claim(events[:i], **config))
    return result


def evidence_demo() -> dict:
    events = claim_events()
    snapshots = _snapshots(events, incremental=True)
    if snapshots != _snapshots(events, incremental=False):
        raise ValueError("claim projections disagree")
    return {"provenance": "simulated", "authority": "none",
            "steps": [{"event": event.model_dump(mode="json"), "view": view}
                      for event, view in zip(events, snapshots, strict=True)]}


def profile_evidence(rounds: int = 50) -> dict:
    """A bounded local microbenchmark, excluded from reproducible experiment bytes."""
    if not 1 <= rounds <= 1000 or tracemalloc.is_tracing():
        raise ValueError("expected 1–1000 rounds in a fresh tracing process")
    events = claim_events()
    result = {"rounds": rounds, "events_per_round": len(events), "provenance": "local-microbenchmark"}
    reference = _snapshots(events, incremental=False)
    for name, incremental in (("prefix-rebuild", False), ("incremental", True)):
        tracemalloc.start()
        try:
            start = time.perf_counter_ns()
            for _ in range(rounds):
                if _snapshots(events, incremental=incremental) != reference:
                    raise ValueError("claim projections disagree")
            elapsed = time.perf_counter_ns() - start
            result[name] = {"mean_round_ns": elapsed / rounds, "peak_python_bytes": tracemalloc.get_traced_memory()[1]}
        finally:
            tracemalloc.stop()
    return result
