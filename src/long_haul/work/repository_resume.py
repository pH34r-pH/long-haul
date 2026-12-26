"""Replay the first interruption and its bounded repository retry from retained evidence."""

from __future__ import annotations

from dataclasses import dataclass

from ..events import ChainCheckpoint, Event, EventStore
from .checkpoints import WorkSession, materialize_checkpoint, render_digest
from .contracts import WorkContract
from .harness import HarnessResult, resume_harness_attempt, verify_semantic_trace

_INTERRUPTED = {"cancelled", "provider_failure", "timed_out", "harness_crash"}


@dataclass(frozen=True)
class RetainedTrace:
    """Canonical result and JSONL with a fingerprint retained independently of both."""

    result: bytes
    trace: bytes
    fingerprint: str

    def verify(self, budget):
        return verify_semantic_trace(
            self.result, self.trace, expected_result_fingerprint=self.fingerprint, max_bytes=budget,
        )


def interruption_event(previous: HarnessResult) -> Event:
    """Record a failed first attempt with no candidate. This does not authorize another run."""
    previous = HarnessResult.model_validate_json(previous.model_dump_json())
    first = previous.attempt
    if (previous.terminal not in _INTERRUPTED or previous.candidate is not None
            or first.attempt_number != 1 or first.previous_attempt is not None or first.checkpoint is not None):
        raise ValueError("expected an interrupted first attempt without a candidate")
    return Event(
        event_type="work_failure",
        source="repository-interruption-v1",
        payload={
            "contract_id": first.contract_id,
            "failure_id": first.attempt_id,
            "detail": previous.terminal,
            "result_fingerprint": previous.fingerprint,
        },
    )


def _prefix(store, anchor, previous):
    if (not isinstance(anchor, ChainCheckpoint) or type(anchor.event_count) is not int
            or type(anchor.seq) is not int or anchor.seq != anchor.event_count or anchor.seq <= 0):
        raise ValueError("expected an independently retained nonempty handoff anchor")
    replay = store.read_replay(strict=True, anchor=anchor)
    prefix = replay.events[:anchor.seq]
    if (replay.integrity_status != "verified_against_anchor" or not replay.complete
            or len(prefix) != anchor.seq or prefix[-1].event_hash != anchor.head_hash):
        raise ValueError("incomplete event history at the handoff")
    expected = interruption_event(previous)
    end = prefix[-1]
    if end.event_type != expected.event_type or end.source != expected.source or end.payload != expected.payload:
        raise ValueError("handoff does not end at the pinned interruption")
    return prefix


def _verify_projection(events, previous, actions):
    """Match the worker's action and input records in order, excluding other attempts."""
    expected = [item.event() for item in (*actions, *previous.inputs)]
    selected = []
    for event in events:
        if event.source not in {"harness-semantic-action-v1", "harness-input-v1"}:
            continue
        entry = event.payload.get("semantic_action") or event.payload.get("harness_input")
        if isinstance(entry, dict) and entry.get("attempt_id") == previous.attempt.attempt_id:
            selected.append(event)
    for actual, wanted in zip(selected, expected, strict=True):
        if (actual.id != wanted.id or actual.timestamp != wanted.timestamp or actual.event_type != wanted.event_type
                or actual.source != wanted.source or actual.payload != wanted.payload):
            raise ValueError("handoff history disagrees with the first trace")


def _rebuild(contract, previous, events, retry, max_chars):
    checkpoint = materialize_checkpoint(contract.contract_id, events)
    context = checkpoint.repository_context
    if (context is None or context.manifest.digest != previous.attempt.context_manifest.digest
            or context.source_fingerprint != contract.repository_work.source.fingerprint):
        raise ValueError("handoff lacks the frozen repository context")
    if retry.session_id == previous.attempt.session_id:
        raise ValueError("retry requires a fresh session")
    old = WorkSession(contract_id=contract.contract_id, crew_id=previous.attempt.crew_id,
                      session_id=previous.attempt.session_id)
    digest = render_digest(checkpoint, max_chars=max_chars)
    expected, _ = resume_harness_attempt(previous, old, checkpoint, digest, contract,
                                         retry.harness, retry.attempt_id)
    # resume_session issues a new random identifier. Its retained value is pinned by the second result.
    if expected.model_copy(update={"session_id": retry.session_id}) != retry:
        raise ValueError("retry differs from the reconstructed interruption, checkpoint or task digest")


def verify_interrupted_resume(
    contract: WorkContract,
    store: EventStore,
    anchor: ChainCheckpoint,
    previous: RetainedTrace,
    resumed: RetainedTrace,
    *,
    max_bytes: int,
    max_chars: int = 4000,
) -> HarnessResult:
    """Verify two traces and a trusted control prefix. Independent evaluation remains separate.

    The caller admits and bounds the event store, retains the prefix anchor before the retry,
    and supplies the original digest limit. The byte limit covers both result and trace pairs.
    Later log appends do not enter the reconstructed digest.
    """
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("expected a positive task digest limit")
    size = sum(len(item.result) + len(item.trace) for item in (previous, resumed))
    if type(max_bytes) is not int or not 0 < size <= max_bytes:
        raise ValueError("retained attempts exceed the combined byte budget")
    first, actions = previous.verify(max_bytes)
    second, _ = resumed.verify(max_bytes)
    first.attempt.check_contract(contract)
    second.attempt.check_contract(contract)
    events = _prefix(store, anchor, first)
    _verify_projection(events, first, actions)
    _rebuild(contract, first, events, second.attempt, max_chars)
    return second
