"""Current consent and legal basis for private resources and their derivatives."""

from datetime import timedelta

import pytest
from test_resource_policy import NOW, profile, request

from long_haul.resource_policy import (
    PolicyDecisionStatus,
    PolicyDuty,
    PolicyRule,
    PrivacyProfile,
    ResourceAction,
    ResourcePolicyEvaluator,
)

START = NOW - timedelta(days=1)
END = NOW + timedelta(days=1)
REVIEW = {"review_reference": "urn:fixture:review", "valid_from": START, "valid_until": END}


def reviewed(*, duty=False, **privacy):
    consent = PolicyDuty(
        duty_id="current-consent", action="obtain-consent",
        description="Confirm current consent for this synthetic fixture.", requires_consent=True,
    )
    policy = profile(permissions=[PolicyRule(
        rule_id="augment", actions=[ResourceAction.AI_AUGMENT],
        purposes=["mission-assistance"], duties=[consent] if duty else [],
    )])
    policy.privacy = PrivacyProfile.model_validate(privacy)
    return policy


@pytest.mark.parametrize(("fields", "expected"), [
    ({"legal_basis": ["basis:fixture"]}, PolicyDecisionStatus.REQUIRE_REVIEW),
    ({"legal_basis": ["dpv:Consent"], "basis_review": REVIEW}, PolicyDecisionStatus.REQUIRE_CONSENT),
    ({"consent_references": ["consent:fixture"]}, PolicyDecisionStatus.REQUIRE_CONSENT),
])
def test_missing_evidence_blocks_a_grant_even_without_a_duty(fields, expected):
    assert ResourcePolicyEvaluator().evaluate(reviewed(**fields), request()).status is expected


def test_revoking_the_last_action_keeps_the_typed_denial_path():
    policy = reviewed(legal_basis=["basis:fixture"], basis_review=REVIEW)
    evaluator = ResourcePolicyEvaluator()
    assert evaluator.evaluate(policy, request()).status is PolicyDecisionStatus.ALLOW
    policy.permissions[0].actions.clear()
    assert evaluator.evaluate(policy, request()).status is PolicyDecisionStatus.UNKNOWN


def test_invalidated_consent_reference_cannot_satisfy_a_fulfilled_duty():
    policy = reviewed(duty=True, consent_references=["consent:fixture"], basis_review=REVIEW)
    policy.privacy.consent_references[0] = " "
    use = request(fulfilled_duties=["current-consent"])
    assert ResourcePolicyEvaluator().evaluate(policy, use).status is PolicyDecisionStatus.DENY


@pytest.mark.parametrize("change", [
    {"legal_basis": [" dpv:Consent "]},
    {"legal_basis": ["https://w3id.org/dpv#Consent\t"]},
    {"consent_references": ["  consent:fixture"]},
    {"consent_references": [" "]},
    {"basis_review": {**REVIEW, "review_reference": " urn:fixture:review"}},
])
def test_reject_ambiguous_references_instead_of_rewriting_reviewed_bytes(change):
    with pytest.raises(ValueError):
        reviewed(**{"legal_basis": ["basis:fixture"], "basis_review": REVIEW, **change})


@pytest.mark.parametrize(("instant", "status"), [
    (START - timedelta(microseconds=1), PolicyDecisionStatus.REQUIRE_REVIEW),
    (START, PolicyDecisionStatus.ALLOW),
    (END - timedelta(microseconds=1), PolicyDecisionStatus.ALLOW),
    (END, PolicyDecisionStatus.EXPIRED),
])
def test_review_includes_start_and_excludes_end(instant, status):
    policy = reviewed(
        legal_basis=["basis:fixture"], consent_references=["consent:fixture"],
        basis_review=REVIEW, duty=True,
    )
    use = request(fulfilled_duties=["current-consent"]).model_copy(update={"now": instant})
    assert ResourcePolicyEvaluator().evaluate(policy, use).status is status


@pytest.mark.parametrize("withdrawal", [NOW - timedelta(microseconds=1), NOW])
def test_withdrawal_on_an_ancestor_changes_the_derived_decision_receipt(withdrawal):
    parent = reviewed(duty=True, consent_references=["consent:parent"], basis_review=REVIEW)
    root = reviewed()
    root.identity.resource_id = "urn:fixture:derivative"
    root.policy_id = "urn:fixture:derived-policy"
    root.derived_from = [parent.identity.resource_id]

    def evaluate():
        use = request(fulfilled_duties=["current-consent"])
        return ResourcePolicyEvaluator().evaluate_all(
            [root, parent], lambda rid: use.model_copy(update={"resource_id": rid})
        )

    allowed = evaluate()
    assert allowed.status is PolicyDecisionStatus.ALLOW
    parent.privacy = PrivacyProfile(
        consent_references=["consent:parent"], basis_review={**REVIEW, "withdrawn_at": withdrawal},
    )
    withdrawn = evaluate()
    assert withdrawn.status is PolicyDecisionStatus.DENY
    assert allowed.request_fingerprint == withdrawn.request_fingerprint
    assert allowed.policy_fingerprint != withdrawn.policy_fingerprint
    assert withdrawn.source_policy_fingerprints == {
        root.identity.resource_id: root.fingerprint, parent.identity.resource_id: parent.fingerprint,
    }
