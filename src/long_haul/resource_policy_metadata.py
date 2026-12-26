"""Shared source-policy checks for reviewed metadata exports."""

from __future__ import annotations

from collections.abc import Mapping
from graphlib import CycleError, TopologicalSorter

from .resource_policy import (
    PolicyDecision,
    PolicyDecisionStatus,
    ResourcePolicyEvaluator,
    ResourcePolicyProfile,
    ResourceUseRequest,
)


def _parents(policy: ResourcePolicyProfile) -> set[str]:
    parents = set(policy.derived_from)
    if policy.redacted_from:
        parents.add(policy.redacted_from)
    return parents


def _review_sources(
    projection: str,
    policy: ResourcePolicyProfile,
    sources: tuple[ResourcePolicyProfile, ...],
    expected: Mapping[str, str],
) -> tuple[ResourcePolicyProfile, ...]:
    root = policy.identity.resource_id
    snapshots = tuple(source.model_copy(deep=True) for source in sources)
    fingerprints = {source.identity.resource_id: source.fingerprint for source in snapshots}
    if len(fingerprints) != len(snapshots) or root in fingerprints or fingerprints != expected:
        raise ValueError(f"{projection} source policies differ from the reviewed fingerprint set")

    graph = {record.identity.resource_id: _parents(record) for record in (policy, *snapshots)}
    if set().union(*graph.values()) != set(fingerprints):
        raise ValueError(f"{projection} requires the exact available source policy closure")
    # In an acyclic graph this leaves the reviewed resource as the only root.
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError(f"{projection} source policy closure contains a cycle") from exc
    return tuple(sorted(snapshots, key=lambda source: source.identity.resource_id))


def require_metadata_derivation(
    projection: str,
    policy: ResourcePolicyProfile,
    request: ResourceUseRequest,
    source_policies: tuple[ResourcePolicyProfile, ...],
    expected_source_fingerprints: Mapping[str, str] | None,
) -> PolicyDecision:
    """Check the reviewed ancestry after the exporter has bound its exact root and purpose."""
    sources = _review_sources(projection, policy, source_policies, expected_source_fingerprints or {})
    evaluator = ResourcePolicyEvaluator()
    if sources:
        decision = evaluator.evaluate_all(
            (policy, *sources), lambda resource_id: request.model_copy(update={"resource_id": resource_id}),
        )
    else:
        decision = evaluator.evaluate(policy, request)
    if decision.status is not PolicyDecisionStatus.ALLOW:
        raise ValueError(f"{projection} metadata derivation denied: {decision.status.value}")
    return decision
