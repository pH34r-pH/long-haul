"""Independent read-only acceptance evaluation bound to exact candidate artifacts."""
from __future__ import annotations

from enum import Enum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .contracts import (
    EvidenceState,
    PredicateEvidence,
    WorkContract,
    WorkEvaluation,
    evaluate_work,
    work_contract_fingerprint,
)

EVIDENCE_PACKET_SCHEMA_VERSION = 2


class EvaluationAuthority(str, Enum):
    READ_ONLY = "read_only"


class CandidateArtifact(BaseModel):
    fingerprint: str = Field(min_length=1)
    reference: str = Field(min_length=1)


class EvaluatorIdentity(BaseModel):
    evaluator_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    runtime: str = Field(min_length=1)


class CheckRecord(BaseModel):
    predicate_id: str = Field(min_length=1)
    command: list[str] = Field(default_factory=list)
    state: EvidenceState
    detail: str = ""


class EvidencePacket(BaseModel):
    packet_id: str = Field(min_length=1)
    contract_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    candidate: CandidateArtifact
    evaluator: EvaluatorIdentity
    authority: Literal[EvaluationAuthority.READ_ONLY] = EvaluationAuthority.READ_ONLY
    checks: list[CheckRecord] = Field(default_factory=list)
    verified: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    regressions: list[str] = Field(default_factory=list)
    schema_version: Literal[1] = 1

    @field_validator("checks")
    @classmethod
    def _distinct(cls, checks: list[CheckRecord]) -> list[CheckRecord]:
        if len({check.predicate_id for check in checks}) != len(checks):
            raise ValueError("evidence predicate ids must be unique within an attempt")
        return checks

    def unique_checks(self) -> EvidencePacket:
        self._distinct(self.checks)
        return self

    def predicate_evidence(self) -> list[PredicateEvidence]:
        return [
            PredicateEvidence(
                predicate_id=check.predicate_id,
                state=check.state,
                source=f"evidence:{self.packet_id}",
                detail=check.detail,
                artifact_fingerprint=self.candidate.fingerprint,
            )
            for check in self.checks
        ]


class EvidencePacketV2(EvidencePacket):
    """Generic checks against one frozen contract and a stable candidate."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[2] = EVIDENCE_PACKET_SCHEMA_VERSION
    contract_fingerprint: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    final_fingerprint: str = Field(min_length=1)


def read_evidence_packet(value: dict) -> EvidencePacket:
    """Read historical packets without inventing a contract binding for them."""
    model = EvidencePacketV2 if value.get("schema_version") == 2 else EvidencePacket
    return model.model_validate(value)


class ReadOnlyEvaluationTarget(Protocol):
    @property
    def fingerprint(self) -> str: ...

    def inspect(self, path: str) -> str: ...

    def run_check(self, command: list[str]) -> tuple[EvidenceState, str]: ...


class EvaluationRunner:
    """Runs contract predicates against an interface with no mutation method."""

    def __init__(self, target: ReadOnlyEvaluationTarget, evaluator: EvaluatorIdentity):
        self.target = target
        self.evaluator = evaluator

    def evaluate(
        self,
        contract: WorkContract,
        attempt_id: str,
        packet_id: str,
        candidate_reference: str,
    ) -> tuple[EvidencePacketV2, WorkEvaluation]:
        snapshot = WorkContract.model_validate(contract.model_dump())
        if conflict := snapshot.action_conflict():
            raise ValueError(conflict)
        digest = work_contract_fingerprint(snapshot)
        evaluator = EvaluatorIdentity.model_validate(self.evaluator.model_dump())
        fingerprint = self.target.fingerprint
        checks: list[CheckRecord] = []
        for predicate in snapshot.success_predicates:
            if predicate.evaluator_reference is not None:
                state, detail = EvidenceState.UNKNOWN, "predicate requires the admitted repository evaluator"
            elif predicate.command:
                state, detail = self.target.run_check(predicate.command.copy())
            elif predicate.artifact_path:
                try:
                    self.target.inspect(predicate.artifact_path)
                    state, detail = EvidenceState.PASS, "artifact present and inspectable"
                except (FileNotFoundError, PermissionError) as exc:
                    state, detail = EvidenceState.FAIL, str(exc)
            else:
                state, detail = EvidenceState.UNKNOWN, "predicate has no evaluator action"
            checks.append(CheckRecord(predicate_id=predicate.predicate_id, command=predicate.command, state=state, detail=detail))
        packet = EvidencePacketV2(
            packet_id=packet_id,
            contract_id=snapshot.contract_id,
            contract_fingerprint=digest,
            final_fingerprint=self.target.fingerprint,
            attempt_id=attempt_id,
            candidate=CandidateArtifact(fingerprint=fingerprint, reference=candidate_reference),
            evaluator=evaluator,
            checks=checks,
            verified=[item.predicate_id for item in checks if item.state is EvidenceState.PASS],
            unresolved=[item.predicate_id for item in checks if item.state is EvidenceState.UNKNOWN],
        )
        return packet, evaluate_packet(
            contract, packet, fingerprint, expected_evaluator=self.evaluator, expected_attempt_id=attempt_id,
        )


def evaluate_packet(
    contract: WorkContract, packet: EvidencePacket, candidate_fingerprint: str, *,
    expected_evaluator: EvaluatorIdentity | None = None, expected_attempt_id: str | None = None,
) -> WorkEvaluation:
    """Require independently known acceptance context. Unbound records remain readable."""
    contract = WorkContract.model_validate(contract.model_dump())
    packet = read_evidence_packet(packet.model_dump())
    if packet.contract_id != contract.contract_id:
        raise ValueError("evidence packet belongs to a different work contract")
    evidence = packet.predicate_evidence()
    reason = _binding_error(contract, packet, candidate_fingerprint, expected_evaluator, expected_attempt_id)
    if reason:
        return WorkEvaluation(contract_id=contract.contract_id, disposition="INCOMPLETE",
                              evidence=evidence, reasons=["stale evidence: " + reason])
    return evaluate_work(contract, evidence)


def _binding_error(contract, packet, fingerprint, evaluator, attempt_id):
    if not isinstance(packet, EvidencePacketV2):
        return "legacy packet lacks contract binding"
    if packet.contract_fingerprint != work_contract_fingerprint(contract):
        return "work contract changed"
    if packet.candidate.fingerprint != fingerprint or packet.final_fingerprint != fingerprint:
        return "candidate fingerprint changed"
    if packet.evaluator != evaluator or packet.attempt_id != attempt_id:
        return "missing or mismatched evaluator or attempt"
    return _check_record_error(contract, packet)


def _check_record_error(contract: WorkContract, packet: EvidencePacketV2) -> str | None:
    predicates = {p.predicate_id: p for p in contract.success_predicates}
    if {item.predicate_id for item in packet.checks} != predicates.keys():
        return "predicate set changed"
    for check in packet.checks:
        predicate = predicates[check.predicate_id]
        if check.command != predicate.command:
            return "command does not match contract"
        if predicate.evaluator_reference is not None and check.state is not EvidenceState.UNKNOWN:
            return "predicate requires the admitted repository evaluator"
    if (packet.verified != [c.predicate_id for c in packet.checks if c.state is EvidenceState.PASS]
            or packet.unresolved != [c.predicate_id for c in packet.checks if c.state is EvidenceState.UNKNOWN]):
        return "summary contradicts checks"
    return None


def reopen_regressions(previous: EvidencePacket, current: EvidencePacket) -> EvidencePacket:
    """Mark predicates that were verified previously but fail on the new candidate."""
    if (previous.contract_id != current.contract_id
            or getattr(previous, "contract_fingerprint", None) != getattr(current, "contract_fingerprint", None)):
        raise ValueError("cannot compare regressions across different work contracts")
    previous_pass = {item.predicate_id for item in previous.checks if item.state is EvidenceState.PASS}
    current_fail = {item.predicate_id for item in current.checks if item.state is EvidenceState.FAIL}
    current.regressions = sorted(previous_pass & current_fail)
    return current
