"""Translate independently pinned repository evaluation into objection evidence.

The host, not a worker or model, must supply the reviewed objects and retained
pins. This pure translation neither authenticates an actor nor writes a decision.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..work.contracts import EvidenceState, WorkContract, WorkDisposition
from ..work.harness import HarnessResult
from ..work.repository_attempt import readback_repository_attempt
from ..work.repository_evaluation_models import (
    RepositoryEvaluationProfileV1,
    RepositoryEvidencePacketV1,
)
from .objections import AssessObjectionCommand


@dataclass(frozen=True)
class RepositoryEvidenceBinding:
    contract: WorkContract
    profile: RepositoryEvaluationProfileV1
    result: HarnessResult
    packet: RepositoryEvidencePacketV1
    expected_result_fingerprint: str
    expected_packet_fingerprint: str


@dataclass(frozen=True)
class RepositoryResolutionGrant:
    """Trusted-host configuration; never construct from model-controlled inputs."""
    decision_id: str
    objection_id: str
    resolver_crew_id: str
    authority_scope: str
    predicate_id: str
    evidence: RepositoryEvidenceBinding


def repository_assessment(
    binding: RepositoryEvidenceBinding,
    *,
    objection_id: str,
    expected_revision: int,
    predicate_id: str,
) -> AssessObjectionCommand:
    """Build an assessment only from a complete, independently pinned readback."""
    evaluation = readback_repository_attempt(
        binding.contract, binding.profile, binding.result, binding.packet,
        expected_result_fingerprint=binding.expected_result_fingerprint,
        expected_packet_fingerprint=binding.expected_packet_fingerprint,
    )
    if evaluation.disposition != WorkDisposition.ACCEPTED:
        raise ValueError("repository evaluation is not accepted")
    if predicate_id not in {predicate.predicate_id for predicate in binding.contract.success_predicates}:
        raise ValueError("predicate is not a contract success predicate")
    matches = [item for item in evaluation.evidence if item.predicate_id == predicate_id]
    if len(matches) != 1 or matches[0].state != EvidenceState.PASS:
        raise ValueError("predicate has no unique passing evidence")
    return AssessObjectionCommand(
        objection_id=objection_id, expected_revision=expected_revision,
        evidence_ref=f"repository-evidence:{binding.expected_packet_fingerprint}",
        predicate_id=predicate_id, outcome="satisfied",
    )
