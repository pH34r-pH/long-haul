"""Admission tests for a deterministic, non-authorizing resource-facts export."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from long_haul.resource_policy import (
    AuthorityClass,
    PolicyDecisionStatus,
    PolicyDuty,
    PolicyRule,
    PrivacyProfile,
    ProvenanceActivity,
    QualityMeasurement,
    ResourceAction,
    ResourceIdentity,
    ResourceLifecycle,
    ResourcePolicyProfile,
    ResourceUseRequest,
)
from long_haul.resource_policy_facts import export_resource_facts, verify_resource_facts

PURPOSE = "resource-policy-facts"
CALLER = "fixture-reviewer"
NOW = datetime(2026, 12, 26, tzinfo=UTC)


def policy(resource_id, *, parents=(), lifecycle=ResourceLifecycle.ACTIVE, duties=()):
    return ResourcePolicyProfile(
        identity=ResourceIdentity(resource_id=resource_id, resource_type="fixture"),
        authority_class=AuthorityClass.EVALUATOR_EVIDENCE,
        lifecycle=lifecycle,
        policy_id=resource_id + ":policy",
        policy_assigner="fixture-controller",
        permissions=[PolicyRule(
            rule_id="derive-facts",
            actions=[ResourceAction.DERIVE],
            purposes=[PURPOSE],
            principal_ids=[CALLER],
            duties=list(duties),
        )],
        derived_from=list(parents),
    )


def request(resource_id="urn:fixture:root", **updates):
    values = {
        "request_id": "fixture-facts",
        "resource_id": resource_id,
        "action": ResourceAction.DERIVE,
        "purpose": PURPOSE,
        "caller_id": CALLER,
        "audience_id": "private-evaluator",
        "now": NOW,
    }
    return ResourceUseRequest(**{**values, **updates})


def source_pins(*profiles):
    return {item.identity.resource_id: item.fingerprint for item in profiles}


def export(root, requested=None, sources=(), pins=None):
    return export_resource_facts(
        root,
        requested or request(root.identity.resource_id),
        expected_policy_fingerprint=root.fingerprint,
        source_policies=sources,
        expected_source_fingerprints=pins,
    )


def test_exact_transitive_source_closure_is_deterministic_and_reports_allow():
    leaf = policy("urn:fixture:leaf")
    parent = policy("urn:fixture:parent", parents=[leaf.identity.resource_id])
    root = policy("urn:fixture:root", parents=[parent.identity.resource_id])
    pins = source_pins(parent, leaf)

    raw, decision = export(root, sources=(leaf, parent), pins=pins)
    again, repeated = export(
        root.model_copy(deep=True), sources=(parent, leaf), pins=pins.copy()
    )

    assert isinstance(raw, bytes) and raw
    assert raw == again
    assert decision == repeated
    assert decision.status is PolicyDecisionStatus.ALLOW
    assert decision.source_policy_fingerprints == {
        **pins,
        root.identity.resource_id: root.fingerprint,
    }


def test_parent_consent_is_required_for_fact_admission():
    duty = PolicyDuty(
        duty_id="capture-consent",
        action="confirm-consent",
        description="Synthetic parent consent requirement.",
        requires_consent=True,
    )
    parent = policy("urn:fixture:parent", duties=[duty])
    root = policy("urn:fixture:root", parents=[parent.identity.resource_id])
    pins = source_pins(parent)

    with pytest.raises(ValueError):
        export(root, sources=(parent,), pins=pins)

    use = request(root.identity.resource_id, fulfilled_duties=["capture-consent"])
    with pytest.raises(ValueError):
        export(root, requested=use, sources=(parent,), pins=pins)
    parent.privacy = PrivacyProfile(
        consent_references=["urn:private:capture"],
        basis_review={
            "review_reference": "urn:private:admission", "valid_from": NOW,
            "valid_until": NOW + timedelta(days=1), "withdrawn_at": NOW + timedelta(hours=1),
        },
    )
    with pytest.raises(ValueError):
        export(root, requested=use, sources=(parent,), pins=pins)
    pins = source_pins(parent)
    raw, decision = export(
        root,
        requested=use,
        sources=(parent,),
        pins=pins,
    )
    assert raw and b"urn:private:" not in raw
    assert decision.status is PolicyDecisionStatus.ALLOW
    later = use.model_copy(update={"now": NOW + timedelta(hours=1)})
    with pytest.raises(ValueError):
        export(root, requested=later, sources=(parent,), pins=pins)


@pytest.mark.parametrize(
    "changes",
    [
        {"action": ResourceAction.READ},
        {"purpose": "other-purpose"},
        {"audience_id": "public"},
        {"resource_id": "urn:fixture:other-root"},
    ],
)
def test_request_must_bind_exact_private_derivation_root(changes):
    leaf = policy("urn:fixture:leaf")
    parent = policy("urn:fixture:parent", parents=[leaf.identity.resource_id])
    root = policy("urn:fixture:root", parents=[parent.identity.resource_id])
    pins = source_pins(parent, leaf)
    with pytest.raises(ValueError):
        export(root, requested=request(**changes),
               sources=(parent, leaf), pins=pins)


def test_missing_or_changed_policy_and_source_pins_fail_closed():
    parent = policy("urn:fixture:parent")
    root = policy("urn:fixture:root", parents=[parent.identity.resource_id])

    with pytest.raises(ValueError):
        export(root, sources=(parent,), pins={})
    with pytest.raises(ValueError):
        export(root, sources=(), pins={})
    with pytest.raises(ValueError):
        export(root, sources=(parent, parent), pins=source_pins(parent))

    changed_root = root.model_copy(deep=True)
    changed_root.policy_id = "changed-still-permitted"
    with pytest.raises(ValueError):
        export_resource_facts(
            changed_root,
            request(changed_root.identity.resource_id),
            expected_policy_fingerprint=root.fingerprint,
            source_policies=(parent,),
            expected_source_fingerprints=source_pins(parent),
        )

    changed_parent = parent.model_copy(deep=True)
    changed_parent.policy_id = "parent-still-permitted"
    with pytest.raises(ValueError):
        export(root, sources=(changed_parent,), pins=source_pins(parent))


@pytest.mark.parametrize(
    "lifecycle",
    [
        ResourceLifecycle.STALE,
        ResourceLifecycle.RETRACTED,
        ResourceLifecycle.EXPIRED,
        ResourceLifecycle.UNKNOWN,
    ],
)
def test_nonactive_or_unknown_root_cannot_be_exported(lifecycle):
    root = policy("urn:fixture:root", lifecycle=lifecycle)
    with pytest.raises(ValueError):
        export(root)


def rich_profile():
    parent = policy("urn:private:parent", parents=["urn:private:leaf"])
    leaf = policy("urn:private:leaf")
    redacted = policy("urn:private:redacted")
    root = policy("urn:private:root", parents=[parent.identity.resource_id])
    root.redacted_from = redacted.identity.resource_id
    parent.quality = [QualityMeasurement(metric="parent-only", value=True, evaluator_reference="other")]
    generator = ProvenanceActivity(
        activity_id="urn:private:derive", activity_type="redaction",
        agent_id="urn:private:agent", software_reference="urn:private:software",
        generated=[root.identity.resource_id], used=[parent.identity.resource_id, root.redacted_from],
        started_at=NOW, ended_at=NOW,
    )
    root.provenance = [
        generator.model_copy(update={"activity_id": "other", "generated": ["another"], "activity_type": "hidden"}),
        generator,
    ]
    root.quality = [
        QualityMeasurement(metric="review:score", value=value, evaluator_reference="urn:private:reader",
                           unit="fixture", measured_at=NOW)
        for value in (True, 1.5, "dpv:Consent")
    ]
    root.privacy = PrivacyProfile(
        data_categories=["urn:private:category"], data_subjects=["urn:private:person"],
        purposes=[PURPOSE], processing_operations=["dpv:Collect"], legal_basis=["urn:private:basis"],
        basis_review={
            "review_reference": "urn:private:admission", "valid_from": NOW,
            "valid_until": NOW + timedelta(days=32),
        },
        recipients=["urn:private:recipient"], storage_locations=["urn:private:storage"],
        retention_until=datetime(2027, 1, 25, tzinfo=UTC),
        risk_references=["urn:private:risk"], measure_references=["urn:private:measure"],
        consent_references=["urn:private:consent", "urn:private:second", "urn:private:consent"],
    )
    return root, (parent, redacted, leaf)


def read_graph():
    rdf = pytest.importorskip("rdflib", reason="install policy test requirements")
    root, sources = rich_profile()
    raw, _ = export(root, sources=sources, pins=source_pins(*sources))
    assert raw.endswith(b"\n") and isinstance(json.loads(raw)["@context"], dict)
    for forbidden in (b"urn:private:", b"parent-only", b"hidden", b"dpv:Collect", b"odrl:", CALLER.encode()):
        assert forbidden not in raw
    graph = rdf.Graph().parse(data=raw, format="json-ld")
    lh = rdf.Namespace("https://ph34r.dev/ns/long-haul/")
    entity, = graph.subjects(lh.sourceFingerprint, rdf.Literal(root.fingerprint))
    return rdf, graph, lh, entity, sources


def test_provenance_binds_only_the_reviewed_generator_and_direct_sources():
    rdf, graph, lh, entity, sources = read_graph()
    prov = rdf.Namespace("http://www.w3.org/ns/prov#")
    activity, = graph.subjects(rdf.RDF.type, prov.Activity)
    assert (entity, prov.wasGeneratedBy, activity) in graph
    assert (graph.value(activity, prov.wasAssociatedWith), rdf.RDF.type, prov.Agent) in graph
    assert graph.value(activity, prov.startedAtTime).toPython() == NOW
    assert graph.value(activity, prov.endedAtTime).toPython() == NOW
    parents = set(graph.objects(entity, prov.wasDerivedFrom))
    assert set(graph.objects(activity, prov.used)) == parents
    assert {str(graph.value(item, lh.sourceFingerprint)) for item in parents} == {
        source.fingerprint for source in sources[:2]
    }
    redacted = graph.value(entity, lh.redactedFrom)
    assert redacted in parents
    assert str(graph.value(redacted, lh.sourceFingerprint)) == sources[1].fingerprint
    assert not list(graph.subjects(lh.sourceFingerprint, rdf.Literal(sources[2].fingerprint)))


def test_quality_links_a_typed_metric_and_preserves_distinct_literal_types():
    rdf, graph, lh, entity, _ = read_graph()
    dqv = rdf.Namespace("http://www.w3.org/ns/dqv#")
    records = list(graph.subjects(rdf.RDF.type, dqv.QualityMeasurement))
    assert len(records) == 3
    metric, = graph.subjects(rdf.RDF.type, dqv.Metric)
    assert str(graph.value(metric, rdf.DCTERMS.identifier)) == "review:score"
    assert {graph.value(item, dqv.value).toPython() for item in records} == {True, 1.5, "dpv:Consent"}
    assert {type(graph.value(item, dqv.value).toPython()) for item in records} == {bool, float, str}
    for item in records:
        assert graph.value(item, dqv.computedOn) == entity
        assert graph.value(item, dqv.isMeasurementOf) == metric
        assert isinstance(graph.value(item, rdf.DCTERMS.source), rdf.URIRef)
        assert str(graph.value(item, lh.unit)) == "fixture"


def test_privacy_is_recorded_as_typed_facts_without_granting_consent():
    rdf, graph, lh, entity, _ = read_graph()
    dpv = rdf.Namespace("https://w3id.org/dpv#")
    process, = graph.subjects(rdf.RDF.type, dpv.PersonalDataProcess)
    assert graph.value(entity, lh.recordedProcess) == process
    assert str(graph.value(process, lh.dpvVersion)) == "https://w3id.org/dpv/2.0"
    for prop, concept in (
        (dpv.hasData, dpv.Data), (dpv.hasDataSubject, dpv.DataSubject),
        (dpv.hasPurpose, dpv.Purpose), (dpv.hasProcessing, dpv.Processing),
        (dpv.hasLegalBasis, dpv.LegalBasis), (dpv.hasRecipient, dpv.Recipient),
        (dpv.hasRisk, dpv.Risk), (dpv.hasTechnicalOrganisationalMeasure, dpv.TechnicalOrganisationalMeasure),
    ):
        node, = graph.objects(process, prop)
        assert isinstance(node, rdf.URIRef) and (node, rdf.RDF.type, concept) in graph
    conditions = set(graph.objects(process, dpv.hasStorageCondition))
    duration, = graph.subjects(rdf.RDF.type, dpv.StorageDuration)
    location, = graph.subjects(rdf.RDF.type, dpv.StorageLocation)
    assert conditions == {location, duration}
    assert (duration, rdf.RDF.type, dpv.UntilTimeDuration) in graph
    assert graph.value(duration, lh.retentionUntil).toPython() == datetime(2027, 1, 25, tzinfo=UTC)
    assert len(set(graph.objects(process, lh.consentReference))) == 3
    assert not list(graph.subjects(rdf.RDF.type, dpv.Consent))


def test_private_reader_joins_each_opaque_reference_to_the_pinned_policy():
    rdf, graph, lh, entity, _ = read_graph()
    dpv = rdf.Namespace("https://w3id.org/dpv#")
    process = graph.value(entity, lh.recordedProcess)
    root, _ = rich_profile()
    assert str(graph.value(entity, lh.sourceFingerprint)) == root.fingerprint
    snapshot = root.model_dump(mode="json", exclude_none=True)
    bindings = {
        dpv.hasData: "data_categories", dpv.hasDataSubject: "data_subjects",
        dpv.hasPurpose: "purposes", dpv.hasProcessing: "processing_operations",
        dpv.hasLegalBasis: "legal_basis", dpv.hasRecipient: "recipients",
        dpv.hasStorageCondition: "storage_locations", dpv.hasRisk: "risk_references",
        dpv.hasTechnicalOrganisationalMeasure: "measure_references", lh.consentReference: "consent_references",
    }
    for prop, field in bindings.items():
        values = {}
        for node in graph.objects(process, prop):
            if (node, rdf.RDF.type, dpv.StorageDuration) in graph:
                continue
            pointer, = graph.objects(node, lh.sourcePointer)
            prefix, section, key, index = str(pointer).split("/")
            assert (prefix, section, key) == ("", "privacy", field)
            values[int(index)] = snapshot[section][key][int(index)]
        assert values == dict(enumerate(snapshot["privacy"][field]))


@pytest.mark.parametrize("change", ["missing", "duplicate", "wrong", "repeated", "self", "duplicate-id"])
def test_generator_must_bind_exact_immediate_sources(change):
    root, sources = rich_profile()
    other, generator = root.provenance
    if change == "missing":
        generator.generated = []
    elif change == "duplicate":
        other.generated = list(generator.generated)
    elif change == "wrong":
        generator.used.pop()
    elif change == "repeated":
        generator.used.append(generator.used[0])
    elif change == "self":
        generator.used.append(root.identity.resource_id)
    else:
        other.activity_id = generator.activity_id
    with pytest.raises(ValueError, match="activity|provenance"):
        export(root, sources=sources, pins=source_pins(*sources))


def test_no_inferred_subjects_or_permissions_and_no_context_substitution():
    root = policy("urn:fixture:root")
    minimal, _ = export(root)
    assert len(json.loads(minimal)["@graph"]) == 1
    assert b"lh:recordedProcess" not in minimal and b"prov:Activity" not in minimal
    root.privacy = PrivacyProfile(processing_operations=["https://example.invalid/context"])
    raw, _ = export(root)
    assert b"dpv:Process" in raw and b"dpv:PersonalDataProcess" not in raw
    assert b"example.invalid" not in raw and b"odrl" not in raw
    root.privacy.data_subjects = [" "]
    with pytest.raises(ValueError, match="nonblank"):
        export(root)


@pytest.mark.parametrize("index", [None, 0, 1, 2])
def test_pending_deletion_on_any_source_blocks_export(index):
    root, sources = rich_profile()
    (root if index is None else sources[index]).privacy.deletion_required = True
    with pytest.raises(ValueError, match="denied: DENY"):
        export(root, sources=sources, pins=source_pins(*sources))


def test_expired_parent_and_unrelated_or_cyclic_ancestry_are_refused():
    root, sources = rich_profile()
    leaf = sources[-1]
    leaf.privacy.retention_until = NOW
    with pytest.raises(ValueError, match="denied"):
        export(root, sources=sources, pins=source_pins(*sources))
    leaf.privacy.retention_until = None
    extra = (*sources, policy("unrelated"))
    with pytest.raises(ValueError, match="closure"):
        export(root, sources=extra, pins=source_pins(*extra))
    leaf.derived_from = [sources[0].identity.resource_id]
    with pytest.raises(ValueError, match="cycle"):
        export(root, sources=sources, pins=source_pins(*sources))


def test_reader_rechecks_exact_bytes_and_current_admission_without_loading_contexts():
    root, sources = rich_profile()
    pins = source_pins(*sources)
    raw, original = export(root, sources=sources, pins=pins)

    def verify(data, now=NOW):
        return verify_resource_facts(
            data, root, request(root.identity.resource_id, now=now), expected_policy_fingerprint=root.fingerprint,
            source_policies=sources, expected_source_fingerprints=pins,
        )

    assert verify(raw) == original
    for altered in (
        raw.rstrip(), raw.replace(b"review:score", b"changed"), raw.replace(b"1.5", b"2.5"),
        raw.replace(b"dpv:LegalBasis", b"dpv:Consent"), b'{"@context":"https://example.invalid/"}',
    ):
        with pytest.raises(ValueError, match="differ from the reviewed projection"):
            verify(altered)
    with pytest.raises(ValueError, match="denied: EXPIRED"):
        verify(raw, root.privacy.retention_until)
