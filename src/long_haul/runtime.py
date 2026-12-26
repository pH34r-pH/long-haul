"""Runtime-neutral execution and feasibility contracts."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import Enum
from typing import Annotated, Literal, Protocol, TypedDict, Unpack

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from .hardware import HardwareFingerprint
from .models import InferenceProfile, canonical_json


class ValidationState(str, Enum):
    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    UNKNOWN = "UNKNOWN"


class ValidationDepth(str, Enum):
    STRUCTURAL = "STRUCTURAL"
    PREFLIGHT = "PREFLIGHT"
    EXECUTION = "EXECUTION"
    BENCHMARK = "BENCHMARK"


class FailureClass(str, Enum):
    SYSTEM = "FAIL_SYSTEM"
    RUNTIME = "FAIL_RUNTIME"
    ARTIFACT = "FAIL_ARTIFACT"
    RESOURCE = "FAIL_RESOURCE"
    EXECUTION = "FAIL_EXECUTION"
    TIMEOUT = "FAIL_TIMEOUT"
    INTERRUPTION = "FAIL_RUNNER_INTERRUPTION"


class RuntimeIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    runtime_id: str
    version: str | None = None
    build_id: str | None = None
    binary_path: str | None = None
    backends: list[str] = Field(default_factory=list)
    capabilities: dict[str, bool | str] = Field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        legacy = "|".join(
            [self.runtime_id, self.version or "unknown", self.build_id or "unknown",
             ",".join(sorted(self.backends))]
        )
        keys = ("identity_probe_environment", "inference_environment", "process_io", "placement_policy")
        policy = {key: self.capabilities[key] for key in keys if key in self.capabilities}
        return legacy if not policy else legacy + "|environment-policy-v1:" + canonical_json(policy)


class _MeasurementDetails(TypedDict, total=False):
    hardware_fingerprint: HardwareFingerprint | None
    depth: ValidationDepth
    provenance: Literal["measured", "probe", "simulated"]


class ProfileValidation(BaseModel):
    """Use for_profile for new observations. Missing historical dates stay unknown."""

    model_config = ConfigDict(extra="forbid")
    runtime: RuntimeIdentity
    profile_id: str
    hardware_fingerprint: HardwareFingerprint | None = None
    profile_fingerprint: str | None = Field(default=None, pattern=r"^profile-v2:[0-9a-f]{64}$", strict=True)
    artifact_key: str
    resources: list[str]
    strategy: str
    options: dict[str, object] = Field(default_factory=dict)
    state: ValidationState
    depth: ValidationDepth = ValidationDepth.PREFLIGHT
    rationale: str
    timestamp: datetime | None = None
    provenance: Literal["measured", "probe", "simulated"] = "probe"

    @classmethod
    def for_profile(cls, profile: InferenceProfile, *, runtime: RuntimeIdentity,
                    state: ValidationState | str, rationale: str, timestamp: datetime | None = None,
                    **details: Unpack[_MeasurementDetails]) -> ProfileValidation:
        """Capture the complete profile and runtime at the time of validation."""
        if timestamp is not None and (not isinstance(timestamp, datetime) or timestamp.utcoffset() is None):
            raise ValueError("validation timestamp must be timezone-aware")
        snapshot = InferenceProfile.model_validate(profile.model_dump()).model_copy(deep=True)
        return cls(runtime=runtime.model_copy(deep=True), profile_id=snapshot.id,
                   profile_fingerprint=snapshot.fingerprint, artifact_key=snapshot.artifact.key,
                   resources=snapshot.participating_resources, strategy=snapshot.strategy,
                   options=snapshot.options, state=state, rationale=rationale,
                   timestamp=datetime.now(UTC) if timestamp is None else timestamp, **details)

    @model_validator(mode="after")
    def _explicit_binding(self) -> ProfileValidation:
        if self.profile_fingerprint is None and "profile_fingerprint" in self.model_fields_set:
            raise ValueError("an explicit profile fingerprint cannot be null")
        return self

    @model_serializer(mode="wrap")
    def _retain_legacy_shape(self, handler):
        record = handler(self)
        if self.hardware_fingerprint is None:
            record.pop("hardware_fingerprint", None)
        if self.profile_fingerprint is None and "profile_fingerprint" not in self.model_fields_set:
            record.pop("profile_fingerprint", None)
        return record

    def matches(self, profile: InferenceProfile, *, as_of: datetime) -> bool:
        """A future or undated observation cannot admit work or create a conflict."""
        if (not isinstance(self.timestamp, datetime) or self.timestamp.utcoffset() is None or as_of.utcoffset() is None
                or self.timestamp > as_of or self.runtime.runtime_id != profile.runtime_id
                or self.profile_id != profile.id or self.artifact_key != profile.artifact.key
                or self.resources != profile.participating_resources or self.strategy != profile.strategy
                or canonical_json(self.options) != canonical_json(profile.options)):
            return False
        if self.profile_fingerprint is not None:
            return self.profile_fingerprint == profile.fingerprint
        # V1 stored only the fields above. Spell out its defaults and field set
        # so later profile extensions cannot acquire legacy authority.
        return ("profile_fingerprint" not in self.model_fields_set
                and profile.identity == canonical_json({
                    "id": self.profile_id, "runtime_id": self.runtime.runtime_id, "strategy": self.strategy,
                    "artifact": profile.artifact.model_dump(), "participating_resources": self.resources,
                    "requirements": [], "options": self.options, "schema_version": 1,
                    "synchronous_cross_node": None,
                }))

    @property
    def fingerprint(self) -> str:
        if self.hardware_fingerprint is not None:
            encoded = canonical_json([self.runtime.model_dump(), self.profile_fingerprint, self.hardware_fingerprint,
                                      self.profile_id, self.artifact_key, self.resources, self.strategy, self.options])
            return "validation-v3:" + hashlib.sha256(encoded.encode()).hexdigest()
        if self.profile_fingerprint is not None:
            encoded = canonical_json([self.runtime.model_dump(), self.profile_fingerprint])
            return "validation-v2:" + hashlib.sha256(encoded.encode()).hexdigest()
        return "|".join(
            [
                self.runtime.fingerprint,
                self.profile_id,
                self.artifact_key,
                ",".join(sorted(self.resources)),
                self.strategy,
                repr(sorted(self.options.items())),
            ]
        )


class ExecutionRequest(BaseModel):
    request_id: str
    profile: InferenceProfile
    prompt: str
    max_tokens: int = Field(default=32, ge=1, le=4096)
    temperature: float = Field(default=0, ge=0, allow_inf_nan=False)
    timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    allow_unknown_runtime: bool = False
    # Explicit seeds identify attempts; they do not promise cross-backend equality.
    seed: int | None = Field(default=None, strict=True, ge=0, le=2147483647)
    context_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    # Rendered means the caller owns the template and verified token accounting.
    prompt_mode: Literal["runtime-default", "rendered"] = "runtime-default"


class Timing(BaseModel):
    load_seconds: float | None = None
    ttft_seconds: float | None = None
    prompt_tokens: int | None = None
    generated_tokens: int | None = None
    prefill_tps: float | None = None
    decode_tps: float | None = None
    total_seconds: float | None = None


class ExecutionResult(BaseModel):
    request_id: str
    runtime: RuntimeIdentity
    success: bool
    output: str | None = None
    timings: Timing = Field(default_factory=Timing)
    error_class: FailureClass | None = None
    error_detail: str | None = None
    raw_exit_code: int | None = None
    diagnostics: dict[str, Annotated[float, Field(ge=0, allow_inf_nan=False)]] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def _preserve_history(self, handler):
        data = handler(self)
        if not self.diagnostics:
            data.pop("diagnostics", None)
        return data


class RuntimeAdapter(Protocol):
    runtime_id: str

    def identity(self) -> RuntimeIdentity: ...
    def validate(self, profile: InferenceProfile) -> ProfileValidation: ...
    def execute(self, request: ExecutionRequest) -> ExecutionResult: ...
