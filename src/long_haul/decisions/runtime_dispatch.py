"""Trusted-host, decision-bound invocation of an existing runtime adapter.

This is not a general capability gateway. The host must protect its session
registry, grant, adapter and event store from workers and untrusted writers.
"""
from __future__ import annotations

import ssl
from dataclasses import dataclass

from ..events.store import Event, EventStore
from ..mcp.mtls_sessions import MutualTLSSessions, SessionIdentity
from ..resource_policy_models import canonical_json
from ..runtime import (
    ExecutionRequest,
    ExecutionResult,
    RuntimeAdapter,
    RuntimeIdentity,
    ValidationDepth,
    ValidationState,
)
from ..work.repository_models import content_digest
from .lifecycle import DecisionLifecycleEvent, materialize_decision
from .objections import materialize_objections

_SOURCE = "decision-runtime-dispatch-v1"


@dataclass(frozen=True)
class RuntimeDispatchGrant:
    """Host-admitted exact action; never construct from contributor input."""
    decision_id: str
    resolver_crew_id: str
    request_fingerprint: str
    runtime_fingerprint: str


def execution_fingerprint(request: ExecutionRequest) -> str:
    return content_digest(canonical_json(request.model_dump(mode="json")).encode())


def runtime_fingerprint(runtime: RuntimeIdentity) -> str:
    return content_digest(canonical_json(runtime.model_dump(mode="json")).encode())


def _validate_history(history: list[Event], grant: RuntimeDispatchGrant, identity: SessionIdentity) -> None:
    record = materialize_decision(history, grant.decision_id)
    if record.resolution not in ("consensus", "consent", "scoped_authority"):
        raise ValueError("decision has no execution-eligible resolution")
    if record.action != "runtime-execution:" + grant.request_fingerprint:
        raise ValueError("resolved action does not match the admitted request")
    if materialize_objections(history, record).blocking_for_decision():
        raise ValueError("active objection prevents runtime execution")
    _validate_capture_and_resolver(history, grant, identity)
    _validate_not_dispatched(history, grant)


def _validate_capture_and_resolver(history: list[Event], grant: RuntimeDispatchGrant, identity: SessionIdentity) -> None:
    transitions = [(event, DecisionLifecycleEvent.model_validate(event.payload)) for event in history
                   if event.event_type == "decision_lifecycle" and event.payload.get("decision_id") == grant.decision_id]
    captures = [transition.operation for _, transition in transitions
                if transition.operation in ("initial_captured", "initial_batch_captured")]
    if captures != ["initial_batch_captured"]:
        raise ValueError("runtime execution requires one isolated initial batch")
    resolutions = [event for event, transition in transitions if transition.operation == "resolved"]
    if (len(resolutions) != 1 or resolutions[0].actor != identity.crew_id
            or resolutions[0].source != "mtls-session:" + identity.session_id):
        raise ValueError("runtime execution requires the live resolving session")


def _validate_not_dispatched(history: list[Event], grant: RuntimeDispatchGrant) -> None:
    for event in history:
        if (event.event_type == "request" and event.source == _SOURCE
                and (event.payload.get("decision_id") == grant.decision_id
                     or event.payload.get("request_fingerprint") == grant.request_fingerprint)):
            raise ValueError("decision or request was already dispatched")


class DecisionRuntimeDispatcher:
    """Host-owned one-shot runtime invocation, guarded by current replay."""

    def __init__(self, store: EventStore, sessions: MutualTLSSessions, adapter: RuntimeAdapter,
                 grant: RuntimeDispatchGrant) -> None:
        self._store, self._sessions, self._adapter, self._grant = store, sessions, adapter, grant

    def execute(self, connection: ssl.SSLSocket, request: ExecutionRequest) -> ExecutionResult:
        snapshot = ExecutionRequest.model_validate(request.model_dump(mode="json"))
        grant = self._grant
        if (snapshot.allow_unknown_runtime or execution_fingerprint(snapshot) != grant.request_fingerprint
                or snapshot.profile.runtime_id != self._adapter.runtime_id):
            raise ValueError("runtime request does not match the host grant")

        def invoke(identity: SessionIdentity) -> ExecutionResult:
            if identity.crew_id != grant.resolver_crew_id:
                raise ValueError("authenticated session has no runtime dispatch grant")
            event = Event(event_type="request", actor=identity.crew_id, source=_SOURCE,
                          payload={"decision_id": grant.decision_id, "request_id": snapshot.request_id,
                                   "session_id": identity.session_id,
                                   "request_fingerprint": grant.request_fingerprint,
                                   "runtime_fingerprint": grant.runtime_fingerprint, "state": "started"})

            def validate(history: list[Event], candidate: Event) -> None:
                if not candidate.event_hash or not history or not history[-1].event_hash:
                    raise ValueError("runtime dispatch requires a chained event store")
                _validate_history(history, grant, identity)
                self._check_live(connection, identity)
                self._check_runtime(snapshot)

            self._store.append_validated(event, validate)
            self._check_live(connection, identity)
            self._check_runtime(snapshot)
            self._check_live(connection, identity)
            return self._adapter.execute(snapshot)

        return self._sessions.run_authenticated(connection, invoke)

    def _check_live(self, connection: ssl.SSLSocket, identity: SessionIdentity) -> None:
        if self._sessions.authenticate(connection) != identity:
            raise ValueError("authenticated dispatch session changed")

    def _check_runtime(self, request: ExecutionRequest) -> None:
        runtime = self._adapter.identity()
        if runtime_fingerprint(runtime) != self._grant.runtime_fingerprint:
            raise ValueError("runtime identity differs from host grant")
        validation = self._adapter.validate(request.profile)
        if (validation.state is not ValidationState.SUPPORTED
                or validation.depth not in (ValidationDepth.PREFLIGHT, ValidationDepth.EXECUTION, ValidationDepth.BENCHMARK)
                or validation.provenance == "simulated"
                or validation.profile_id != request.profile.id or validation.artifact_key != request.profile.artifact.key
                or validation.resources != request.profile.participating_resources
                or validation.strategy != request.profile.strategy
                or canonical_json(validation.options) != canonical_json(request.profile.options)
                or runtime_fingerprint(validation.runtime) != self._grant.runtime_fingerprint
                or execution_fingerprint(request) != self._grant.request_fingerprint):
            raise ValueError("runtime profile admission is unavailable or mismatched")
