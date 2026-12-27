"""Read a synthetic compact record through standard RDF tools, independent of the importer."""

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from long_haul.resource_policy import PrivacyBasisReview, ResourcePolicyProfile
from long_haul.resource_policy_interchange import (
    export_policy_jsonld,
    import_policy_jsonld,
)

rdflib = pytest.importorskip("rdflib", reason="install policy test requirements")
compare = pytest.importorskip("rdflib.compare", reason="install policy test requirements")
EXAMPLE = Path(__file__).resolve().parents[1] / "contracts/resource-policy/example-memory.yaml"
LH = rdflib.Namespace("https://ph34r.dev/ns/long-haul/")
DCT = rdflib.Namespace("http://purl.org/dc/terms/")
REVIEWED = "resource-policy-v1:26b068b289a51e3332ff1c5191a4a6ccae384050d020f3e4e0021d1cb7bc6084"


@pytest.fixture
def reviewed_policy():
    authored = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    authored["privacy"]["risk_references"] = []
    authored["privacy"]["measure_references"] = []
    authored["derived_from"] = ["urn:fixture:source-b", "urn:fixture:source-a"]
    authored["quality"].append({
        "metric": "coverage-ratio", "value": 0.375, "unit": "ratio",
        "evaluator_reference": "urn:fixture:coverage",
    })
    return ResourcePolicyProfile.model_validate(authored)


def _read_fixture_value(graph, node):
    """Follow RDF lists and blank nodes in this closed fixture. Never read a URL."""
    if isinstance(node, rdflib.Literal):
        return node.toPython()
    if node == rdflib.RDF.nil or (node, rdflib.RDF.first, None) in graph:
        return [_read_fixture_value(graph, value) for value in graph.items(node)]
    assert isinstance(node, rdflib.BNode)
    return _read_fixture_fields(graph, node)


def _read_fixture_fields(graph, node):
    fields = {}
    for predicate, value in graph.predicate_objects(node):
        if predicate == rdflib.RDF.type:
            assert value == LH.ResourcePolicyRecord
            continue
        if predicate == DCT.conformsTo:
            assert isinstance(value, rdflib.URIRef)
            name, decoded = "profile_id", str(value)
        else:
            assert str(predicate).startswith(str(LH))
            name = str(predicate).removeprefix(str(LH))
            decoded = _read_fixture_value(graph, value)
        assert name not in fields
        fields[name] = decoded
    return fields


def _read_graph(encoded):
    graph = rdflib.Graph().parse(data=encoded, format="json-ld")
    reparsed = rdflib.Graph().parse(data=graph.serialize(format="nt"), format="nt")
    assert compare.isomorphic(graph, reparsed)
    record, = reparsed.subjects(rdflib.RDF.type, LH.ResourcePolicyRecord)
    fields = _read_fixture_fields(reparsed, record)
    claimed = fields.pop("fingerprint")
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return record, fields, claimed, digest


def test_standard_rdf_consumer_preserves_complete_reviewed_policy(reviewed_policy):
    record, fields, claimed, digest = _read_graph(export_policy_jsonld(reviewed_policy))
    assert fields == reviewed_policy.model_dump(mode="json", exclude_none=True)
    assert claimed == REVIEWED == reviewed_policy.fingerprint == f"resource-policy-v1:{digest}"
    assert record == rdflib.URIRef(f"{reviewed_policy.profile_id}/record/{digest}")
    assert fields["privacy"]["risk_references"] == []
    assert fields["privacy"]["deletion_required"] is True
    assert fields["quality"][-1]["value"] == 0.375
    assert fields["permissions"][0]["actions"] == ["index", "search"]
    assert fields["permissions"][1]["duties"][0]["requires_consent"] is True


def test_joint_review_round_trip_preserves_scope_and_withdrawal(reviewed_policy):
    reviewed_policy.privacy.basis_review = PrivacyBasisReview.model_validate({
        "review_reference": "urn:fixture:decision",
        "valid_from": "2026-12-15T00:00:00-08:00",
        "valid_until": "2027-01-01T00:00:00Z",
        "withdrawn_at": "2026-12-26T00:00:00Z",
    })
    _, fields, claimed, digest = _read_graph(export_policy_jsonld(reviewed_policy))
    assert fields == reviewed_policy.model_dump(mode="json", exclude_none=True)
    assert claimed == reviewed_policy.fingerprint == f"resource-policy-v1:{digest}"
    assert claimed != REVIEWED


@pytest.mark.parametrize("field", ["actions", "lineage", "consent"])
def test_rdf_readback_detects_changes_under_an_old_fingerprint(reviewed_policy, field):
    changed = json.loads(export_policy_jsonld(reviewed_policy))
    if field == "actions":
        changed["permissions"][0]["actions"].reverse()
    elif field == "lineage":
        changed["derived_from"].reverse()
    else:
        changed["permissions"][1]["duties"][0]["requires_consent"] = False
    encoded = json.dumps(changed)
    record, _, claimed, digest = _read_graph(encoded)
    assert claimed == REVIEWED
    assert claimed != f"resource-policy-v1:{digest}"
    assert record != rdflib.URIRef(f"{reviewed_policy.profile_id}/record/{digest}")
    with pytest.raises(ValueError, match="canonical record"):
        import_policy_jsonld(encoded, expected_fingerprint=REVIEWED)
