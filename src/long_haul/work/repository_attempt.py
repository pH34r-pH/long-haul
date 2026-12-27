"""Read back an independent evaluation for a retained repository attempt."""

from __future__ import annotations

from .contracts import WorkContract, WorkEvaluation
from .harness import HarnessResult
from .repository_evaluation_models import (
    RepositoryEvaluationProfileV1,
    RepositoryEvidencePacketV1,
    evaluate_repository_packet,
)
from .repository_models import DigestReference


def readback_repository_attempt(
    contract: WorkContract,
    profile: RepositoryEvaluationProfileV1,
    result: HarnessResult,
    packet: RepositoryEvidencePacketV1,
    *,
    expected_result_fingerprint: str,
    expected_packet_fingerprint: str,
) -> WorkEvaluation:
    """Recompute acceptance from independently retained pins.

    Use the semantic trace verifier to obtain a result when reading retained JSONL.
    The evaluator packet remains an independent record; a settled harness carries
    no acceptance decision of its own.
    """
    result = HarnessResult.model_validate(result.model_dump())
    packet = RepositoryEvidencePacketV1.model_validate(packet.model_dump())
    if (
        result.fingerprint != expected_result_fingerprint
        or packet.fingerprint != expected_packet_fingerprint
    ):
        raise ValueError(
            "repository attempt readback differs from the retained evidence pins"
        )
    result.attempt.check_contract(contract)
    if result.terminal != "settled" or result.candidate_disposition != "frozen":
        raise ValueError(
            "repository evaluation readback requires a settled frozen candidate"
        )
    expected = DigestReference(
        reference="artifact:frozen-worker-candidate",
        digest=packet.candidate.fingerprint,
    )
    if (
        result.candidate != expected
        or packet.evidence.attempt_id != result.attempt.attempt_id
        or packet.evidence.contract_id != contract.contract_id
    ):
        raise ValueError(
            "repository evaluator packet belongs to a different attempt or candidate"
        )
    return evaluate_repository_packet(contract, packet, packet.candidate, profile)
