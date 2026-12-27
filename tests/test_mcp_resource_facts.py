"""Authenticated, server-only resource facts. No MCP tool or execution grant."""
import json
from datetime import UTC, datetime, timedelta

import pytest
from test_mcp_gateway import InactiveAdapter
from test_mtls_sessions import connect, paired_sessions
from test_repository_context import admission, reference

from long_haul.mcp import CapabilityGateway, CapabilityReason, CapabilityStatus
from long_haul.mcp.identity import AuthenticatedPrincipal
from long_haul.mcp.resource_facts import RepositoryUsePins, evaluate_repository_use
from long_haul.resource_policy import (
    AuthorityClass,
    PolicyDecisionStatus,
    PolicyDuty,
    PolicyRule,
    PrivacyProfile,
    ResourceAction,
    ResourceLifecycle,
    ResourcePolicyEvaluator,
)
from long_haul.resource_policy_facts import export_resource_facts, verify_resource_facts
from long_haul.resource_policy_models import canonical_json
from long_haul.work.contracts import WorkContract, work_contract_fingerprint
from long_haul.work.repository_models import (
    RepositoryDocument,
    RepositoryIdentity,
    RepositoryWorkExtensionV1,
    content_digest,
)

pytest_plugins = ["test_mtls_sessions"]


@pytest.fixture
def peers(certificates):
    server, sessions, a, b = paired_sessions(certificates)
    sa, ca = connect(server, a)
    sb, cb = connect(server, b)
    try:
        yield sessions, sa, sb
    finally:
        for sock in (sa, ca, sb, cb):
            sock.close()


def example():
    doc = RepositoryDocument(text="private-canary", reference=reference("file", b"private-canary"))
    binding = admission(doc)
    policy = binding.profile
    policy.permissions[0].rule_id = "private-permission"
    request = binding.request.model_copy(update={
        "crew_id": "A", "caller_id": "a", "now": datetime.now(UTC) - timedelta(seconds=1),
    })
    work = RepositoryWorkExtensionV1(
        source=RepositoryIdentity(repository_id=request.repository_id, visibility="public", data_class="public",
                                  commit="a" * 40, tree="b" * 40),
        task=reference("task"), environment=reference("env"), toolchain=reference("tools"),
        context_manifest=reference("context"), public_evaluation=reference("tests"),
    )
    contract = WorkContract(
        contract_id=request.contract_id, mission_id=request.mission_id, objective="private-objective",
        allowed_paths=["src"], forbidden_paths=["src/held"], repository_work=work, budget={"wall_seconds": 15},
        success_predicates=[{"predicate_id": "test", "kind": "test", "description": "unit", "command": ["pytest"]}],
    )
    return contract, request, policy


def reviewed(contract, request, profile, path="src/private-canary"):
    return RepositoryUsePins(
        path=path, content_digest=profile.identity.content_digest, contract_fingerprint=work_contract_fingerprint(contract),
        policy_fingerprint=profile.fingerprint, request_fingerprint=request.fingerprint,
        evaluator_implementation=ResourcePolicyEvaluator.implementation_reference(),
    )


def graph_and_context(mode):
    contract, augment, policy = example()
    derive = augment.model_copy(update={
        "request_id": "private-graph", "action": ResourceAction.DERIVE,
        "purpose": "resource-policy-facts", "audience_id": "private-evaluator",
    })
    if mode == "graph-only":
        policy.permissions.clear()
    policy.permissions.append(PolicyRule(
        rule_id="derive-graph", actions=[derive.action], purposes=[derive.purpose],
        principal_ids=[derive.caller_id], audience_ids=[derive.audience_id],
    ))
    policy.privacy = PrivacyProfile(
        consent_references=["urn:fixture:consent"],
        basis_review={
            "review_reference": "urn:fixture:review",
            "valid_from": derive.now - timedelta(days=1),
            "valid_until": derive.now + timedelta(days=1),
            "withdrawn_at": derive.now + timedelta(milliseconds=1) if mode == "withdrawn" else None,
        },
    )
    return contract, augment, derive, policy


@pytest.mark.parametrize("mode", ["current", "graph-only", "withdrawn"])
def test_graph_and_augmentation_share_policy_but_require_distinct_grants(peers, mode):
    sessions, conn, _ = peers
    contract, augment, derive, policy = graph_and_context(mode)
    graph_pin = reviewed(contract, derive, policy)
    context_pin = reviewed(contract, augment, policy)
    assert graph_pin.fingerprint != context_pin.fingerprint
    raw, original = export_resource_facts(policy, derive, expected_policy_fingerprint=graph_pin.policy_fingerprint)
    assert original.status is PolicyDecisionStatus.ALLOW

    graph = evaluate_repository_use(sessions, conn, graph_pin, contract, derive, policy)
    context = evaluate_repository_use(sessions, conn, context_pin, contract, augment, policy)
    assert graph.session_fingerprint == context.session_fingerprint
    assert graph.contract_fingerprint == context.contract_fingerprint == work_contract_fingerprint(contract)
    assert graph.policy_fingerprint == context.policy_fingerprint == graph_pin.policy_fingerprint
    assert graph.request_fingerprint != context.request_fingerprint
    with pytest.raises(ValueError, match="admitted review"):
        evaluate_repository_use(sessions, conn, graph_pin, contract, augment, policy)

    current = derive.model_copy(update={"now": graph.evaluated_at})
    if mode == "withdrawn":
        assert graph.status is context.status is PolicyDecisionStatus.DENY
        with pytest.raises(ValueError, match="derivation denied: DENY"):
            verify_resource_facts(raw, policy, current, expected_policy_fingerprint=graph_pin.policy_fingerprint)
        return

    proof = verify_resource_facts(raw, policy, current, expected_policy_fingerprint=graph_pin.policy_fingerprint)
    assert proof.status is graph.status is PolicyDecisionStatus.ALLOW
    assert proof.request_fingerprint == graph.request_fingerprint
    assert content_digest(canonical_json(proof.model_dump(mode="json")).encode()) == graph.decision_fingerprint
    assert json.loads(raw)["@graph"][0]["lh:sourceFingerprint"] == context.policy_fingerprint
    expected = PolicyDecisionStatus.ALLOW if mode == "current" else PolicyDecisionStatus.UNKNOWN
    assert context.status is expected


def test_facts_reconstruct_fresh_decision_without_dispatch_or_payload(peers):
    sessions, a, b = peers
    contract, request, profile = example()
    pins = reviewed(contract, request, profile)
    facts = evaluate_repository_use(sessions, a, pins, contract, request, profile)
    assert request.now < facts.evaluated_at <= datetime.now(UTC)
    effective = request.model_copy(update={"now": facts.evaluated_at})
    decision = ResourcePolicyEvaluator().evaluate(profile, effective)
    assert facts.status is PolicyDecisionStatus.ALLOW
    assert facts.action is ResourceAction.AI_AUGMENT
    assert facts.authority_class is AuthorityClass.REPOSITORY_REFERENCE
    assert facts.policy_fingerprint == pins.policy_fingerprint
    assert facts.evaluator_implementation == pins.evaluator_implementation
    assert facts.contract_fingerprint == pins.contract_fingerprint
    assert facts.admission_fingerprint == pins.fingerprint
    assert facts.request_fingerprint == effective.fingerprint != request.fingerprint
    assert facts.decision_fingerprint == content_digest(canonical_json(decision.model_dump(mode="json")).encode())
    assert "private-" not in facts.model_dump_json()
    assert "repository-task" not in facts.model_dump_json()
    assert type(facts).model_validate_json(facts.model_dump_json()).fingerprint == facts.fingerprint

    gateway = CapabilityGateway(InactiveAdapter())
    principal = AuthenticatedPrincipal(issuer="fixture", subject="a", claims={"status": facts.status.value})
    assert not any(row["authorized"] or row["executable"] for row in gateway.inspect(principal=principal))
    result = gateway.invoke("execution.start", principal=principal)
    assert result.status is CapabilityStatus.DENIED and result.reason_code is CapabilityReason.POLICY_UNAVAILABLE
    with pytest.raises(ValueError):
        evaluate_repository_use(sessions, b, pins, contract, request, profile)
    sessions.revoke("a")
    with pytest.raises(ValueError, match="revoked"):
        evaluate_repository_use(sessions, a, pins, contract, request, profile)


@pytest.mark.parametrize("action", [ResourceAction.READ, ResourceAction.DELETE])
def test_only_the_reviewed_session_request_can_establish_absence(peers, action):
    sessions, a, _ = peers
    contract, base, profile = example()
    profile.permissions = [PolicyRule(rule_id="explicit", actions=[action])]
    profile.prohibitions = [PolicyRule(rule_id="public", actions=[action], audience_ids=["public"])]
    request = base.model_copy(update={"action": action, "purpose": None, "audience_id": None})

    def project(candidate, pins):
        return evaluate_repository_use(sessions, a, pins, contract, candidate, profile)

    # Each missing field independently withholds permission. Only trusted review can
    # change the pinned context, and a known public audience still causes conflict.
    approved = request.model_copy(update={"known_absent_context": ("audience_id", "purpose")})
    approved_pins = reviewed(contract, approved, profile)
    for absent in ((), ("purpose",), ("audience_id",)):
        unknown = request.model_copy(update={"known_absent_context": absent})
        pins = reviewed(contract, unknown, profile)
        assert project(unknown, pins).status is PolicyDecisionStatus.UNKNOWN
        with pytest.raises(ValueError):
            project(approved, pins)
        with pytest.raises(ValueError):
            project(unknown, approved_pins)
    assert project(approved, approved_pins).status is PolicyDecisionStatus.ALLOW
    public = request.model_copy(update={"known_absent_context": ("purpose",), "audience_id": "public"})
    assert project(public, reviewed(contract, public, profile)).status is PolicyDecisionStatus.CONFLICT
    assert project(approved, approved_pins).status is PolicyDecisionStatus.ALLOW


@pytest.mark.parametrize("field", ["contract_id", "mission_id", "repository_id", "crew_id", "caller_id", "resource_id"])
def test_individually_reviewed_inputs_must_still_agree(peers, field):
    sessions, a, _ = peers
    contract, request, profile = example()
    request = request.model_copy(update={field: "other"})
    pins = reviewed(contract, request, profile)
    with pytest.raises(ValueError):
        evaluate_repository_use(sessions, a, pins, contract, request, profile)


@pytest.mark.parametrize("path", ["src2/file", "src/held", "src/held/file", "src/../other", "src//file"])
def test_scope_uses_contract_and_repository_path_rules(peers, path):
    sessions, a, _ = peers
    contract, request, profile = example()
    with pytest.raises(ValueError):
        pins = reviewed(contract, request, profile, path)
        evaluate_repository_use(sessions, a, pins, contract, request, profile)


@pytest.mark.parametrize("change", ["contract", "policy", "purpose", "action", "duty", "audience", "content", "evaluator"])
def test_no_substitution_after_review(peers, change):
    sessions, a, _ = peers
    contract, request, profile = example()
    pins = reviewed(contract, request, profile)
    if change == "contract":
        contract.objective = "other"
    elif change == "policy":
        profile.permissions[0].actions.append(ResourceAction.PUBLISH)
    elif change == "content":
        pins = pins.model_copy(update={"content_digest": content_digest(b"other")})
    elif change == "evaluator":
        pins = pins.model_copy(update={"evaluator_implementation": "resource-policy-evaluator-v1:sha256:" + "a" * 64})
    else:
        updates = {"purpose": {"purpose": "other"}, "action": {"action": ResourceAction.SEARCH},
                   "duty": {"fulfilled_duties": ["consent"]}, "audience": {"audience_id": "other"}}
        request = request.model_copy(update=updates[change])
    with pytest.raises(ValueError):
        evaluate_repository_use(sessions, a, pins, contract, request, profile)


@pytest.mark.parametrize("status", list(PolicyDecisionStatus))
def test_preserves_resource_decision_status(peers, status):
    sessions, a, _ = peers
    contract, request, profile = example()
    if status in (PolicyDecisionStatus.CONFLICT, PolicyDecisionStatus.DENY):
        profile.prohibitions = [PolicyRule(rule_id="block", actions=[request.action])]
        if status is PolicyDecisionStatus.DENY:
            profile.permissions = []
    elif status is PolicyDecisionStatus.REQUIRE_CONSENT:
        profile.permissions[0].duties = [PolicyDuty(
            duty_id="consent", action="obtain", description="private-duty", requires_consent=True,
        )]
    elif status is PolicyDecisionStatus.REQUIRE_REVIEW:
        profile.lifecycle = ResourceLifecycle.STALE
    elif status is not PolicyDecisionStatus.ALLOW:
        profile.lifecycle = ResourceLifecycle[status.name]
    pins = reviewed(contract, request, profile)
    assert evaluate_repository_use(sessions, a, pins, contract, request, profile).status is status


@pytest.mark.parametrize("field, status", [
    ("withdrawn_at", PolicyDecisionStatus.DENY), ("valid_until", PolicyDecisionStatus.EXPIRED),
])
def test_session_rechecks_reviewed_basis_at_invocation(peers, field, status):
    sessions, a, _ = peers
    contract, request, profile = example()
    review = {
        "review_reference": "urn:private:review",
        "valid_from": request.now,
        "valid_until": request.now + timedelta(days=1),
    }
    review[field] = request.now + timedelta(milliseconds=1)
    profile.privacy = PrivacyProfile(consent_references=["urn:private:consent"], basis_review=review)
    assert ResourcePolicyEvaluator().evaluate(profile, request).status is PolicyDecisionStatus.ALLOW
    facts = evaluate_repository_use(sessions, a, reviewed(contract, request, profile), contract, request, profile)
    assert facts.status is status
    assert "urn:private:" not in facts.model_dump_json()


def test_no_backdating_future_review_or_content_asserted_authority(peers):
    sessions, a, _ = peers
    contract, request, profile = example()
    profile.permissions[0].valid_until = request.now + timedelta(milliseconds=1)
    assert ResourcePolicyEvaluator().evaluate(profile, request).status is PolicyDecisionStatus.ALLOW
    pins = reviewed(contract, request, profile)
    assert evaluate_repository_use(sessions, a, pins, contract, request, profile).status is not PolicyDecisionStatus.ALLOW
    profile.authority_class = AuthorityClass.AUTHORITATIVE_CONTROL
    with pytest.raises(ValueError):
        evaluate_repository_use(sessions, a, reviewed(contract, request, profile), contract, request, profile)
    profile.authority_class = AuthorityClass.REPOSITORY_REFERENCE
    request.now = datetime.now(UTC) + timedelta(days=1)
    with pytest.raises(ValueError):
        evaluate_repository_use(sessions, a, reviewed(contract, request, profile), contract, request, profile)


@pytest.mark.parametrize("change", [
    {"request_id": "other"}, {"resource_id": "other"}, {"policy_id": "other"},
    {"request_fingerprint": "other"}, {"evaluated_at": datetime(2000, 1, 1, tzinfo=UTC)},
    {"policy_fingerprint": "other"}, {"evaluator_implementation": None},
])
def test_missing_or_unrelated_decision_provenance_is_rejected(peers, monkeypatch, change):
    sessions, a, _ = peers
    contract, request, profile = example()
    pins = reviewed(contract, request, profile)
    original = ResourcePolicyEvaluator.evaluate

    def unrelated(self, record, use):
        return original(self, record, use).model_copy(update=change)

    monkeypatch.setattr(ResourcePolicyEvaluator, "evaluate", unrelated)
    with pytest.raises(ValueError, match="current use"):
        evaluate_repository_use(sessions, a, pins, contract, request, profile)
