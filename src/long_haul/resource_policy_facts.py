"""Private, non-authorizing PROV, DQV and DPV facts from a reviewed resource policy."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .resource_policy import (
    JSONLD_CONTEXT,
    STANDARDS,
    PolicyDecision,
    PrivacyProfile,
    QualityMeasurement,
    ResourceAction,
    ResourcePolicyProfile,
    ResourceUseRequest,
)
from .resource_policy_interchange import reviewed_generation
from .resource_policy_metadata import require_metadata_derivation
from .resource_policy_models import canonical_json

FACTS_PURPOSE = "resource-policy-facts"
_CONTEXT = {key: JSONLD_CONTEXT[key] for key in ("@version", "dct", "dpv", "dqv", "lh", "prov")}
_CONTEXT["xsd"] = "http://www.w3.org/2001/XMLSchema#"
_PRIVACY = (
    ("data_categories", "dpv:hasData", "dpv:Data"),
    ("data_subjects", "dpv:hasDataSubject", "dpv:DataSubject"),
    ("purposes", "dpv:hasPurpose", "dpv:Purpose"),
    ("processing_operations", "dpv:hasProcessing", "dpv:Processing"),
    ("legal_basis", "dpv:hasLegalBasis", "dpv:LegalBasis"),
    ("recipients", "dpv:hasRecipient", "dpv:Recipient"),
    ("storage_locations", "dpv:hasStorageCondition", "dpv:StorageLocation"),
    ("risk_references", "dpv:hasRisk", "dpv:Risk"),
    ("measure_references", "dpv:hasTechnicalOrganisationalMeasure", "dpv:TechnicalOrganisationalMeasure"),
    ("consent_references", "lh:consentReference", "prov:Entity"),
)


def _instant(value: datetime) -> dict[str, str]:
    return {"@type": "xsd:dateTime", "@value": value.astimezone(UTC).isoformat().replace("+00:00", "Z")}


class _Facts:
    def __init__(self, pin: str):
        self.pin = pin

    def node(self, kind: str, role: str, value: str) -> dict[str, Any]:
        # Private identifiers and terms never become IRIs supplied by the record.
        if not value.strip():
            raise ValueError("expected a nonblank resource fact reference")
        key = canonical_json([self.pin, role, value]).encode()
        return {"@id": "urn:long-haul:fact:" + hashlib.sha256(key).hexdigest(), "@type": kind}

    def provenance(self, policy: ResourcePolicyProfile, pins: Mapping[str, str]) -> dict[str, Any]:
        resource_id = policy.identity.resource_id
        root = self.node("prov:Entity", "resource", resource_id)
        root["lh:sourceFingerprint"] = self.pin
        parents = set(policy.derived_from)
        if policy.redacted_from is not None:
            parents.add(policy.redacted_from)
            root["lh:redactedFrom"] = self.node("prov:Entity", "resource", policy.redacted_from)
        if parents:
            root["prov:wasDerivedFrom"] = [
                {**self.node("prov:Entity", "resource", key), "lh:sourceFingerprint": pins[key]}
                for key in sorted(parents)
            ]
        if policy.provenance:
            root["prov:wasGeneratedBy"] = self.activity(policy)
        return root

    def activity(self, policy: ResourcePolicyProfile) -> dict[str, Any]:
        key = policy.identity.resource_id
        generator = next((item.activity_id for item in policy.provenance if key in item.generated), "")
        activity = reviewed_generation(policy, generator)
        if len(set(activity.used)) != len(activity.used) or activity.generated.count(key) != 1:
            raise ValueError("duplicate provenance inputs or outputs")
        result = self.node("prov:Activity", "activity", generator)
        result["lh:activityType"] = activity.activity_type
        result["prov:wasAssociatedWith"] = self.node("prov:Agent", "agent", activity.agent_id)
        if activity.used:
            result["prov:used"] = [self.node("prov:Entity", "resource", source) for source in sorted(activity.used)]
        if activity.software_reference is not None:
            result["dct:references"] = self.node("prov:Entity", "software", activity.software_reference)
        if activity.started_at:
            result["prov:startedAtTime"] = _instant(activity.started_at)
        if activity.ended_at:
            result["prov:endedAtTime"] = _instant(activity.ended_at)
        return result

    def measurement(self, index: int, item: QualityMeasurement, root: str) -> dict[str, Any]:
        result = self.node("dqv:QualityMeasurement", "measurement", str(index))
        result["dqv:computedOn"] = {"@id": root}
        result["dqv:isMeasurementOf"] = {
            **self.node("dqv:Metric", "metric", item.metric), "dct:identifier": item.metric,
        }
        result["dqv:value"] = item.value
        result["dct:source"] = self.node("prov:Entity", "evaluator", item.evaluator_reference)
        if item.measured_at:
            result["prov:generatedAtTime"] = _instant(item.measured_at)
        if item.unit is not None:
            result["lh:unit"] = item.unit
        return result

    def process(self, privacy: PrivacyProfile) -> dict[str, Any]:
        kind = "dpv:PersonalDataProcess" if privacy.data_subjects else "dpv:Process"
        result = self.node(kind, "privacy", self.pin)
        result["lh:dpvVersion"] = {"@id": STANDARDS["dpv"]}
        for field, prop, concept in _PRIVACY:
            values = getattr(privacy, field)
            for index, item in enumerate(values):
                pointer = f"/privacy/{field}/{index}"
                reference = self.node(concept, pointer, item)
                reference["lh:sourcePointer"] = pointer
                result.setdefault(prop, []).append(reference)
        if privacy.retention_until:
            duration = self.node("dpv:StorageDuration", "retention", self.pin)
            duration["@type"] = ["dpv:StorageDuration", "dpv:UntilTimeDuration"]
            duration["lh:retentionUntil"] = _instant(privacy.retention_until)
            result.setdefault("dpv:hasStorageCondition", []).append(duration)
        return result


def export_resource_facts(
    policy: ResourcePolicyProfile,
    request: ResourceUseRequest,
    *,
    expected_policy_fingerprint: str,
    source_policies: tuple[ResourcePolicyProfile, ...] = (),
    expected_source_fingerprints: Mapping[str, str] | None = None,
) -> tuple[bytes, PolicyDecision]:
    """Emit only the reviewed root's facts. Keep its authorization decision separate."""
    policy = ResourcePolicyProfile.model_validate(policy.model_dump())
    request = ResourceUseRequest.model_validate(request.model_dump())
    if expected_policy_fingerprint != policy.fingerprint:
        raise ValueError("resource facts require the reviewed root policy fingerprint")
    if (request.resource_id != policy.identity.resource_id or request.action is not ResourceAction.DERIVE
            or request.purpose != FACTS_PURPOSE or request.audience_id != "private-evaluator"):
        raise ValueError("resource facts require private derivation for this exact resource and purpose")
    sources = tuple(ResourcePolicyProfile.model_validate(source.model_dump()) for source in source_policies)
    decision = require_metadata_derivation("Resource facts", policy, request, sources, expected_source_fingerprints)
    facts = _Facts(expected_policy_fingerprint)
    root = facts.provenance(policy, decision.source_policy_fingerprints)
    if policy.privacy != PrivacyProfile():
        root["lh:recordedProcess"] = facts.process(policy.privacy)
    graph = [root]
    graph.extend(facts.measurement(i, item, root["@id"]) for i, item in enumerate(policy.quality))
    return canonical_json({"@context": _CONTEXT, "@graph": graph}).encode("utf-8") + b"\n", decision


def verify_resource_facts(
    claimed: bytes,
    policy: ResourcePolicyProfile,
    request: ResourceUseRequest,
    *,
    expected_policy_fingerprint: str,
    source_policies: tuple[ResourcePolicyProfile, ...] = (),
    expected_source_fingerprints: Mapping[str, str] | None = None,
) -> PolicyDecision:
    """Recheck current admission and exact bytes without interpreting an untrusted context."""
    expected, decision = export_resource_facts(
        policy, request, expected_policy_fingerprint=expected_policy_fingerprint,
        source_policies=source_policies, expected_source_fingerprints=expected_source_fingerprints,
    )
    if claimed != expected:
        raise ValueError("resource facts differ from the reviewed projection")
    return decision
