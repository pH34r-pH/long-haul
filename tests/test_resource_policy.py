from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest

from long_haul.resource_policy import (
    AuthorityClass,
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

NOW = datetime(2026, 11, 11, tzinfo=UTC)


def profile(*, permissions=None, prohibitions=None, lifecycle=ResourceLifecycle.ACTIVE):
    return ResourcePolicyProfile(
        identity=ResourceIdentity(
            resource_id="urn:test:memory:1",
            resource_type="memory",
            title="One memory",
            content_digest="sha256:abc",
        ),
        authority_class=AuthorityClass.ACCEPTED_MEMORY,
        lifecycle=lifecycle,
        policy_id="urn:policy:1",
        policy_assigner="urn:agent:reviewer",
        permissions=permissions or [],
        prohibitions=prohibitions or [],
    )


def request(action=ResourceAction.AI_AUGMENT, **kwargs):
    return ResourceUseRequest(
        request_id="request-1",
        resource_id="urn:test:memory:1",
        action=action,
        purpose=kwargs.pop(
            "purpose",
            "mission-assistance" if action is ResourceAction.AI_AUGMENT else None,
        ),
        caller_id="session-1",
        crew_id="crew-1",
        mission_id="mission-1",
        now=NOW,
        **kwargs,
    )


def test_explicit_permission_allows_scoped_ai_augmentation():
    policy = profile(
        permissions=[
            PolicyRule(
                rule_id="allow-augment",
                actions=[ResourceAction.AI_AUGMENT],
                purposes=["mission-assistance"],
                crew_ids=["crew-1"],
                mission_ids=["mission-1"],
            )
        ]
    )
    decision = ResourcePolicyEvaluator().evaluate(policy, request())
    assert decision.status is PolicyDecisionStatus.ALLOW
    assert decision.matched_permissions == ["allow-augment"]


def test_index_permission_does_not_imply_ai_augmentation():
    policy = profile(
        permissions=[PolicyRule(rule_id="index", actions=[ResourceAction.INDEX])]
    )
    assert (
        ResourcePolicyEvaluator().evaluate(policy, request()).status
        is PolicyDecisionStatus.UNKNOWN
    )


@pytest.mark.parametrize("granted", list(ResourceAction))
@pytest.mark.parametrize("requested", list(ResourceAction))
def test_each_permission_and_prohibition_applies_only_to_its_action(granted, requested):
    evaluator = ResourcePolicyEvaluator()
    purpose = "fixture-comparison"
    grant = PolicyRule(rule_id="allow", actions=[granted], purposes=[purpose])
    block = PolicyRule(rule_id="block", actions=[requested])
    use = request(requested, purpose=purpose)
    baseline = evaluator.evaluate(profile(permissions=[grant]), use)
    assert baseline.status is (
        PolicyDecisionStatus.ALLOW if granted is requested else PolicyDecisionStatus.UNKNOWN
    )
    restricted = profile(permissions=[grant], prohibitions=[block])
    if granted is requested:
        assert evaluator.evaluate(restricted, use).status is PolicyDecisionStatus.CONFLICT
    else:
        assert evaluator.evaluate(restricted, use).status is PolicyDecisionStatus.DENY
        original = request(granted, purpose=purpose)
        assert evaluator.evaluate(restricted, original).status is PolicyDecisionStatus.ALLOW


def test_publication_of_generated_content_still_requires_redacted_source():
    publish = PolicyRule(rule_id="release", actions=[ResourceAction.PUBLISH], purposes=["release"])
    private = profile(prohibitions=[PolicyRule(rule_id="private", actions=[ResourceAction.PUBLISH])])
    other = profile(permissions=[publish])
    other.identity.resource_id = "urn:test:memory:2"
    generated = profile(permissions=[publish])
    generated.identity.resource_id = "urn:test:generated"
    generated.authority_class = AuthorityClass.GENERATED_CONTENT
    generated.derived_from = [other.identity.resource_id]
    generated.redacted_from = private.identity.resource_id

    def use(resource_id):
        return request(ResourceAction.PUBLISH, purpose="release").model_copy(update={"resource_id": resource_id})

    evaluator = ResourcePolicyEvaluator()
    assert evaluator.evaluate(generated, use(generated.identity.resource_id)).status is PolicyDecisionStatus.UNKNOWN
    assert evaluator.evaluate_all([generated, other], use).status is PolicyDecisionStatus.UNKNOWN
    inputs = [generated, other, private]
    blocked = evaluator.evaluate_all(inputs, use)
    assert blocked.status is PolicyDecisionStatus.DENY
    assert blocked.source_policy_fingerprints == {p.identity.resource_id: p.fingerprint for p in inputs}
    for ordered in permutations(inputs):
        assert evaluator.evaluate_all(ordered, use) == blocked


def test_prohibition_and_permission_conflict_is_explicit():
    allow = PolicyRule(
        rule_id="allow",
        actions=[ResourceAction.AI_TRAINING],
        purposes=["research-training"],
    )
    deny = PolicyRule(
        rule_id="deny",
        actions=[ResourceAction.AI_TRAINING],
        purposes=["research-training"],
    )
    policy = profile(permissions=[allow], prohibitions=[deny])
    training = request(ResourceAction.AI_TRAINING, purpose="research-training")
    assert (
        ResourcePolicyEvaluator().evaluate(policy, training).status
        is PolicyDecisionStatus.CONFLICT
    )


def test_unfulfilled_consent_duty_requires_consent():
    duty = PolicyDuty(
        duty_id="consent-1",
        action="obtain-consent",
        description="obtain current user consent",
        requires_consent=True,
    )
    policy = profile(
        permissions=[
            PolicyRule(
                rule_id="allow-with-consent",
                actions=[ResourceAction.AI_AUGMENT],
                purposes=["mission-assistance"],
                duties=[duty],
            )
        ]
    )
    evaluator = ResourcePolicyEvaluator()
    assert evaluator.evaluate(policy, request()).status is PolicyDecisionStatus.REQUIRE_CONSENT
    allowed = request(fulfilled_duties=["consent-1"])
    assert evaluator.evaluate(policy, allowed).status is PolicyDecisionStatus.REQUIRE_CONSENT
    policy.privacy = PrivacyProfile(
        consent_references=["urn:review:consent-1"],
        basis_review={
            "review_reference": "urn:review:1",
            "valid_from": NOW,
            "valid_until": NOW + timedelta(days=1),
        },
    )
    assert evaluator.evaluate(policy, request()).status is PolicyDecisionStatus.REQUIRE_CONSENT
    assert evaluator.evaluate(policy, allowed).status is PolicyDecisionStatus.ALLOW


@pytest.mark.parametrize("change", [
    {"review_reference": " "}, {"valid_from": NOW.replace(tzinfo=None)},
    {"valid_until": NOW}, {"valid_until": NOW - timedelta(seconds=1)},
    {"withdrawn_at": NOW.replace(tzinfo=None)}, {"revoked": True},
])
def test_invalid_basis_reviews_are_rejected(change):
    review = {"review_reference": "urn:review:1", "valid_from": NOW, "valid_until": NOW + timedelta(days=1)}
    with pytest.raises(ValueError):
        PrivacyProfile(legal_basis=["urn:fixture:basis"], basis_review={**review, **change})


def test_cleanup_needs_a_separate_permission_after_basis_withdrawal():
    policy = profile(permissions=[PolicyRule(rule_id="read", actions=[ResourceAction.READ])])
    policy.privacy = PrivacyProfile(
        legal_basis=["urn:fixture:basis"],
        basis_review={
            "review_reference": "urn:review:1", "valid_from": NOW - timedelta(days=1),
            "valid_until": NOW + timedelta(days=1), "withdrawn_at": NOW,
        },
    )
    evaluator = ResourcePolicyEvaluator()
    cleanup = request(ResourceAction.DELETE, known_absent_context=("purpose",))
    assert evaluator.evaluate(policy, cleanup).status is not PolicyDecisionStatus.ALLOW
    policy.permissions.append(PolicyRule(rule_id="clean", actions=[ResourceAction.DELETE]))
    assert evaluator.evaluate(policy, cleanup).status is PolicyDecisionStatus.ALLOW
    read = request(ResourceAction.READ, known_absent_context=("purpose",))
    assert evaluator.evaluate(policy, read).status is PolicyDecisionStatus.DENY
    policy.permissions[-1].duties = [PolicyDuty(
        duty_id="check", action="obtain-consent", description="for deletion", requires_consent=True,
    )]
    cleanup.fulfilled_duties = ["check"]
    assert evaluator.evaluate(policy, cleanup).status is not PolicyDecisionStatus.ALLOW


def test_stale_retracted_and_retention_expiry_fail_closed():
    evaluator = ResourcePolicyEvaluator()
    assert (
        evaluator.evaluate(
            profile(lifecycle=ResourceLifecycle.STALE), request()
        ).status
        is PolicyDecisionStatus.REQUIRE_REVIEW
    )
    assert (
        evaluator.evaluate(
            profile(lifecycle=ResourceLifecycle.RETRACTED), request()
        ).status
        is PolicyDecisionStatus.RETRACTED
    )
    policy = profile(
        permissions=[PolicyRule(rule_id="read", actions=[ResourceAction.READ])]
    )
    policy.privacy = PrivacyProfile(retention_until=NOW - timedelta(seconds=1))
    assert (
        evaluator.evaluate(policy, request(ResourceAction.READ)).status
        is PolicyDecisionStatus.EXPIRED
    )


def test_missing_policy_is_unknown_not_implicit_allow():
    assert (
        ResourcePolicyEvaluator().evaluate(profile(), request()).status
        is PolicyDecisionStatus.UNKNOWN
    )


def test_profile_fingerprint_and_jsonld_are_deterministic():
    policy = profile(
        permissions=[
            PolicyRule(
                rule_id="read",
                actions=[ResourceAction.READ],
                principal_ids=["session-1"],
            )
        ]
    )
    assert policy.fingerprint == policy.model_copy(deep=True).fingerprint
    document = policy.to_jsonld()
    assert document["lh:fingerprint"] == policy.fingerprint
    assert document["id"] == "urn:test:memory:1"
    assert "odrl" in document["@context"]


def test_derived_use_requires_every_source_to_allow():
    evaluator = ResourcePolicyEvaluator()
    allow = profile(
        permissions=[
            PolicyRule(
                rule_id="allow",
                actions=[ResourceAction.AI_TRAINING],
                purposes=["research-training"],
            )
        ]
    )
    deny = profile(
        prohibitions=[
            PolicyRule(
                rule_id="deny",
                actions=[ResourceAction.AI_TRAINING],
                purposes=["research-training"],
            )
        ]
    )
    deny.identity.resource_id = "urn:test:memory:2"

    def factory(resource_id):
        return ResourceUseRequest(
            request_id="derived-request",
            resource_id=resource_id,
            action=ResourceAction.AI_TRAINING,
            purpose="research-training",
            caller_id="session-1",
            now=NOW,
        )

    decision = evaluator.evaluate_all([allow, deny], factory)
    assert decision.status is PolicyDecisionStatus.DENY


def test_consequential_action_requires_explicit_purpose():
    with pytest.raises(ValueError):
        ResourceUseRequest(
            request_id="r",
            resource_id="urn:x",
            action=ResourceAction.AI_TRAINING,
            caller_id="session",
            now=NOW,
        )


def test_purpose_free_prohibition_applies_to_every_purpose():
    policy = profile(
        permissions=[PolicyRule(rule_id="scoped", actions=[ResourceAction.AI_AUGMENT],
                                purposes=["mission-assistance"])],
        prohibitions=[PolicyRule(rule_id="all-purposes", actions=[ResourceAction.AI_AUGMENT])],
    )
    assert ResourcePolicyEvaluator().evaluate(policy, request()).status is PolicyDecisionStatus.CONFLICT


@pytest.mark.parametrize("restriction", ["purpose", "deletion", "invalidation", "retention-boundary"])
def test_privacy_and_invalidation_cannot_be_overridden_by_permission(restriction):
    policy = profile(permissions=[PolicyRule(
        rule_id="allow", actions=[ResourceAction.AI_AUGMENT], purposes=["mission-assistance"],
    )])
    if restriction == "purpose":
        policy.privacy.purposes = ["different-purpose"]
    elif restriction == "deletion":
        policy.privacy.deletion_required = True
    elif restriction == "invalidation":
        policy.invalidated_at = NOW
    else:
        policy.privacy.retention_until = NOW
    assert ResourcePolicyEvaluator().evaluate(policy, request()).status is not PolicyDecisionStatus.ALLOW


def test_expired_resource_can_be_deleted_only_with_explicit_permission():
    policy = profile(permissions=[PolicyRule(rule_id="cleanup", actions=[ResourceAction.DELETE])])
    policy.privacy.retention_until = NOW
    policy.privacy.deletion_required = True
    policy.invalidated_at = NOW
    evaluator = ResourcePolicyEvaluator()
    assert evaluator.evaluate(policy, request(ResourceAction.DELETE)).status is PolicyDecisionStatus.UNKNOWN
    assert evaluator.evaluate(policy, request(ResourceAction.DELETE, known_absent_context=["purpose"])).status is PolicyDecisionStatus.ALLOW
    policy.permissions = []
    assert evaluator.evaluate(policy, request(ResourceAction.DELETE, known_absent_context=["purpose"])).status is not PolicyDecisionStatus.ALLOW


def test_derived_use_rejects_mixed_requests_and_binds_source_policies():
    first = profile(permissions=[PolicyRule(rule_id="read", actions=[ResourceAction.READ])])
    second = first.model_copy(deep=True)
    second.identity.resource_id = "urn:test:memory:2"

    def factory(resource_id):
        return request(ResourceAction.READ).model_copy(update={"resource_id": resource_id})

    evaluator = ResourcePolicyEvaluator()
    result = evaluator.evaluate_all([first, second], factory)
    second.policy_id = "urn:policy:changed"
    changed = evaluator.evaluate_all([first, second], factory)
    assert result.policy_fingerprint != changed.policy_fingerprint
    assert evaluator.evaluate_all([second, first], factory) == changed

    def mixed(resource_id):
        return factory(resource_id).model_copy(update={"caller_id": resource_id})

    with pytest.raises(ValueError, match="same use"):
        evaluator.evaluate_all([first, second], mixed)


@pytest.mark.parametrize("relationship", ["derived", "redacted"])
def test_single_profile_cannot_authorize_a_derivative_without_its_sources(relationship):
    policy = profile(permissions=[
        PolicyRule(rule_id="augment", actions=[ResourceAction.AI_AUGMENT], purposes=["mission-assistance"]),
        PolicyRule(rule_id="cleanup", actions=[ResourceAction.DELETE]),
    ])
    if relationship == "derived":
        policy.derived_from = ["urn:test:missing"]
    else:
        policy.redacted_from = "urn:test:missing"
    evaluator = ResourcePolicyEvaluator()
    assert evaluator.evaluate(policy, request()).status is PolicyDecisionStatus.UNKNOWN
    policy.privacy.retention_until = NOW
    assert evaluator.evaluate(policy, request()).status is PolicyDecisionStatus.EXPIRED
    cleanup = request(ResourceAction.DELETE, known_absent_context=["purpose"])
    assert evaluator.evaluate(policy, cleanup).status is PolicyDecisionStatus.ALLOW
    policy.permissions = []
    assert evaluator.evaluate(policy, cleanup).status is not PolicyDecisionStatus.ALLOW


def test_derived_use_requires_transitive_sources_and_rechecks_current_retention():
    evaluator = ResourcePolicyEvaluator()
    original = profile(permissions=[
        PolicyRule(rule_id="augment", actions=[ResourceAction.AI_AUGMENT], purposes=["mission-assistance"])
    ])
    intermediate = original.model_copy(deep=True)
    intermediate.identity.resource_id = "urn:test:intermediate"
    intermediate.derived_from = [original.identity.resource_id]
    redacted = original.model_copy(deep=True)
    redacted.identity.resource_id = "urn:test:redacted"
    redacted.redacted_from = intermediate.identity.resource_id
    original.privacy.retention_until = NOW + timedelta(seconds=1)

    def use(sources, now=NOW):
        return evaluator.evaluate_all(sources, lambda resource_id: request().model_copy(
            update={"resource_id": resource_id, "now": now},
        ))

    sources = [redacted, intermediate, original]
    allowed = use(sources)
    assert allowed.status is PolicyDecisionStatus.ALLOW
    assert allowed == use(reversed(sources))
    assert allowed.source_policy_fingerprints == {s.identity.resource_id: s.fingerprint for s in sources}
    assert use(sources, original.privacy.retention_until).status is PolicyDecisionStatus.EXPIRED
    original.lifecycle = ResourceLifecycle.RETRACTED
    assert use(sources).status is PolicyDecisionStatus.RETRACTED
    assert use([redacted, original]).status is PolicyDecisionStatus.RETRACTED
    for subset in ([redacted], [redacted, intermediate]):
        incomplete = use(subset)
        assert incomplete.status is PolicyDecisionStatus.UNKNOWN
        assert incomplete.source_policy_fingerprints == {s.identity.resource_id: s.fingerprint for s in subset}


def test_closed_cycle_of_permissive_sources_cannot_grant_derived_use():
    first = profile(permissions=[
        PolicyRule(rule_id="augment", actions=[ResourceAction.AI_AUGMENT], purposes=["mission-assistance"])
    ])
    second = first.model_copy(deep=True)
    second.identity.resource_id = "urn:test:memory:2"
    first.derived_from = [second.identity.resource_id]
    second.redacted_from = first.identity.resource_id
    decision = ResourcePolicyEvaluator().evaluate_all(
        [first, second], lambda resource_id: request().model_copy(update={"resource_id": resource_id}),
    )
    assert decision.status is PolicyDecisionStatus.UNKNOWN


def test_mismatched_source_request_cannot_overwrite_a_withdrawn_source_binding():
    active = profile()
    withdrawn = profile(lifecycle=ResourceLifecycle.RETRACTED)
    withdrawn.identity.resource_id = "urn:test:memory:2"
    with pytest.raises(ValueError, match="resource"):
        ResourcePolicyEvaluator().evaluate_all([withdrawn, active], lambda _: request())
