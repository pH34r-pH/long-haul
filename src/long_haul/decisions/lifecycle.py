"""Event-backed decision positions using the existing append-only EventStore."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..events.store import Event, EventStore
from ..models import DecisionPosition
from ..work.repository_models import content_digest
from .engine import DecisionEngine, DecisionRecord, Resolution
from .isolated_capture import IsolatedPosition, task_input
from .objections import ObjectionTransition, materialize_objections


class RevealException(BaseModel):
    """Host-granted, single-use early disclosure of specific captured peers."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    exception_id: str = Field(min_length=1, max_length=128)
    decision_id: str = Field(min_length=1, max_length=128)
    recipient: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    embodiment_id: str = Field(min_length=1, max_length=128)
    peers: tuple[str, ...] = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=512)
    issued_at: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def validate_bound(self) -> RevealException:
        if (self.issued_at.utcoffset() is None or self.expires_at.utcoffset() is None
                or not timedelta(0) < self.expires_at - self.issued_at <= timedelta(minutes=5)):
            raise ValueError("reveal exception requires a timezone-aware lifetime of at most five minutes")
        if (len(set(self.peers)) != len(self.peers) or self.recipient in self.peers
                or not self.reason.strip() or any(not peer.strip() for peer in self.peers)):
            raise ValueError("reveal exception needs distinct peers and a nonempty reason")
        return self


class DecisionLifecycleEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    operation: Literal["created", "initial_captured", "initial_batch_captured", "reveal_exception", "final_captured", "resolved"]
    decision_id: str
    record: DecisionRecord | None = None
    position: DecisionPosition | None = None
    batch: tuple[IsolatedPosition, ...] | None = Field(default=None, max_length=64)
    reveal_exception: RevealException | None = None
    resolution: Resolution | None = None
    action: str | None = None
    authority_holder: str | None = None

    @model_validator(mode="after")
    def valid_operation_payload(self) -> DecisionLifecycleEvent:
        if self.operation == "created":
            _validate_creation_payload(self)
        elif self.operation in ("initial_captured", "final_captured"):
            _validate_position_payload(self)
        elif self.operation == "initial_batch_captured":
            _validate_batch_payload(self)
        elif self.operation == "reveal_exception":
            _validate_exception_payload(self)
        else:
            _validate_resolution_payload(self)
        return self


def _validate_creation_payload(event: DecisionLifecycleEvent) -> None:
    record = event.record
    invalid_record = (
        record is None
        or record.id != event.decision_id
        or record.initial_positions
        or record.final_positions
        or record.resolution is not None
        or record.action is not None
        or record.authority_holder is not None
    )
    extra_payload = any(
        value is not None
        for value in (event.position, event.batch, event.reveal_exception, event.resolution, event.action, event.authority_holder)
    )
    if invalid_record or extra_payload:
        raise ValueError("decision creation needs a matching unresolved empty record")


def _validate_position_payload(event: DecisionLifecycleEvent) -> None:
    position_missing = event.position is None
    extra_payload = any(
        value is not None
        for value in (event.record, event.batch, event.reveal_exception, event.resolution, event.action, event.authority_holder)
    )
    if position_missing or extra_payload:
        raise ValueError("position event needs only its typed position")


def _validate_batch_payload(event: DecisionLifecycleEvent) -> None:
    extra = (event.record, event.position, event.reveal_exception, event.resolution, event.action, event.authority_holder)
    if not event.batch or any(value is not None for value in extra):
        raise ValueError("initial batch event needs only its captured positions")


def _validate_exception_payload(event: DecisionLifecycleEvent) -> None:
    extra = (event.record, event.position, event.batch, event.resolution, event.action, event.authority_holder)
    if event.reveal_exception is None or any(value is not None for value in extra):
        raise ValueError("reveal exception event needs only its typed grant")
    if event.reveal_exception.decision_id != event.decision_id:
        raise ValueError("reveal exception does not match decision")


def _validate_resolution_payload(event: DecisionLifecycleEvent) -> None:
    invalid_action = not event.action or not event.action.strip()
    extra_payload = any(value is not None for value in (event.record, event.position, event.batch, event.reveal_exception))
    if event.resolution is None or invalid_action or extra_payload:
        raise ValueError("resolution event needs a resolution and nonempty action")


def materialize_decision(events: Sequence[Event], decision_id: str) -> DecisionRecord:
    """Rebuild one decision snapshot from canonical events, rejecting conflicting delivery."""
    seen: dict[str, str] = {}
    record: DecisionRecord | None = None
    has_objections = False
    engine = DecisionEngine()
    for index, event in enumerate(events):
        if not _accept_event(seen, event):
            continue
        if event.event_type == "objection_lifecycle":
            objection = ObjectionTransition.model_validate(event.payload)
            if objection.decision_id != decision_id:
                continue
            if record is None:
                raise ValueError("objection event precedes decision creation")
            if record.resolution is not None:
                raise ValueError("objection event follows terminal decision resolution")
            has_objections = True
            continue
        if event.event_type != "decision_lifecycle":
            continue
        transition = DecisionLifecycleEvent.model_validate(event.payload)
        if transition.decision_id != decision_id:
            continue
        record = _advance_decision(
            record, event, transition, events[:index], engine
        )
    if record is None:
        raise KeyError(f"decision {decision_id!r} is not present in event history")
    if has_objections:
        materialize_objections(events, record)
    return record


def _accept_event(seen: dict[str, str], event: Event) -> bool:
    serialized = event.model_dump_json()
    previous = seen.get(event.id)
    if previous is not None:
        if previous != serialized:
            raise ValueError("conflicting duplicate event identity")
        return False
    seen[event.id] = serialized
    return True


def _advance_decision(
    record: DecisionRecord | None,
    event: Event,
    transition: DecisionLifecycleEvent,
    history: Sequence[Event],
    engine: DecisionEngine,
) -> DecisionRecord:
    _validate_event_envelope(record, event, transition)
    if transition.operation == "created":
        if record is not None or transition.record is None:
            raise ValueError("decision history contains a repeated or malformed creation")
        return transition.record
    if record is None:
        raise ValueError("decision transition precedes its creation event")
    if record.resolution is not None:
        raise ValueError("decision event follows its terminal resolution")
    if transition.operation == "reveal_exception":
        _validate_reveal_exception(record, event, transition, history)
        return record
    if transition.operation == "initial_batch_captured":
        return _capture_batch(record, event, transition, engine)
    if transition.operation in ("initial_captured", "final_captured"):
        return _capture_position(record, event, transition, engine)
    if transition.resolution == "scoped_authority" and transition.authority_holder != event.actor:
        raise ValueError("scoped authority resolution actor must match its authority holder")
    return _resolve_decision(record, transition, history, engine)


def _validate_event_envelope(
    record: DecisionRecord | None,
    event: Event,
    transition: DecisionLifecycleEvent,
) -> None:
    participants = record.participants if record else _participants(transition)
    if event.actor not in participants:
        raise ValueError("decision event actor must be a participant")
    if not event.source:
        raise ValueError("decision event needs provenance source")


def _capture_position(
    record: DecisionRecord,
    event: Event,
    transition: DecisionLifecycleEvent,
    engine: DecisionEngine,
) -> DecisionRecord:
    position = transition.position
    if position is None or position.participant != event.actor:
        raise ValueError("position event actor must match its participant")
    if transition.operation == "initial_captured":
        return engine.capture_initial(record, position)
    return engine.capture_final(record, position)


def _capture_batch(record: DecisionRecord, event: Event, transition: DecisionLifecycleEvent,
                   engine: DecisionEngine) -> DecisionRecord:
    batch = transition.batch or ()
    names = [item.position.participant for item in batch]
    containers = [item.receipt.container_id for item in batch]
    if (event.source != "isolated-gvisor-initial-v1" or record.initial_positions or record.final_positions
            or len(names) != len(set(names)) or set(names) != record.participants
            or len(containers) != len(set(containers))):
        raise ValueError("isolated batch requires empty history and exact independent participant coverage")
    for item in batch:
        if (item.input_digest != content_digest(task_input(record, item.position.participant).encode())
                or not _valid_capture_receipt(item)):
            raise ValueError("isolated batch has invalid task or runtime provenance")
        record = engine.capture_initial(record, item.position)
    return record


def _validate_reveal_exception(record: DecisionRecord, event: Event, transition: DecisionLifecycleEvent,
                               history: Sequence[Event]) -> None:
    grant = transition.reveal_exception
    assert grant is not None
    captured = {position.participant for position in record.initial_positions}
    if (event.actor != grant.recipient or event.source != "mtls-session:" + grant.session_id
            or event.timestamp.utcoffset() is None or not grant.issued_at <= event.timestamp < grant.expires_at
            or grant.recipient not in captured or captured == record.participants
            or not set(grant.peers) <= captured):
        raise ValueError("reveal exception is not valid for the current capture and session")
    for previous in history:
        if previous.event_type == "decision_lifecycle" and previous.payload.get("operation") == "reveal_exception":
            prior = DecisionLifecycleEvent.model_validate(previous.payload).reveal_exception
            if prior is not None and prior.exception_id == grant.exception_id:
                raise ValueError("reveal exception was already used")


def _valid_capture_receipt(item: IsolatedPosition) -> bool:
    receipt = item.receipt
    return (receipt.outcome == "completed" and receipt.exit_code == 0 and receipt.cleanup == "removed"
            and receipt.process_stopped is True and receipt.startup_verified
            and receipt.provenance == "runtime-observation" and bool(receipt.resolved_image_id)
            and bool(receipt.stdout_digest) and bool(receipt.stderr_digest))


def _resolve_decision(
    record: DecisionRecord,
    transition: DecisionLifecycleEvent,
    history: Sequence[Event],
    engine: DecisionEngine,
) -> DecisionRecord:
    assert transition.resolution is not None and transition.action is not None
    return engine.resolve_with_events(
        record,
        transition.resolution,
        transition.action,
        history,
        transition.authority_holder,
    )


def _participants(transition: DecisionLifecycleEvent) -> frozenset[str]:
    return transition.record.participants if transition.record is not None else frozenset()


class DecisionLifecycle:
    """Rebuild local protocol state; actor labels are not authenticated authority.

    Runtime execution remains gated until a trusted identity and policy boundary
    controls event writers and decision dispatch.
    """

    def __init__(self, store: EventStore, decision_id: str):
        self.store = store
        self.decision_id = decision_id
        self._record_cache_checkpoint = None
        self._record_cache: DecisionRecord | None = None
        materialize_decision(store.events(), decision_id)

    @classmethod
    def create(
        cls,
        store: EventStore,
        record: DecisionRecord,
        *,
        actor: str,
        source: str,
    ) -> DecisionLifecycle:
        if record.initial_positions or record.final_positions or record.resolution is not None:
            raise ValueError("create from an unresolved record with no captured positions")
        if actor not in record.participants:
            raise ValueError("decision creator must be a participant")
        if not source:
            raise ValueError("decision creation needs provenance source")
        transition = DecisionLifecycleEvent(operation="created", decision_id=record.id, record=record)
        store.append_validated(
            Event(
                event_type="decision_lifecycle",
                actor=actor,
                source=source,
                payload=transition.model_dump(mode="json"),
            ),
            lambda history, candidate: materialize_decision((*history, candidate), record.id),
        )
        return cls(store, record.id)

    @property
    def record(self) -> DecisionRecord:
        checkpoint = self.store.current_checkpoint()
        if self._record_cache is not None and checkpoint == self._record_cache_checkpoint:
            return self._record_cache
        record = materialize_decision(self.store.events(), self.decision_id)
        self._record_cache_checkpoint = checkpoint
        self._record_cache = record
        return record

    def capture_initial(self, position: DecisionPosition, *, actor: str, source: str,
                        precommit: Callable[[], None] | None = None) -> DecisionRecord:
        if actor != position.participant:
            raise ValueError("initial position must be captured by its participant")
        return self._append(
            DecisionLifecycleEvent(
                operation="initial_captured", decision_id=self.decision_id, position=position
            ),
            actor,
            source, precommit,
        )

    def capture_final(self, position: DecisionPosition, *, actor: str, source: str,
                      precommit: Callable[[], None] | None = None) -> DecisionRecord:
        if actor != position.participant:
            raise ValueError("final position must be captured by its participant")
        return self._append(
            DecisionLifecycleEvent(
                operation="final_captured", decision_id=self.decision_id, position=position
            ),
            actor,
            source, precommit,
        )

    def capture_initial_batch(self, batch: tuple[IsolatedPosition, ...], *, expected_head: str,
                              actor: str) -> DecisionRecord:
        """Append one complete host-collected batch if history has not moved."""
        transition = DecisionLifecycleEvent(operation="initial_batch_captured", decision_id=self.decision_id, batch=batch)
        projected: list[DecisionRecord] = []
        event = Event(event_type="decision_lifecycle", actor=actor, source="isolated-gvisor-initial-v1",
                      payload=transition.model_dump(mode="json"))

        def validate(history: list[Event], candidate: Event) -> None:
            if not history or history[-1].event_hash != expected_head:
                raise ValueError("decision history changed during isolated capture")
            projected.append(materialize_decision((*history, candidate), self.decision_id))

        self.store.append_validated(event, validate)
        self._record_cache_checkpoint = None
        self._record_cache = None
        return projected[0]

    def record_reveal_exception(self, grant: RevealException, *, actor: str, source: str,
                                precommit: Callable[[], None]) -> DecisionRecord:
        transition = DecisionLifecycleEvent(operation="reveal_exception", decision_id=self.decision_id,
                                            reveal_exception=grant)
        return self._append(transition, actor, source, precommit)

    def resolve(
        self,
        resolution: Resolution,
        action: str,
        *,
        actor: str,
        source: str,
        authority_holder: str | None = None,
    ) -> DecisionRecord:
        return self._append(
            DecisionLifecycleEvent(
                operation="resolved",
                decision_id=self.decision_id,
                resolution=resolution,
                action=action,
                authority_holder=authority_holder,
            ),
            actor,
            source,
        )

    def resolve_guarded(self, transition: DecisionLifecycleEvent, *, actor: str, source: str,
                        precommit: Callable[[], None]) -> DecisionRecord:
        """Resolve with a trusted host check inside the event-store writer lock."""
        if transition.operation != "resolved" or transition.decision_id != self.decision_id:
            raise ValueError("guarded transition must resolve this decision")
        return self._append(transition, actor, source, precommit)

    def _append(self, transition: DecisionLifecycleEvent, actor: str, source: str,
                precommit: Callable[[], None] | None = None) -> DecisionRecord:
        projected: list[DecisionRecord] = []

        def validate(history: list[Event], candidate: Event) -> None:
            projected.append(materialize_decision((*history, candidate), self.decision_id))
            if precommit is not None:
                precommit()

        self.store.append_validated(
            Event(
                event_type="decision_lifecycle",
                actor=actor,
                source=source,
                payload=transition.model_dump(mode="json"),
            ),
            validate,
        )
        self._record_cache_checkpoint = None
        self._record_cache = None
        return projected[0]
