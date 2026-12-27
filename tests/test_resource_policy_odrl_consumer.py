"""One synthetic native ODRL consumer; this is not a general policy engine."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from long_haul.resource_policy import (
    PolicyDecisionStatus,
    PolicyDuty,
    PolicyRule,
    PrivacyProfile,
    ResourceAction,
    ResourceIdentity,
    ResourceLifecycle,
    ResourcePolicyEvaluator,
    ResourcePolicyProfile,
    ResourceUseRequest,
)
from long_haul.resource_policy_odrl import export_native_odrl, verify_native_odrl

rdflib = pytest.importorskip("rdflib")
Graph, Namespace, RDF, URIRef = (
    rdflib.Graph,
    rdflib.Namespace,
    rdflib.RDF,
    rdflib.URIRef,
)

ODRL = Namespace("http://www.w3.org/ns/odrl/2/")
LH = Namespace("https://ph34r.dev/ns/long-haul/odrl/v1/")
NOW = datetime(2026, 8, 2, 12, tzinfo=UTC)
SOURCE_PIN = (
    Path(__file__).resolve().parents[1]
    / "contracts/resource-policy/odrl-ai-source-pin.json"
)


@pytest.fixture
def reviewed():
    profile = ResourcePolicyProfile(
        identity=ResourceIdentity(
            resource_id="urn:synthetic:resource", resource_type="dataset"
        ),
        lifecycle=ResourceLifecycle.ACTIVE,
        policy_id="urn:synthetic:policy",
        policy_assigner="urn:synthetic:owner",
        permissions=[
            PolicyRule(
                rule_id="allow", actions=[ResourceAction.READ], purposes=["analysis"]
            )
        ],
        prohibitions=[
            PolicyRule(
                rule_id="block", actions=[ResourceAction.READ], crew_ids=["blocked"]
            )
        ],
    )
    return binding(profile)


def binding(profile):
    policy_pin = profile.fingerprint
    raw = export_native_odrl(profile, expected_policy_fingerprint=policy_pin)
    return profile, policy_pin, raw, sha256(raw).hexdigest()


def read_graph(profile, policy_pin, raw, graph_pin):
    if sha256(raw).hexdigest() != graph_pin:
        raise ValueError("graph differs from independently reviewed bytes")
    verify_native_odrl(raw, profile, expected_policy_fingerprint=policy_pin)
    graph = Graph().parse(data=raw.decode("utf-8"), format="json-ld")
    [policy] = graph.subjects(RDF.type, ODRL.Set)
    assert str(graph.value(policy, LH.sourceFingerprint)) == policy_pin
    assert graph.value(policy, ODRL.conflict) == ODRL.invalid
    return graph, policy


def constraint_result(graph, constraint, context, admitted):
    operand = graph.value(constraint, ODRL.leftOperand)
    operator = graph.value(constraint, ODRL.operator)
    expected = graph.value(constraint, ODRL.rightOperand)
    if operand == ODRL.dateTime:
        assert operator in (ODRL.gteq, ODRL.lteq)
        bound = expected.toPython()
        return context.now >= bound if operator == ODRL.gteq else context.now <= bound
    assert operator == ODRL.eq
    absent = context.known_absent_context
    if operand == LH.crew and "crew_id" in absent:
        return False
    values = {
        LH.purpose: context.purpose,
        LH.crew: context.crew_id,
        LH.admittedPolicy: admitted,
        LH.purposeState: "known-absent" if "purpose" in absent else None,
    }
    actual = values[operand]
    return None if actual is None else actual == str(expected)


def matches(graph, rule, context, admitted):
    assert graph.value(rule, ODRL.action) == URIRef("urn:long-haul:odrl:action:read")
    target = graph.value(rule, ODRL.target)
    assert str(graph.value(target, LH.resourceId)) == context.resource_id
    assignee = graph.value(rule, ODRL.assignee)
    if (
        assignee is not None
        and str(graph.value(assignee, LH.principalId)) != context.caller_id
    ):
        return False
    outcomes = [
        constraint_result(graph, item, context, admitted)
        for item in graph.objects(rule, ODRL.constraint)
    ]
    if False in outcomes:
        return False
    return None if None in outcomes else True


def consume(reviewed, context, admitted):
    """Read only the two reviewed fixtures. No other action or policy shape is supported."""
    graph, policy = read_graph(*reviewed)
    assert context.action is ResourceAction.READ
    [permit] = graph.objects(policy, ODRL.permission)
    [prohibition] = graph.objects(policy, ODRL.prohibition)
    allowed = matches(graph, permit, context, admitted)
    blocked = matches(graph, prohibition, context, admitted)
    if blocked is None:
        return PolicyDecisionStatus.UNKNOWN
    if allowed and blocked:
        return PolicyDecisionStatus.CONFLICT
    if blocked:
        return PolicyDecisionStatus.DENY
    if not allowed:
        return PolicyDecisionStatus.UNKNOWN
    for duty in graph.objects(permit, ODRL.duty):
        assert graph.value(duty, LH.requiresConsent).toPython() is True
        if str(graph.value(duty, LH.dutyId)) not in context.fulfilled_duties:
            return PolicyDecisionStatus.REQUIRE_CONSENT
    return PolicyDecisionStatus.ALLOW


def request(**values):
    facts = {
        "request_id": "synthetic",
        "resource_id": "urn:synthetic:resource",
        "action": ResourceAction.READ,
        "purpose": "analysis",
        "caller_id": "synthetic",
        "crew_id": "allowed",
        "now": NOW,
    }
    return ResourceUseRequest(**{**facts, **values})


def compare(reviewed, context, expected):
    profile, policy_pin, _, _ = reviewed
    actual = consume(reviewed, context, policy_pin)
    canonical = ResourcePolicyEvaluator().evaluate(profile, context)
    assert actual is expected
    assert canonical.status is expected


@pytest.mark.parametrize(
    ("crew", "purpose", "absent", "expected"),
    [
        ("allowed", "analysis", (), PolicyDecisionStatus.ALLOW),
        ("blocked", "analysis", (), PolicyDecisionStatus.CONFLICT),
        ("blocked", "other", (), PolicyDecisionStatus.DENY),
        (None, "analysis", (), PolicyDecisionStatus.UNKNOWN),
        (None, "analysis", ("crew_id",), PolicyDecisionStatus.ALLOW),
        ("allowed", "other", (), PolicyDecisionStatus.UNKNOWN),
    ],
)
def test_scoped_synthetic_consumer_matches_canonical_evaluator(
    reviewed, crew, purpose, absent, expected
):
    compare(
        reviewed,
        request(crew_id=crew, purpose=purpose, known_absent_context=absent),
        expected,
    )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, PolicyDecisionStatus.ALLOW),
        ({"fulfilled_duties": ["other"]}, PolicyDecisionStatus.REQUIRE_CONSENT),
        ({"caller_id": "other"}, PolicyDecisionStatus.UNKNOWN),
        ({"known_absent_context": ()}, PolicyDecisionStatus.UNKNOWN),
        (
            {"purpose": "analysis", "known_absent_context": ()},
            PolicyDecisionStatus.UNKNOWN,
        ),
        ({"now": NOW - timedelta(seconds=1)}, PolicyDecisionStatus.UNKNOWN),
        ({"now": NOW + timedelta(seconds=1)}, PolicyDecisionStatus.UNKNOWN),
        ({"crew_id": "blocked"}, PolicyDecisionStatus.CONFLICT),
    ],
)
def test_consent_and_authenticated_absence_for_one_instant(reviewed, change, expected):
    profile = reviewed[0]
    profile.privacy = PrivacyProfile(
        consent_references=["urn:fixture:consent"],
        basis_review={
            "review_reference": "urn:fixture:review",
            "valid_from": NOW - timedelta(days=1),
            "valid_until": NOW + timedelta(days=1),
        },
    )
    grant = profile.permissions[0]
    grant.purposes = []
    grant.principal_ids = ["synthetic"]
    grant.valid_from = grant.valid_until = NOW
    grant.duties = [
        PolicyDuty(
            duty_id="consent",
            action="record-consent",
            description="Synthetic consent only",
            requires_consent=True,
        )
    ]
    defaults = {
        "purpose": None,
        "known_absent_context": ("purpose",),
        "fulfilled_duties": ["consent"],
    }
    compare(binding(profile), request(**{**defaults, **change}), expected)


def test_no_context_or_grant_leaks_between_requests(reviewed):
    _, pin, _, _ = reviewed
    context = request()
    assert consume(reviewed, context, pin) is PolicyDecisionStatus.ALLOW
    assert (
        consume(reviewed, request(purpose="other"), pin) is PolicyDecisionStatus.UNKNOWN
    )
    assert consume(reviewed, context, None) is PolicyDecisionStatus.UNKNOWN
    assert consume(reviewed, context, "different") is PolicyDecisionStatus.UNKNOWN
    assert consume(reviewed, context, pin) is PolicyDecisionStatus.ALLOW


@pytest.mark.parametrize(
    "action",
    [
        ResourceAction.INDEX,
        ResourceAction.SEARCH,
        ResourceAction.AI_AUGMENT,
        ResourceAction.DATA_MINING,
        ResourceAction.AI_TRAINING,
        ResourceAction.GENERATIVE_AI_TRAINING,
    ],
)
def test_exact_action_grants_and_prohibitions_do_not_inherit_draft_terms(
    reviewed, action
):
    profile = reviewed[0]
    profile.permissions[0].actions = [action]
    profile.prohibitions = []
    profile, pin, raw, graph_pin = binding(profile)
    graph, policy = read_graph(profile, pin, raw, graph_pin)
    [rule] = graph.objects(policy, ODRL.permission)
    node = graph.value(rule, ODRL.action)
    assert node == URIRef("urn:long-haul:odrl:action:" + action.value)
    assert list(graph.objects(node, ODRL.includedIn)) == [ODRL.use]
    assert str(graph.value(node, LH.actionName)) == action.value
    references = json.loads(SOURCE_PIN.read_bytes())["action_references"]
    expected = (
        "ai-train-gen"
        if action is ResourceAction.GENERATIVE_AI_TRAINING
        else action.value
    )
    assert references[action.value] == str(ODRL[expected])
    assert node != ODRL[expected]

    evaluator = ResourcePolicyEvaluator()
    for candidate in ResourceAction:
        status = (
            PolicyDecisionStatus.ALLOW
            if candidate is action
            else PolicyDecisionStatus.UNKNOWN
        )
        assert evaluator.evaluate(profile, request(action=candidate)).status is status

    profile.prohibitions = profile.permissions
    profile.permissions = [
        PolicyRule(rule_id="all", actions=list(ResourceAction), purposes=["analysis"])
    ]
    graph, policy = read_graph(*binding(profile))
    [block] = graph.objects(policy, ODRL.prohibition)
    assert graph.value(block, ODRL.action) == node
    for candidate in ResourceAction:
        status = (
            PolicyDecisionStatus.CONFLICT
            if candidate is action
            else PolicyDecisionStatus.ALLOW
        )
        assert evaluator.evaluate(profile, request(action=candidate)).status is status


def test_mutated_graph_never_reaches_rdf_parser(reviewed, monkeypatch):
    profile, policy_pin, raw, graph_pin = reviewed
    monkeypatch.setattr(
        Graph, "parse", lambda *a, **kw: pytest.fail("unverified graph reached parser")
    )
    with pytest.raises(ValueError, match="graph differs"):
        read_graph(profile, policy_pin, raw + b" ", graph_pin)
    changed = raw.replace(b'"analysis"', b'"other"', 1)
    assert changed != raw
    with pytest.raises(ValueError, match="projection"):
        read_graph(profile, policy_pin, changed, sha256(changed).hexdigest())
    with pytest.raises(ValueError, match="reviewed policy fingerprint"):
        read_graph(profile, "resource-policy-v1:" + "0" * 64, raw, graph_pin)
