"""Manifest-driven bounded benchmark matrix for a single physical vessel."""
from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .adapters.llama_cpp import (
    LlamaCppAdapter,
    _accelerated,
    _gpu_layers,
    _tuning_arguments,
)
from .benchmarks import BenchmarkObservation, campaign
from .benchmarks.campaign import CampaignTarget, MatrixWorkload
from .hardware import HardwareFingerprint
from .models import InferenceProfile, ModelArtifact
from .runtime import (
    ExecutionResult,
    ProfileValidation,
    ValidationDepth,
    ValidationState,
)


class MatrixProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    strategy: str
    resources: list[str] = Field(min_length=1)
    options: dict[str, object] = Field(default_factory=dict)
    explore_unknown: bool = False
    hardware_fingerprint: HardwareFingerprint | None = None


class MatrixManifest(BaseModel):
    artifact: ModelArtifact
    profiles: list[MatrixProfile] = Field(min_length=1)
    workloads: list[MatrixWorkload] = Field(min_length=1)


def load_manifest(path: str | Path) -> MatrixManifest:
    data = yaml.safe_load(Path(path).read_text())
    return MatrixManifest.model_validate(data)


def _profile(specification: MatrixProfile, artifact: ModelArtifact, model: str) -> InferenceProfile:
    options = dict(specification.options)
    options["model_path"] = model
    return InferenceProfile(
        id=specification.id,
        runtime_id="llama.cpp",
        strategy=specification.strategy,
        artifact=artifact,
        participating_resources=specification.resources,
        options=options,
    )


def _requires_qualification(profile: InferenceProfile) -> bool:
    return _accelerated(profile) or _gpu_layers(profile) > 0 or bool(_tuning_arguments(profile))


def _observation(
    profile: InferenceProfile,
    workload: MatrixWorkload,
    result: ExecutionResult,
    *,
    hardware_fingerprint: HardwareFingerprint | None = None,
    simulated: bool = False,
    width: int = 1,
) -> BenchmarkObservation:
    return campaign._observation(
        profile, workload, result, hardware_fingerprint=hardware_fingerprint, simulated=simulated, width=width,
        unverified=_requires_qualification(profile),
    )


def _measured_validation(profile: InferenceProfile, result: ExecutionResult, *,
                         hardware_fingerprint: HardwareFingerprint | None = None) -> ProfileValidation:
    unverified_placement = _requires_qualification(profile)
    return ProfileValidation.for_profile(
        profile, runtime=result.runtime, hardware_fingerprint=hardware_fingerprint,
        state=ValidationState.UNKNOWN if unverified_placement else ValidationState.SUPPORTED,
        depth=ValidationDepth.EXECUTION,
        rationale=("process completed; placement or tuning requires independent measured evidence" if unverified_placement else
                   "profile completed measured benchmark execution"),
        provenance="measured",
    )


def run(
    binary: str,
    model: str,
    manifest_path: str,
    output_dir: str,
    timeout_seconds: float = 900,
    *, budget_seconds: float = 3600,
) -> dict[str, object]:
    manifest = load_manifest(manifest_path)
    out = Path(output_dir)
    adapter = LlamaCppAdapter(binary)
    targets = [CampaignTarget(adapter, _profile(spec, manifest.artifact, model),
                              spec.explore_unknown, spec.hardware_fingerprint) for spec in manifest.profiles]
    inputs = {"binary": str(Path(binary)), "model": str(Path(model)), "manifest": manifest.model_dump(mode="json")}
    limits = campaign.CampaignLimits(
        timeout_seconds=timeout_seconds, simulated=False, max_requests=4096, budget_seconds=budget_seconds)
    report = campaign._run(
        targets, manifest.workloads, out, limits,
        matrix=inputs, observe=_observation, validate_execution=_measured_validation,
    )
    report = {**report, **inputs, "schema": "long-haul-benchmark-matrix/v1"}
    campaign._write(out / "matrix-report.json", report)
    return report
