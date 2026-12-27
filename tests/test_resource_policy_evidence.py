"""A policy for one evaluator artifact cannot stand in for its bytes or a different capture."""

import hashlib
from datetime import UTC, datetime

import pytest

from long_haul.resource_policy import (
    AuthorityClass,
    PolicyDecisionStatus,
    PolicyRule,
    ProvenanceActivity,
    ResourceAction,
    ResourceIdentity,
    ResourceLifecycle,
    ResourcePolicyEvaluator,
    ResourcePolicyProfile,
    ResourceUseRequest,
)
from long_haul.resource_policy_interchange import (
    export_policy_jsonld,
    import_evidence_policy,
)

SNAPSHOT = b'{"role":"button","name":"Synthetic example"}'
DIGEST = "sha256:" + hashlib.sha256(SNAPSHOT).hexdigest()
RESOURCE = "urn:fixture:accessibility-tree"
CAPTURE = "urn:fixture:capture:one"
AT = datetime(2026, 12, 26, tzinfo=UTC)


def record():
    return ResourcePolicyProfile(
        identity=ResourceIdentity(
            resource_id=RESOURCE,
            resource_type="accessibility-tree",
            content_digest=DIGEST,
            media_type="application/json",
        ),
        authority_class=AuthorityClass.EVALUATOR_EVIDENCE,
        lifecycle=ResourceLifecycle.ACTIVE,
        policy_id="urn:fixture:policy",
        policy_assigner="urn:fixture:reviewer",
        permissions=[
            PolicyRule(
                rule_id="check",
                actions=[ResourceAction.EVALUATE],
                purposes=["ui-check"],
            )
        ],
        provenance=[
            ProvenanceActivity(
                activity_id=CAPTURE,
                activity_type="capture",
                agent_id="urn:fixture:recorder",
                generated=[RESOURCE],
                software_reference="urn:fixture:recorder:v1",
                ended_at=AT,
            )
        ],
    )


def review(profile, **changes):
    pins = {
        "expected_fingerprint": profile.fingerprint,
        "resource_id": RESOURCE,
        "media_type": "application/json",
        "content_digest": DIGEST,
        "activity_id": CAPTURE,
    }
    return import_evidence_policy(export_policy_jsonld(profile), **{**pins, **changes})


def evaluate(profile, action):
    request = ResourceUseRequest(
        request_id="check",
        caller_id="fixture",
        resource_id=RESOURCE,
        action=action,
        purpose="ui-check",
        now=AT,
    )
    return ResourcePolicyEvaluator().evaluate(profile, request).status


def test_exact_artifact_and_activity_preserve_the_reviewed_record_and_action_boundary():
    profile = record()
    assert "Synthetic example" not in export_policy_jsonld(profile)
    restored = review(profile)
    assert restored == profile and restored.fingerprint == profile.fingerprint
    assert evaluate(restored, ResourceAction.EVALUATE) is PolicyDecisionStatus.ALLOW
    assert evaluate(restored, ResourceAction.PUBLISH) is PolicyDecisionStatus.UNKNOWN
    profile.lifecycle = ResourceLifecycle.RETRACTED
    assert (
        evaluate(review(profile), ResourceAction.EVALUATE)
        is PolicyDecisionStatus.RETRACTED
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"resource_id": "urn:fixture:second"},
        {"media_type": "image/png"},
        {"activity_id": "urn:fixture:other"},
        {"content_digest": "sha256:" + hashlib.sha256(SNAPSHOT + b" ").hexdigest()},
        {"expected_fingerprint": "resource-policy-v1:" + "0" * 64},
    ],
)
def test_reviewed_policy_cannot_be_reused_for_a_different_capture(changed):
    with pytest.raises(ValueError):
        review(record(), **changed)


@pytest.mark.parametrize(
    "field,value",
    [
        ("media_type", None),
        ("media_type", ""),
        ("media_type", "image/*"),
        ("media_type", "no-subtype"),
        ("content_digest", None),
        ("content_digest", "sha256:short"),
        ("content_digest", "md5:" + "0" * 32),
    ],
)
def test_incomplete_identity_is_not_exact_even_with_matching_claims(field, value):
    profile = record()
    setattr(profile.identity, field, value)
    with pytest.raises(ValueError):
        review(profile, **{field: value})


def test_requires_one_reviewed_activity_generating_the_resource():
    profile = record()
    generator = profile.provenance[0]
    for activities in (
        [],
        [generator, generator],
        [generator.model_copy(update={"generated": ["different"]})],
    ):
        profile.provenance = activities
        with pytest.raises(ValueError):
            review(profile)
    profile.provenance = [generator]
    profile.authority_class = AuthorityClass.AUTHORITATIVE_CONTROL
    with pytest.raises(ValueError):
        review(profile)


def test_generation_cannot_omit_a_used_source_from_the_policy():
    profile = record()
    profile.provenance[0].used = ["urn:fixture:undeclared"]
    with pytest.raises(ValueError):
        review(profile)


def test_a_second_claim_of_generation_is_ambiguous_even_with_a_different_id():
    profile = record()
    profile.provenance.append(
        profile.provenance[0].model_copy(update={"activity_id": "other"})
    )
    with pytest.raises(ValueError):
        review(profile)


def test_redaction_links_the_exact_sources_and_still_requires_their_policies():
    profile = record()
    profile.redacted_from = "urn:fixture:original"
    profile.derived_from = ["urn:fixture:annotation"]
    generator = profile.provenance[0]
    generator.used = [profile.redacted_from]
    profile.provenance.append(
        ProvenanceActivity(
            activity_id="different",
            activity_type="annotate",
            agent_id="reviewer",
            used=profile.derived_from,
            generated=["urn:fixture:unrelated"],
        )
    )
    with pytest.raises(ValueError):
        review(profile)
    generator.used.extend(profile.derived_from)
    restored = review(profile)
    assert evaluate(restored, ResourceAction.EVALUATE) is PolicyDecisionStatus.UNKNOWN
    generator.used.append(RESOURCE)
    profile.derived_from = [RESOURCE]
    with pytest.raises(ValueError):
        review(profile)
