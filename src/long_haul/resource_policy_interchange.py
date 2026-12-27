"""Lossless offline interchange for the Long-Haul authoring projection."""

from __future__ import annotations

import json
import re
from typing import Any

from .resource_policy_models import (
    RESOURCE_POLICY_PROFILE_ID,
    AuthorityClass,
    ProvenanceActivity,
    ResourcePolicyProfile,
    canonical_json,
)

_ORDERED_FIELDS = (
    "conforms_to",
    "permissions",
    "prohibitions",
    "provenance",
    "quality",
    "license_references",
    "rights_references",
    "spdx_references",
    "attestation_references",
    "derived_from",
    "actions",
    "purposes",
    "principal_ids",
    "crew_ids",
    "mission_ids",
    "contract_ids",
    "repository_ids",
    "audience_ids",
    "duties",
    "used",
    "generated",
    "data_categories",
    "data_subjects",
    "processing_operations",
    "legal_basis",
    "consent_references",
    "recipients",
    "storage_locations",
    "risk_references",
    "measure_references",
)
_CONTEXT = {
    "@version": 1.1,
    "@vocab": "https://ph34r.dev/ns/long-haul/",
    "lh": "https://ph34r.dev/ns/long-haul/",
    "dct": "http://purl.org/dc/terms/",
    "profile_id": {"@id": "dct:conformsTo", "@type": "@id"},
    **{
        field: {"@id": f"lh:{field}", "@container": "@list"}
        for field in _ORDERED_FIELDS
    },
}
_RECORD_TYPE = "lh:ResourcePolicyRecord"
_DOCUMENT_FIELDS = {"@context", "@id", "@type", "fingerprint"}


def export_policy_jsonld(profile: ResourcePolicyProfile) -> str:
    """Serialize the complete authoring record using a fixed inline context."""
    fingerprint = profile.fingerprint
    _, digest = fingerprint.split(":", 1)
    return canonical_json(
        {
            "@context": _CONTEXT,
            "@id": f"{RESOURCE_POLICY_PROFILE_ID}/record/{digest}",
            "@type": _RECORD_TYPE,
            "fingerprint": fingerprint,
            **profile.model_dump(mode="json", exclude_none=True),
        }
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in resource policy JSON-LD")
        result[key] = value
    return result


def import_policy_jsonld(
    data: str | bytes, *, expected_fingerprint: str
) -> ResourcePolicyProfile:
    """Read the compact record against a fingerprint from independently reviewed control.

    The import binds content identity. Caller and policy authority still belong to
    the existing admission boundary.
    """
    document = json.loads(data, object_pairs_hook=_unique_object)
    if not isinstance(document, dict) or document.get("@context") != _CONTEXT:
        raise ValueError("resource policy JSON-LD requires the fixed inline context")
    if document.get("fingerprint") != expected_fingerprint:
        raise ValueError(
            "resource policy JSON-LD differs from the expected fingerprint"
        )
    fields = {
        key: value for key, value in document.items() if key not in _DOCUMENT_FIELDS
    }
    profile = ResourcePolicyProfile.model_validate(fields)
    if canonical_json(document) != export_policy_jsonld(profile):
        raise ValueError("resource policy JSON-LD does not match the canonical record")
    return profile


_MEDIA_TOKEN = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*"


def import_evidence_policy(
    data: str | bytes,
    *,
    expected_fingerprint: str,
    resource_id: str,
    content_digest: str,
    media_type: str,
    activity_id: str,
) -> ResourcePolicyProfile:
    """Bind an evaluator artifact to a reviewed policy without granting use.

    Supply the independently observed byte digest and reviewed capture pins.
    No artifact is read or fetched. The evaluator still needs the source policies.
    """
    profile = import_policy_jsonld(data, expected_fingerprint=expected_fingerprint)
    if profile.authority_class is not AuthorityClass.EVALUATOR_EVIDENCE:
        raise ValueError("expected evaluator evidence")
    identity = profile.identity
    if identity.resource_id != resource_id or not resource_id.strip():
        raise ValueError("evidence resource identifier differs")
    if identity.content_digest != content_digest or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", content_digest or ""
    ):
        raise ValueError("expected the exact evidence byte digest")
    if identity.media_type != media_type or not re.fullmatch(
        f"{_MEDIA_TOKEN}/{_MEDIA_TOKEN}", media_type or ""
    ):
        raise ValueError("expected the exact evidence media type")
    reviewed_generation(profile, activity_id)
    return profile


def reviewed_generation(profile: ResourcePolicyProfile, activity_id: str) -> ProvenanceActivity:
    """Return the unique generator bound to this resource and its exact source set."""
    matches = [a for a in profile.provenance if a.activity_id == activity_id]
    if len(matches) != 1 or not activity_id.strip():
        raise ValueError("expected one reviewed evidence activity")
    activity = matches[0]
    resource_id = profile.identity.resource_id
    generators = [a for a in profile.provenance if resource_id in a.generated]
    if generators != matches or resource_id in activity.used:
        raise ValueError("one reviewed activity must generate the evidence without consuming itself")
    parents = set(profile.derived_from)
    if profile.redacted_from is not None:
        parents.add(profile.redacted_from)
    if not all(p.strip() for p in parents) or parents != set(activity.used):
        raise ValueError("evidence activity inputs must match the declared sources")
    return activity
