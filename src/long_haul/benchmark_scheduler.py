"""Replay a completed benchmark matrix through the topology-aware scheduler."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict, Unpack

from .benchmarks import BenchmarkObservation
from .benchmarks.store import Workload
from .models import ExecutionMode, InferenceProfile, ModelArtifact
from .registry import load_vessel
from .runtime import (
    ProfileValidation,
    RuntimeIdentity,
    ValidationDepth,
    ValidationState,
)
from .scheduler import CandidateResult, MissionRequirements, Scheduler


class _MatrixReplayScheduler(Scheduler):
    """Describe throughput as recorded when the requested cache state is unspecified."""

    _historical_replay = True


def _load_observations(path: str | Path, workload: str | None) -> list[BenchmarkObservation]:
    values = [
        BenchmarkObservation.model_validate_json(line)
        for line in Path(path).read_text().splitlines()
        if line.strip()
    ]
    if workload is not None:
        values = [value for value in values if value.workload.name == workload]
    return values


def _profiles_and_validations(
    matrix: dict[str, object],
) -> tuple[list[InferenceProfile], list[ProfileValidation]]:
    profiles: list[InferenceProfile] = []
    validations: list[ProfileValidation] = []
    for record in matrix.get("profiles", []):
        if not isinstance(record, dict):
            continue
        profiles.append(InferenceProfile.model_validate(record["profile"]))
        measured = record.get("measured_validation")
        if measured is not None:
            validations.append(ProfileValidation.model_validate(measured))
    return profiles, validations


def _contract_runtime(record: dict[str, Any]) -> RuntimeIdentity:
    if set(record) - {"runtime_id", "version", "build_id", "backends", "source_commit",
                      "binary_sha256", "cuda_architectures", "identity_depth"}:
        raise ValueError("unsupported fields in historical runtime identity")
    return RuntimeIdentity(
        runtime_id=record["runtime_id"],
        version=record.get("version"),
        build_id=record.get("build_id"),
        backends=record.get("backends", []),
        capabilities={
            "source_commit": record.get("source_commit", ""),
            "binary_sha256": record.get("binary_sha256", ""),
            "cuda_architectures": record.get("cuda_architectures", ""),
        },
    )


def _contract_profile(record: dict[str, Any], artifact: ModelArtifact) -> InferenceProfile:
    if set(record) - {"id", "runtime_id", "strategy", "resources", "options", "schema_version", "validation"}:
        raise ValueError("unsupported fields in historical runtime profile")
    return InferenceProfile(
        id=record["id"],
        runtime_id=record["runtime_id"],
        strategy=record["strategy"],
        artifact=artifact,
        participating_resources=record["resources"],
        options=record.get("options", {}),
        schema_version=record.get("schema_version", 1),
    )


def _contract_validation(
    record: dict[str, Any],
    profile: InferenceProfile,
    runtime: RuntimeIdentity,
) -> ProfileValidation:
    details = record.get("validation", {})
    # A v1 handoff is historical evidence. Never issue today's verification
    # timestamp or a new full profile fingerprint on its behalf.
    if set(details) - {"state", "depth", "measured_runs", "provenance", "timestamp"}:
        raise ValueError("unsupported fields in historical profile validation")
    return ProfileValidation(
        runtime=runtime,
        profile_id=profile.id,
        artifact_key=profile.artifact.key,
        resources=profile.participating_resources,
        strategy=profile.strategy,
        options=profile.options,
        state=ValidationState(details["state"]),
        depth=ValidationDepth(details.get("depth", "BENCHMARK")),
        rationale=f"measured runtime-profile contract; {details.get('measured_runs', 0)} runs",
        provenance=details.get("provenance", "measured"),
        timestamp=details.get("timestamp"),
    )


def _validate_contract(contract: dict[str, Any]) -> None:
    if contract.get("schema") != "long-haul-runtime-profile/v1":
        raise ValueError("unsupported runtime profile contract")
    qualification = contract.get("qualification", {})
    if qualification.get("hardware_qualified") is not False:
        raise ValueError("runtime profile contract must preserve hardware_qualified=false")
    if qualification.get("authorization") != "operator-risk-accepted-unqualified":
        raise ValueError("runtime profile contract authorization is not accepted")


def _contract_artifact(record: dict[str, Any]) -> ModelArtifact:
    if set(record) - {"foundation", "revision", "quantization"}:
        raise ValueError("unsupported fields in historical runtime artifact")
    return ModelArtifact.model_validate(record)


def _contract_entries(
    records: list[dict[str, Any]],
    artifact: ModelArtifact,
    runtime: RuntimeIdentity,
) -> tuple[list[InferenceProfile], list[ProfileValidation]]:
    profiles = [_contract_profile(record, artifact) for record in records]
    validations = [
        _contract_validation(record, profile, runtime)
        for record, profile in zip(records, profiles, strict=True)
    ]
    return profiles, validations


def load_profile_contract(
    path: str | Path,
) -> tuple[list[InferenceProfile], list[ProfileValidation]]:
    """Load a measured runtime-profile handoff into scheduler-native models."""
    contract: dict[str, Any] = json.loads(Path(path).read_text())
    _validate_contract(contract)
    runtime = _contract_runtime(contract["runtime"])
    artifact = _contract_artifact(contract["model"])
    return _contract_entries(contract.get("profiles", []), artifact, runtime)


def _local_candidates(
    scheduler: Scheduler,
    mission: MissionRequirements,
    profiles: list[InferenceProfile],
) -> list[CandidateResult]:
    by_id = {}
    for profile in profiles:
        if by_id.setdefault(profile.id, profile).identity != profile.identity:
            raise ValueError(f"duplicate profile id with different definitions: {profile.id!r}")
    return [
        scheduler.evaluate(mission, plan, by_id[plan.inference_profile_id])
        for plan in scheduler.generate(by_id.values(), crew=mission.crew)
        if plan.mode is ExecutionMode.LOCAL
    ]


def _candidate_record(candidate: CandidateResult) -> dict[str, object]:
    return {
        "plan": candidate.plan.model_dump(mode="json"),
        "eligible": candidate.eligible,
        "reasons": candidate.reasons,
        "rank": candidate.rank,
        "evidence_id": candidate.evidence.id if candidate.evidence else None,
        "decode_tps": candidate.evidence.decode_tps if candidate.evidence else None,
        "prefill_tps": candidate.evidence.prefill_tps if candidate.evidence else None,
        "explanation": (
            f"comparable measured evidence {candidate.evidence.id}; ranked by "
            + ("prefill" if candidate.evidence.workload.prompt_tokens and not candidate.evidence.workload.output_tokens else "decode")
            + " throughput after eligibility constraints"
        ) if candidate.evidence else "no comparable measurement",
    }


def _selection(candidate: CandidateResult | None) -> dict[str, object] | None:
    if candidate is None:
        return None
    return {
        "plan": candidate.plan.model_dump(mode="json"),
        "reasons": candidate.reasons,
        "rank": candidate.rank,
        "evidence_id": candidate.evidence.id if candidate.evidence else None,
    }


class _ReplayBounds(TypedDict, total=False):
    now: datetime | None
    evidence_not_before: datetime | None


def _replay_window(
    *, now: datetime | None = None, evidence_not_before: datetime | None = None,
) -> tuple[datetime | None, datetime | None]:
    for instant in (now, evidence_not_before):
        if instant is not None and (not isinstance(instant, datetime) or instant.utcoffset() is None):
            raise ValueError("replay time bounds must be timezone-aware")
    return now, evidence_not_before


def run(
    vessel_path: str,
    matrix_report_path: str,
    benchmark_path: str,
    *,
    workload: str | None = None,
    current_runtimes: tuple[RuntimeIdentity, ...] = (),
    workload_spec: Workload | None = None,
    **bounds: Unpack[_ReplayBounds],
) -> dict[str, object]:
    """Replay with inclusive evidence_not_before and now bounds."""
    now, evidence_not_before = _replay_window(**bounds)
    vessel = load_vessel(vessel_path)
    matrix = json.loads(Path(matrix_report_path).read_text())
    if matrix.get("schema") != "long-haul-benchmark-matrix/v1":
        raise ValueError("unsupported benchmark matrix report")
    profiles, validations = _profiles_and_validations(matrix)
    observations = _load_observations(benchmark_path, workload)
    scheduler = _MatrixReplayScheduler([vessel], benchmarks=observations, validations=validations,
                                       current_runtimes=current_runtimes, now=now if now is not None else datetime.now(UTC))
    mission = MissionRequirements(
        id=f"benchmark-replay:{workload or 'all'}",
        allow_modes={ExecutionMode.LOCAL},
        workload=workload_spec,
        evidence_not_before=evidence_not_before,
    )
    ranked = scheduler.rank(_local_candidates(scheduler, mission, profiles))
    selected = next((candidate for candidate in ranked if candidate.eligible), None)
    return {
        "schema": "long-haul-benchmark-scheduler-replay/v1",
        "decision_time": scheduler.now.isoformat(),
        "vessel": vessel.id,
        "workload": workload,
        "requested_cold": workload_spec.cold if workload_spec is not None else None,
        "observation_count": len(observations),
        "validation_count": len(validations),
        "candidates": [_candidate_record(candidate) for candidate in ranked],
        "selected": _selection(selected),
    }
