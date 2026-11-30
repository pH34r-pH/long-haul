"""Trusted-host, decision-bound invocation of an existing runtime adapter.

This is not a general capability gateway. The host must protect its session
registry, grant, adapter and event store from workers and untrusted writers.
"""
from __future__ import annotations

import json
import re
import ssl
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from ..events.store import Event, EventStore
from ..mcp.mtls_sessions import MutualTLSSessions, SessionIdentity
from ..models import ExecutionPlan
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
_RESULT_SOURCE = "decision-runtime-result-v1"


@dataclass(frozen=True)
class RuntimeDispatchGrant:
    """Host-admitted exact action; never construct from contributor input."""
    decision_id: str
    resolver_crew_id: str
    request_fingerprint: str
    runtime_fingerprint: str
    plan_fingerprint: str | None = None


@dataclass(frozen=True)
class DispatchObservation:
    decision_id: str
    request_id: str
    request_fingerprint: str
    start_event_id: str
    state: Literal["started", "succeeded", "failed", "unknown", "invalid"]
    result_fingerprint: str | None = None


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def read_dispatch_observation(events: Sequence[Event], decision_id: str) -> DispatchObservation | None:
    """Rebuild the one-shot dispatch status; started/unknown do not permit retries."""
    seen: dict[str, str] = {}
    start: Event | None = None
    terminal: Event | None = None
    for event in events:
        serialized = event.model_dump_json()
        previous = seen.get(event.id)
        if previous is not None:
            if previous != serialized:
                raise ValueError("conflicting dispatch event identity")
            continue
        seen[event.id] = serialized
        if (event.event_type != "request" or event.source not in (_SOURCE, _RESULT_SOURCE)
                or event.payload.get("decision_id") != decision_id):
            continue
        if event.source == _SOURCE:
            if start is not None or terminal is not None:
                raise ValueError("multiple dispatch starts for decision")
            start = event
        else:
            if start is None or terminal is not None:
                raise ValueError("dispatch outcome lacks one preceding start")
            terminal = event
    if start is None:
        return None
    return _dispatch_observation(decision_id, start, terminal)


def _dispatch_observation(decision_id: str, start: Event, terminal: Event | None) -> DispatchObservation:
    payload = start.payload
    _validate_dispatch_start(start)
    state, result = "started", None
    if terminal is not None:
        state, result = terminal.payload.get("state"), terminal.payload.get("result_fingerprint")
        valid_state = state in ("succeeded", "failed", "unknown", "invalid")
        valid_result = _digest(result) if state in ("succeeded", "failed") else result is None
        if (not valid_state or not valid_result or terminal.actor != start.actor
                or terminal.payload.get("start_event_id") != start.id
                or terminal.payload.get("request_id") != payload["request_id"]
                or terminal.payload.get("request_fingerprint") != payload["request_fingerprint"]):
            raise ValueError("dispatch outcome does not match its start")
    return DispatchObservation(decision_id, payload["request_id"], payload["request_fingerprint"], start.id, state, result)


def _validate_dispatch_start(start: Event) -> None:
    payload = start.payload
    if (not start.actor or not isinstance(payload.get("request_id"), str) or not payload["request_id"].strip()
            or len(payload["request_id"]) > 256
            or not isinstance(payload.get("session_id"), str) or not payload["session_id"].strip()
            or payload.get("state") != "started" or not _digest(payload.get("request_fingerprint"))
            or not _digest(payload.get("runtime_fingerprint"))):
        raise ValueError("invalid dispatch start record")


def execution_fingerprint(request: ExecutionRequest) -> str:
    return content_digest(canonical_json(request.model_dump(mode="json")).encode())


def runtime_fingerprint(runtime: RuntimeIdentity) -> str:
    return content_digest(canonical_json(runtime.model_dump(mode="json")).encode())


def plan_fingerprint(plan: ExecutionPlan) -> str:
    return content_digest(canonical_json(plan.model_dump(mode="json")).encode())


def execution_proposal(task: str, request: ExecutionRequest, *, plan: ExecutionPlan | None = None) -> str:
    """Freeze the complete request into the participant-visible decision task.

    The trusted host must admit the request for disclosure to contributors and
    event storage before creating the decision.
    """
    if not task.strip():
        raise ValueError("execution proposal needs a nonempty task")
    data = {"schema": "runtime-decision-v1", "task": task, "request": request.model_dump(mode="json")}
    if plan is not None:
        data.update(schema="runtime-plan-decision-v1", plan=plan.model_dump(mode="json"))
    return canonical_json(data)


def _validate_proposal(proposal: str, request: ExecutionRequest, expected_plan: str | None = None) -> ExecutionPlan | None:
    try:
        data = json.loads(proposal)
        keys = {"schema", "task", "request"} | ({"plan"} if expected_plan is not None else set())
        schema = "runtime-plan-decision-v1" if expected_plan is not None else "runtime-decision-v1"
        if (not isinstance(data, dict) or set(data) != keys
                or data["schema"] != schema or not isinstance(data["task"], str)
                or not data["task"].strip()
                or canonical_json(data["request"]) != canonical_json(request.model_dump(mode="json"))
                or canonical_json(data) != proposal):
            raise ValueError("proposal mismatch")
        if expected_plan is not None:
            plan = ExecutionPlan.model_validate(data["plan"])
            if (canonical_json(plan.model_dump(mode="json")) != canonical_json(data["plan"])
                    or plan_fingerprint(plan) != expected_plan):
                raise ValueError("plan mismatch")
            return plan
        return None
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("decision proposal does not bind the exact runtime request") from exc


def _validate_history(history: list[Event], grant: RuntimeDispatchGrant, identity: SessionIdentity,
                      request: ExecutionRequest) -> None:
    record = materialize_decision(history, grant.decision_id)
    plan = _validate_proposal(record.proposal, request, grant.plan_fingerprint)
    if plan is not None and (not plan.crew or len(set(plan.crew)) != len(plan.crew)
                             or set(plan.crew) != record.participants):
        raise ValueError("decision participants do not match the admitted plan crew")
    if record.resolution not in ("consensus", "consent", "scoped_authority"):
        raise ValueError("decision has no execution-eligible resolution")
    if record.action != "runtime-execution:" + grant.request_fingerprint:
        raise ValueError("resolved action does not match the admitted request")
    if materialize_objections(history, record).blocking_for_decision():
        raise ValueError("active objection prevents runtime execution")
    _validate_capture_and_resolver(history, grant, identity)
    _validate_not_dispatched(history, grant, request.request_id)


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


def _validate_not_dispatched(history: list[Event], grant: RuntimeDispatchGrant, request_id: str) -> None:
    for event in history:
        if (event.event_type == "request" and event.source == _SOURCE
                and (event.payload.get("decision_id") == grant.decision_id
                     or event.payload.get("request_id") == request_id
                     or event.payload.get("request_fingerprint") == grant.request_fingerprint)):
            raise ValueError("decision or request was already dispatched")


class DecisionRuntimeDispatcher:
    """Host-owned one-shot runtime invocation, guarded by current replay."""

    def __init__(self, store: EventStore, sessions: MutualTLSSessions, adapter: RuntimeAdapter,
                 grant: RuntimeDispatchGrant) -> None:
        self._store, self._sessions, self._adapter, self._grant = store, sessions, adapter, grant

    def execute(self, connection: ssl.SSLSocket, request: ExecutionRequest) -> ExecutionResult:
        if self._grant.plan_fingerprint is not None:
            raise ValueError("plan-bound grant requires the selected-plan dispatch seam")
        return self._execute(connection, request)

    def _execute_selected(self, connection: ssl.SSLSocket, request: ExecutionRequest,
                          plan: ExecutionPlan, admission: object) -> ExecutionResult:
        from ..scheduler.dispatch import PlanAdmission, _check_admission

        selected = ExecutionPlan.model_validate(plan.model_dump(mode="json"))
        if (type(admission) is not PlanAdmission or self._grant.plan_fingerprint is None
                or plan_fingerprint(selected) != self._grant.plan_fingerprint):
            raise ValueError("selected plan differs from the runtime grant")

        def recheck() -> None:
            if plan_fingerprint(selected) != self._grant.plan_fingerprint:
                raise ValueError("selected plan changed before execution")
            _check_admission(admission, self._adapter, selected, request)

        return self._execute(connection, request, preflight=recheck)

    def _execute(self, connection: ssl.SSLSocket, request: ExecutionRequest,
                 preflight: Callable[[], None] | None = None) -> ExecutionResult:
        snapshot = ExecutionRequest.model_validate(request.model_dump(mode="json"))
        grant = self._grant
        if (not snapshot.request_id.strip() or len(snapshot.request_id) > 256 or snapshot.allow_unknown_runtime
                or execution_fingerprint(snapshot) != grant.request_fingerprint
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
                _validate_history(history, grant, identity, snapshot)
                self._check_live(connection, identity)
                self._check_runtime(snapshot)
                if preflight is not None:
                    preflight()

            start = self._store.append_validated(event, validate)
            self._check_live(connection, identity)
            self._check_runtime(snapshot)
            if preflight is not None:
                preflight()
            self._check_live(connection, identity)
            return self._invoke_and_record(snapshot, start, identity)

        return self._sessions.run_authenticated(connection, invoke)

    def _invoke_and_record(self, request: ExecutionRequest, start: Event, identity: SessionIdentity) -> ExecutionResult:
        try:
            raw = self._adapter.execute(request)
        except Exception:
            self._record_result(start, identity, "unknown", None)
            raise
        try:
            result = ExecutionResult.model_validate(raw.model_dump(mode="json"))
            if (result.request_id != request.request_id or runtime_fingerprint(result.runtime) != self._grant.runtime_fingerprint
                    or result.success and result.output is None):
                raise ValueError("runtime result identity or success is inconsistent")
            fingerprint = content_digest(canonical_json(result.model_dump(mode="json")).encode())
        except (AttributeError, TypeError, ValueError, RecursionError) as exc:
            self._record_result(start, identity, "invalid", None)
            raise ValueError("runtime result cannot be verified") from exc
        self._record_result(start, identity, "succeeded" if result.success else "failed", fingerprint)
        return result

    def _record_result(self, start: Event, identity: SessionIdentity,
                       state: Literal["succeeded", "failed", "unknown", "invalid"], fingerprint: str | None) -> None:
        event = Event(event_type="request", actor=identity.crew_id, source=_RESULT_SOURCE,
                      payload={"decision_id": self._grant.decision_id, "request_id": start.payload["request_id"],
                               "request_fingerprint": self._grant.request_fingerprint, "start_event_id": start.id,
                               "state": state, "result_fingerprint": fingerprint})

        def validate(history: list[Event], candidate: Event) -> None:
            starts = [item for item in history if item.id == start.id and item.source == _SOURCE]
            if (len(starts) != 1 or starts[0] != start or not candidate.event_hash
                    or any(item.source == _RESULT_SOURCE and item.payload.get("start_event_id") == start.id for item in history)):
                raise ValueError("runtime result does not match one uncompleted start")

        self._store.append_validated(event, validate)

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
