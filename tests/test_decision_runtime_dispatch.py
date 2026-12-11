"""Real TLS plus controlled sandbox/runtime doubles; no production authority claim."""
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_decision_isolation import _sandbox
from test_mtls_sessions import connect, contexts, fingerprint, paired_sessions
from test_repository_attempt import (
    PROGRAM,
    PUBLIC_ONLY,
    ArithmeticFixture,
    _fixture_candidate,
    _frozen_task,
    _select_context,
)

from long_haul.decisions import (
    DecisionLifecycle,
    RaiseObjectionCommand,
    materialize_decision,
)
from long_haul.decisions.engine import DecisionRecord
from long_haul.decisions.isolated_capture import (
    ContributorProgram,
    capture_isolated_initial,
)
from long_haul.decisions.repository_evidence import (
    RepositoryEvidenceBinding,
    RepositoryResolutionGrant,
)
from long_haul.decisions.runtime_dispatch import (
    DecisionRuntimeDispatcher,
    RuntimeDispatchGrant,
    _validate_not_dispatched,
    _validate_proposal,
    execution_fingerprint,
    execution_proposal,
    plan_fingerprint,
    read_dispatch_observation,
    runtime_fingerprint,
)
from long_haul.decisions.transport import (
    DecisionResolutionGrant,
    TransportDecisionCapture,
)
from long_haul.ephemeral import ResourceLease
from long_haul.events import EventStore
from long_haul.mcp.mtls_sessions import SessionIdentity
from long_haul.models import (
    ExecutionMode,
    ExecutionPlan,
    InferenceProfile,
    ModelArtifact,
    Resource,
    Vessel,
)
from long_haul.resource_policy_models import canonical_json
from long_haul.runtime import (
    ExecutionRequest,
    ExecutionResult,
    ProfileValidation,
    RuntimeIdentity,
    ValidationState,
)
from long_haul.scheduler import CandidateResult, MissionRequirements, Scheduler
from long_haul.scheduler.dispatch import PlanAdmission, dispatch_selected
from long_haul.work.contracts import EvidenceState, WorkDisposition
from long_haul.work.repository_evaluator import RepositoryEvaluationRunner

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


def _selection(request, adapter, crew=()):
    vessel = Vessel(id="v", name="v", class_name="station", resources=[Resource(id="cpu", kind="cpu")])
    scheduler = Scheduler([vessel], validations=[adapter.validate(request.profile)], current_runtimes=[adapter.identity()])
    mission = MissionRequirements(id="m", allow_modes={ExecutionMode.LOCAL}, crew=crew)
    return scheduler, mission, scheduler.select(mission, [request.profile]), vessel


@pytest.fixture
def governed(certificates, tmp_path, monkeypatch, request):
    server, sessions, client_a, client_b = paired_sessions(certificates)
    a, ca = connect(server, client_a)
    b, cb = connect(server, client_b)
    store = EventStore(tmp_path / "events.jsonl")
    profile = InferenceProfile(id="p", artifact=ModelArtifact(foundation="fixture"), runtime_id="fixture",
                               strategy="resident", participating_resources=["cpu"])
    work_request = ExecutionRequest(request_id="r", profile=profile, prompt="bounded")
    adapter = _Adapter()
    plan = (_selection(work_request, adapter, ("A", "B"))[2].plan
            if getattr(request, "param", None) == "plan" else None)
    record = DecisionRecord(id="d", proposal=execution_proposal("consider execution", work_request, plan=plan),
                            participants={"A", "B"}, authority_scopes={"A": {"runtime"}})
    lifecycle = DecisionLifecycle.create(store, record, actor="A", source="trusted-host")
    def contribute(task, _index):
        assert json.loads(task["proposal"])["request"] == work_request.model_dump(mode="json")
        if getattr(request, "param", False) is True and task["participant"] == "B":
            return json.dumps({"position": "block", "category": "factual", "rationale": "requires check",
                               "objection_id": "o", "authority_scope": "runtime", "applicability_scope": "runtime",
                               "applicability_revision": 1}).encode()
        return b'{"position":"support"}'
    sandbox, _ = _sandbox(monkeypatch, contribute)
    capture_isolated_initial(lifecycle, (ContributorProgram("A", b"a"), ContributorProgram("B", b"b")), sandbox, actor="A")
    grant = RuntimeDispatchGrant("d", "A", execution_fingerprint(work_request), runtime_fingerprint(adapter.identity()),
                                 plan_fingerprint(plan) if plan else None)
    resolver = TransportDecisionCapture(sessions, lifecycle, resolution_grant=DecisionResolutionGrant(
        "d", "A", "consent", "runtime-execution:" + grant.request_fingerprint))
    dispatcher = DecisionRuntimeDispatcher(store, sessions, adapter, grant)
    yield lifecycle, resolver, dispatcher, work_request, adapter, a, b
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
    result = dispatcher.execute(a, request)
    assert result.output == "ok"
    assert len(adapter.calls) == 1
    with pytest.raises(ValueError, match="already dispatched"):
        dispatcher.execute(a, request)
    assert len(adapter.calls) == 1
    start, completion = lifecycle.store.events()[-2:]
    assert start.source == "decision-runtime-dispatch-v1"
    assert completion.source == "decision-runtime-result-v1"
    assert completion.payload["start_event_id"] == start.id
    assert completion.payload["state"] == "succeeded"
    assert "ok" not in json.dumps(completion.payload)
    observation = read_dispatch_observation(lifecycle.store.events(), "d")
    assert observation.state == "succeeded"
    assert observation.result_fingerprint == completion.payload["result_fingerprint"]
    assert read_dispatch_observation([*lifecycle.store.events(), completion], "d") == observation
    forged = completion.model_copy(deep=True)
    forged.payload["start_event_id"] = "wrong"
    with pytest.raises(ValueError, match="does not match"):
        read_dispatch_observation([*lifecycle.store.events()[:-1], forged], "d")
    with pytest.raises(ValueError, match="conflicting dispatch event"):
        read_dispatch_observation([*lifecycle.store.events(), forged], "d")
    other_decision = completion.model_copy(deep=True)
    other_decision.payload["decision_id"] = "other"
    with pytest.raises(ValueError, match="conflicting dispatch event"):
        read_dispatch_observation([*lifecycle.store.events(), other_decision], "d")
    different_grant = replace(dispatcher._grant, decision_id="other", request_fingerprint="sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="already dispatched"):
        _validate_not_dispatched(lifecycle.store.events(), different_grant, request.request_id)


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
    assert read_dispatch_observation(lifecycle.store.events(), "d").state == "started"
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


@pytest.mark.parametrize("mode", ["failed", "invalid", "exception"])
def test_dispatch_records_redacted_non_success_without_retry(governed, monkeypatch, mode):
    lifecycle, resolver, dispatcher, request, adapter, a, _b = governed
    resolver.resolve(a)
    def execute(snapshot):
        if mode == "exception":
            raise RuntimeError("private adapter error")
        return ExecutionResult(request_id="wrong" if mode == "invalid" else snapshot.request_id,
                               runtime=adapter.identity(), success=False, error_detail="private diagnostic")
    monkeypatch.setattr(adapter, "execute", execute)
    if mode == "failed":
        assert not dispatcher.execute(a, request).success
    else:
        with pytest.raises(RuntimeError if mode == "exception" else ValueError):
            dispatcher.execute(a, request)
    start, terminal = lifecycle.store.events()[-2:]
    assert terminal.payload["start_event_id"] == start.id
    assert terminal.payload["state"] == ("unknown" if mode == "exception" else mode)
    assert read_dispatch_observation(lifecycle.store.events(), "d").state == terminal.payload["state"]
    assert "private" not in json.dumps(terminal.payload)
    assert bool(terminal.payload["result_fingerprint"]) is (mode == "failed")
    with pytest.raises(ValueError, match="already dispatched"):
        dispatcher.execute(a, request)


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


@pytest.mark.parametrize("governed", ["plan"], indirect=True)
def test_selected_crew_plan_requires_exact_decision_and_executes_once(governed):
    lifecycle, resolver, dispatcher, request, adapter, a, _b = governed
    plan = ExecutionPlan.model_validate(json.loads(lifecycle.record.proposal)["plan"])
    scheduler, mission, candidate, _vessel = _selection(request, adapter, ("A", "B"))
    assert candidate.plan == plan
    kwargs = {"admission": PlanAdmission(scheduler, mission, request.profile)}
    with pytest.raises(ValueError, match="requires its exact"):
        dispatch_selected(candidate, adapter, request, **kwargs)
    with pytest.raises(ValueError, match="selected-plan dispatch seam"):
        dispatcher.execute(a, request)
    with pytest.raises(ValueError, match="no execution-eligible resolution"):
        dispatch_selected(candidate, adapter, request, **kwargs, governed=dispatcher, connection=a)
    stripped = CandidateResult(plan=plan.model_copy(update={"crew": []}), eligible=True, reasons=[])
    with pytest.raises(ValueError, match="scheduler admission"):
        dispatch_selected(stripped, adapter, request, **kwargs)
    resolver.resolve(a)
    changed = CandidateResult(plan=plan.model_copy(update={"plan_id": "other"}), eligible=True, reasons=[])
    with pytest.raises(ValueError, match="requires its exact"):
        dispatch_selected(changed, adapter, request, **kwargs, governed=dispatcher, connection=a)
    assert not adapter.calls
    assert dispatch_selected(candidate, adapter, request, **kwargs, governed=dispatcher, connection=a).success
    with pytest.raises(ValueError, match="already dispatched"):
        dispatch_selected(candidate, adapter, request, **kwargs, governed=dispatcher, connection=a)


def test_selected_noncrew_plan_is_explicit_and_rejects_mismatches(governed):
    _lifecycle, _resolver, dispatcher, request, adapter, a, _b = governed
    scheduler, mission, candidate, _vessel = _selection(request, adapter)
    plan = candidate.plan
    kwargs = {"admission": PlanAdmission(scheduler, mission, request.profile)}
    with pytest.raises(ValueError, match="non-crew plan"):
        dispatch_selected(candidate, adapter, request, **kwargs, governed=dispatcher, connection=a)
    with pytest.raises(ValueError, match="ineligible"):
        dispatch_selected(CandidateResult(plan=plan, eligible=False, reasons=[]), adapter, request, **kwargs)
    substituted = request.model_copy(update={"profile": request.profile.model_copy(update={"options": {"other": True}})})
    with pytest.raises(ValueError, match="does not match"):
        dispatch_selected(candidate, adapter, substituted, **kwargs)
    denied = MissionRequirements(id="m", allow_modes={ExecutionMode.LOCAL}, safety_ok=False)
    with pytest.raises(ValueError, match="scheduler admission"):
        dispatch_selected(candidate, adapter, request, admission=PlanAdmission(scheduler, denied, request.profile))
    assert dispatch_selected(candidate, adapter, request, **kwargs).success


def test_selected_plan_is_rechecked_against_current_runtime_and_lease(governed, monkeypatch):
    _lifecycle, _resolver, _dispatcher, request, adapter, _a, _b = governed
    now = datetime.now(UTC)
    lease = ResourceLease(id="l", acquired_at=now - timedelta(minutes=3), expires_at=now - timedelta(minutes=1))
    vessel = Vessel(id="v", name="v", class_name="station", lifecycle="ephemeral", lease=lease,
                    resources=[Resource(id="cpu", kind="cpu")])
    scheduler = Scheduler([vessel], validations=[adapter.validate(request.profile)], current_runtimes=[adapter.identity()],
                          now=now - timedelta(minutes=2))
    mission = MissionRequirements(id="m", allow_modes={ExecutionMode.LOCAL})
    candidate = scheduler.select(mission, [request.profile])
    with pytest.raises(ValueError, match="scheduler admission"):
        dispatch_selected(candidate, adapter, request, admission=PlanAdmission(scheduler, mission, request.profile))
    scheduler, mission, candidate, _vessel = _selection(request, adapter)
    monkeypatch.setattr(adapter, "identity", lambda: RuntimeIdentity(runtime_id="fixture", version="changed"))
    with pytest.raises(ValueError, match="scheduler admission"):
        dispatch_selected(candidate, adapter, request, admission=PlanAdmission(scheduler, mission, request.profile))
    assert not adapter.calls


def test_dispatch_reloads_inventory_and_rejects_disappeared_placement(governed):
    _lifecycle, _resolver, _dispatcher, request, adapter, _a, _b = governed
    scheduler, mission, candidate, _vessel = _selection(request, adapter)
    admission = PlanAdmission(scheduler, mission, request.profile, refresh_inventory=lambda: ([], []))
    with pytest.raises(ValueError, match="scheduler admission"):
        dispatch_selected(candidate, adapter, request, admission=admission)
    assert not adapter.calls


@pytest.mark.parametrize("governed", ["plan"], indirect=True)
@pytest.mark.parametrize("fail_on_check", [1, 2])
def test_crew_lease_loss_during_commit_never_invokes_adapter(governed, monkeypatch, fail_on_check):
    lifecycle, resolver, dispatcher, request, adapter, a, _b = governed
    scheduler, mission, candidate, vessel = _selection(request, adapter, ("A", "B"))
    resolver.resolve(a)
    original = dispatcher._check_runtime
    calls = []
    def expire_during_admission(snapshot):
        original(snapshot)
        calls.append(1)
        if len(calls) == fail_on_check:
            now = datetime.now(UTC)
            lease = ResourceLease(id="lost", acquired_at=now - timedelta(minutes=2), expires_at=now - timedelta(minutes=1))
            scheduler.vessels[0] = vessel.model_copy(update={"lifecycle": "ephemeral", "lease": lease})
    monkeypatch.setattr(dispatcher, "_check_runtime", expire_during_admission)
    before = len(lifecycle.store.events())
    with pytest.raises(ValueError, match="scheduler admission"):
        dispatch_selected(candidate, adapter, request, admission=PlanAdmission(scheduler, mission, request.profile),
                          governed=dispatcher, connection=a)
    assert not adapter.calls
    assert len(lifecycle.store.events()) == before + int(fail_on_check == 2)
    if fail_on_check == 2:
        assert lifecycle.store.events()[-1].source == "decision-runtime-dispatch-v1"
        scheduler.vessels[0] = vessel
        with pytest.raises(ValueError, match="already dispatched"):
            dispatch_selected(candidate, adapter, request, admission=PlanAdmission(scheduler, mission, request.profile),
                              governed=dispatcher, connection=a)


@pytest.mark.parametrize("governed", ["plan"], indirect=True)
def test_reference_runner_routes_crew_plan_through_decision_gate(governed, tmp_path, monkeypatch):
    from long_haul import reference

    lifecycle, resolver, dispatcher, request, adapter, a, _b = governed
    plan = ExecutionPlan.model_validate(json.loads(lifecycle.record.proposal)["plan"])
    _scheduler, mission, candidate, vessel = _selection(request, adapter, ("A", "B"))
    assert candidate.plan == plan
    options = reference._Options("unused", "unused", str(tmp_path / "reference"), 10, "v", "v", None)
    monkeypatch.setattr(reference, "_discover", lambda _options: vessel)
    runner = reference._ReferenceRun(options)
    runner.adapter, runner.profile = adapter, request.profile
    runner.vessel, runner.validation = vessel, adapter.validate(request.profile)
    store = SimpleNamespace(query=lambda _profile: [])
    with pytest.raises(ValueError, match="requires its exact"):
        runner.scheduled(store, request=request, mission=mission)
    assert not adapter.calls
    resolver.resolve(a)
    assert runner.scheduled(store, request=request, governed=dispatcher, connection=a, mission=mission)
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("governed", [True], indirect=True)
def test_initial_block_survives_replacement_and_resolves_with_evidence(governed, certificates, monkeypatch):
    lifecycle, resolver, dispatcher, request, adapter, a, b = governed
    with pytest.raises(ValueError, match="absent from decision history"):
        resolver.resolve(a)
    resolver.raise_objection(b, RaiseObjectionCommand(objection_id="o", category="factual", claim="requires check",
                              scope="runtime", authority_scope="runtime", resolution_predicate_id="verified"))
    prefix = lifecycle.store.read_replay(strict=True)
    with pytest.raises(ValueError, match="active objection"):
        resolver.resolve(a)
    with pytest.raises(ValueError, match="no execution-eligible resolution"):
        dispatcher.execute(a, request)
    assert not adapter.calls
    sessions = dispatcher._sessions
    _, replacement_client = contexts(certificates, "next")
    now = datetime.now(UTC)
    sessions.activate(SessionIdentity("B", "replacement", "new-embodiment", now + timedelta(minutes=5)),
                      fingerprint(certificates, "next"), now - timedelta(seconds=1), replaces="b")
    replacement, peer = connect(sessions._context, replacement_client)
    try:
        assert sessions.authenticate(replacement).crew_id == "B"
        contract = SimpleNamespace(success_predicates=[SimpleNamespace(predicate_id="verified")])
        binding = RepositoryEvidenceBinding(contract, None, None, None, "result-pin", "packet-pin")
        grant = RepositoryResolutionGrant("d", "o", "A", "runtime", "verified", binding)
        evidence = TransportDecisionCapture(sessions, lifecycle, repository_grant=grant)
        outcome = SimpleNamespace(disposition=WorkDisposition.ACCEPTED,
                                  evidence=[SimpleNamespace(predicate_id="verified", state=EvidenceState.PASS)])
        monkeypatch.setattr("long_haul.decisions.repository_evidence.readback_repository_attempt", lambda *a, **k: outcome)
        evidence.assess_repository_objection(a, 1)
        resolver.resolve(a)
        assert dispatcher.execute(a, request).success
        suffix = lifecycle.store.read_since(prefix.checkpoint)
        replayed = materialize_decision([*prefix.events, *suffix.events], "d")
        assert replayed == lifecycle.record
        assert replayed.resolved_objection_ids == ("o",)
        assert next(p for p in replayed.initial_positions if p.participant == "B").position.value == "block"
    finally:
        replacement.close()
        peer.close()


@pytest.mark.skipif(os.name == "nt", reason="repository freeze requires the Linux Git and file boundary")
@pytest.mark.parametrize("governed", [True], indirect=True)
@pytest.mark.parametrize("candidate,accepted", [(PROGRAM, True), (PUBLIC_ONLY, False)])
def test_isolated_block_requires_independently_pinned_repository_evidence(governed, tmp_path, monkeypatch,
                                                                         candidate, accepted):
    lifecycle, resolver, dispatcher, request, adapter, a, b = governed
    resolver.raise_objection(b, RaiseObjectionCommand(objection_id="o", category="factual", claim="requires check",
                              scope="runtime", authority_scope="runtime", resolution_predicate_id="public"))
    root, work, profile = _frozen_task(tmp_path, monkeypatch)
    session = _select_context(root, work)
    snapshot, result, _events = _fixture_candidate(tmp_path, root, work, session, candidate)
    evaluator = RepositoryEvaluationRunner(ArithmeticFixture(profile.environment))
    packet, evaluation = evaluator.evaluate(work, snapshot, profile, attempt_id=result.attempt.attempt_id,
                                            packet_id="governed-fixture")
    assert (evaluation.disposition == WorkDisposition.ACCEPTED) is accepted
    binding = RepositoryEvidenceBinding(work, profile, result, packet, result.fingerprint, packet.fingerprint)
    grant = RepositoryResolutionGrant("d", "o", "A", "runtime", "public", binding)
    invalid = replace(grant, evidence=replace(binding, expected_packet_fingerprint="0" * 64))
    sessions = dispatcher._sessions
    before = lifecycle.store.events()
    with pytest.raises(ValueError, match="retained evidence pins"):
        TransportDecisionCapture(sessions, lifecycle, repository_grant=invalid).assess_repository_objection(a, 1)
    assert lifecycle.store.events() == before
    assessment = TransportDecisionCapture(sessions, lifecycle, repository_grant=grant)
    if not accepted:
        with pytest.raises(ValueError, match="not accepted"):
            assessment.assess_repository_objection(a, 1)
        with pytest.raises(ValueError, match="active objection"):
            resolver.resolve(a)
        with pytest.raises(ValueError, match="no execution-eligible resolution"):
            dispatcher.execute(a, request)
        assert not adapter.calls
        return
    assessment.assess_repository_objection(a, 1)
    resolver.resolve(a)
    assert dispatcher.execute(a, request).success
    assert lifecycle.record.resolved_objection_ids == ("o",)
    assert next(p for p in lifecycle.record.initial_positions if p.participant == "B").position.value == "block"


def test_exploration_selection_dispatches_with_current_admission(tmp_path):
    from long_haul.scheduler import ExplorationPolicy, select_with_exploration

    profile = InferenceProfile(id="p", artifact=ModelArtifact(foundation="fixture"), runtime_id="fixture",
                               strategy="resident", participating_resources=["cpu"])
    request = ExecutionRequest(request_id="r", profile=profile, prompt="bounded")
    adapter = _Adapter()
    scheduler, mission, _, _ = _selection(request, adapter)
    selected = select_with_exploration(scheduler, mission, [profile], store=EventStore(tmp_path / "events"),
                                       policy=ExplorationPolicy("c", 1, 1, 1), decision_id="one")
    assert dispatch_selected(selected.candidate, adapter, request,
                             admission=PlanAdmission(scheduler, mission, profile)).success
    scheduler.validations.clear()
    with pytest.raises(ValueError, match="scheduler admission"):
        dispatch_selected(selected.candidate, adapter, request, admission=PlanAdmission(scheduler, mission, profile))
