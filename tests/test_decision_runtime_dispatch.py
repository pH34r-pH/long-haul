"""Real TLS plus controlled sandbox/runtime doubles; no production authority claim."""
import json

import pytest
from test_decision_isolation import _sandbox
from test_mtls_sessions import connect, paired_sessions

from long_haul.decisions import DecisionLifecycle, RaiseObjectionCommand
from long_haul.decisions.engine import DecisionRecord
from long_haul.decisions.isolated_capture import (
    ContributorProgram,
    capture_isolated_initial,
)
from long_haul.decisions.runtime_dispatch import (
    DecisionRuntimeDispatcher,
    RuntimeDispatchGrant,
    _validate_proposal,
    execution_fingerprint,
    execution_proposal,
    runtime_fingerprint,
)
from long_haul.decisions.transport import (
    DecisionResolutionGrant,
    TransportDecisionCapture,
)
from long_haul.events import EventStore
from long_haul.models import InferenceProfile, ModelArtifact
from long_haul.resource_policy_models import canonical_json
from long_haul.runtime import (
    ExecutionRequest,
    ExecutionResult,
    ProfileValidation,
    RuntimeIdentity,
    ValidationState,
)

pytest_plugins = ["test_mtls_sessions"]


class _Adapter:
    runtime_id = "fixture"

    def __init__(self):
        self.calls = []

    def identity(self):
        return RuntimeIdentity(runtime_id="fixture", version="1")

    def validate(self, profile):
        return ProfileValidation(runtime=self.identity(), profile_id=profile.id, artifact_key=profile.artifact.key,
                                 resources=profile.participating_resources, strategy=profile.strategy,
                                 state=ValidationState.SUPPORTED, rationale="fixture")

    def execute(self, request):
        self.calls.append(request)
        return ExecutionResult(request_id=request.request_id, runtime=self.identity(), success=True, output="ok")


@pytest.fixture
def governed(certificates, tmp_path, monkeypatch):
    server, sessions, client_a, client_b = paired_sessions(certificates)
    a, ca = connect(server, client_a)
    b, cb = connect(server, client_b)
    store = EventStore(tmp_path / "events.jsonl")
    profile = InferenceProfile(id="p", artifact=ModelArtifact(foundation="fixture"), runtime_id="fixture",
                               strategy="resident", participating_resources=["cpu"])
    request = ExecutionRequest(request_id="r", profile=profile, prompt="bounded")
    record = DecisionRecord(id="d", proposal=execution_proposal("consider execution", request),
                            participants={"A", "B"}, authority_scopes={"A": {"runtime"}})
    lifecycle = DecisionLifecycle.create(store, record, actor="A", source="trusted-host")
    def contribute(task, _index):
        assert json.loads(task["proposal"])["request"] == request.model_dump(mode="json")
        return b'{"position":"support"}'
    sandbox, _ = _sandbox(monkeypatch, contribute)
    capture_isolated_initial(lifecycle, (ContributorProgram("A", b"a"), ContributorProgram("B", b"b")), sandbox, actor="A")
    adapter = _Adapter()
    grant = RuntimeDispatchGrant("d", "A", execution_fingerprint(request), runtime_fingerprint(adapter.identity()))
    resolver = TransportDecisionCapture(sessions, lifecycle, resolution_grant=DecisionResolutionGrant(
        "d", "A", "consent", "runtime-execution:" + grant.request_fingerprint))
    dispatcher = DecisionRuntimeDispatcher(store, sessions, adapter, grant)
    yield lifecycle, resolver, dispatcher, request, adapter, a, b
    for sock in (a, ca, b, cb):
        sock.close()


def test_dispatch_requires_resolution_and_live_resolver_and_is_single_use(governed):
    lifecycle, resolver, dispatcher, request, adapter, a, b = governed
    with pytest.raises(ValueError, match="no execution-eligible resolution"):
        dispatcher.execute(a, request)
    assert not adapter.calls
    resolver.resolve(a)
    with pytest.raises(ValueError, match="no runtime dispatch grant"):
        dispatcher.execute(b, request)
    changed = request.model_copy(update={"prompt": "different"})
    with pytest.raises(ValueError, match="does not match"):
        dispatcher.execute(a, changed)
    assert not adapter.calls
    assert dispatcher.execute(a, request).output == "ok"
    assert len(adapter.calls) == 1
    with pytest.raises(ValueError, match="already dispatched"):
        dispatcher.execute(a, request)
    assert len(adapter.calls) == 1
    assert lifecycle.store.events()[-1].source == "decision-runtime-dispatch-v1"


def test_unresolved_objection_prevents_resolution_and_runtime(governed):
    _lifecycle, resolver, dispatcher, request, adapter, a, b = governed
    resolver.raise_objection(b, RaiseObjectionCommand(objection_id="o", category="safety", claim="unsafe",
                              scope="runtime", authority_scope="runtime", resolution_predicate_id="safe"))
    with pytest.raises(ValueError, match="active objection"):
        resolver.resolve(a)
    with pytest.raises(ValueError, match="no execution-eligible resolution"):
        dispatcher.execute(a, request)
    assert not adapter.calls


def test_runtime_admission_mismatch_never_records_start_or_invokes(governed, monkeypatch):
    lifecycle, resolver, dispatcher, request, adapter, a, _b = governed
    resolver.resolve(a)
    original = adapter.validate
    monkeypatch.setattr(adapter, "validate", lambda profile: original(profile).model_copy(update={"provenance": "simulated"}))
    before = lifecycle.store.events()
    with pytest.raises(ValueError, match="profile admission"):
        dispatcher.execute(a, request)
    assert lifecycle.store.events() == before
    assert not adapter.calls


def test_session_expiry_after_start_refuses_execution_and_retry(governed, monkeypatch):
    lifecycle, resolver, dispatcher, request, adapter, a, _b = governed
    resolver.resolve(a)
    sessions = dispatcher._sessions
    authenticate = sessions.authenticate
    calls = []
    def expire(connection):
        calls.append(connection)
        if len(calls) == 3:
            raise ValueError("session expired")
        return authenticate(connection)
    monkeypatch.setattr(sessions, "authenticate", expire)
    with pytest.raises(ValueError, match="session expired"):
        dispatcher.execute(a, request)
    assert lifecycle.store.events()[-1].source == "decision-runtime-dispatch-v1"
    assert not adapter.calls
    monkeypatch.setattr(sessions, "authenticate", authenticate)
    with pytest.raises(ValueError, match="already dispatched"):
        dispatcher.execute(a, request)


def test_untrusted_resolution_source_never_invokes_adapter(governed):
    lifecycle, _resolver, dispatcher, request, adapter, a, _b = governed
    lifecycle.resolve("consent", "runtime-execution:" + execution_fingerprint(request), actor="A", source="untrusted")
    with pytest.raises(ValueError, match="live resolving session"):
        dispatcher.execute(a, request)
    assert not adapter.calls


def test_decision_proposal_binds_full_request_with_exact_json_types(governed):
    lifecycle, _resolver, _dispatcher, request, _adapter, _a, _b = governed
    proposal = json.loads(lifecycle.record.proposal)
    proposal["request"]["prompt"] = "a different action"
    with pytest.raises(ValueError, match="exact runtime request"):
        _validate_proposal(canonical_json(proposal), request)
    proposal["request"] = request.model_dump(mode="json")
    proposal["request"]["allow_unknown_runtime"] = 0
    with pytest.raises(ValueError, match="exact runtime request"):
        _validate_proposal(canonical_json(proposal), request)
