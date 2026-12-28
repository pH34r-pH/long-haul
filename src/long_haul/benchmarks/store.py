from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict, Unpack
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationInfo, model_serializer, model_validator

from ..hardware import HardwareFingerprint
from ..models import ExecutionMode, InferenceProfile
from ..runtime import RuntimeIdentity, Timing

Provenance = Literal["measured", "imported", "simulated", "estimated"]


class Workload(BaseModel):
    name: str
    prompt_tokens: int | None = Field(default=None, strict=True, ge=0)
    output_tokens: int | None = Field(default=None, strict=True, ge=0)
    cold: bool | None = Field(default=None, strict=True)
    shape: str | None = Field(default=None, min_length=1)
    request_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_serializer(mode="wrap")
    def _preserve_history(self, handler):
        data = handler(self)
        for key in ("shape", "request_digest"):
            if data.get(key) is None:
                data.pop(key, None)
        return data

    @classmethod
    def from_timing(cls, name: str, timing: Timing) -> Workload:
        return cls(
            name=name,
            prompt_tokens=timing.prompt_tokens,
            output_tokens=timing.generated_tokens,
        )


class BenchmarkObservation(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4())); timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    profile: InferenceProfile; plan_mode: ExecutionMode; resources: list[str]; workload: Workload
    provenance: Provenance; load_seconds: float | None = None; ttft_seconds: float | None = None
    prefill_tps: float | None = None; decode_tps: float | None = None
    residency_mib: dict[str, float] = Field(default_factory=dict); utilization: dict[str, float] = Field(default_factory=dict)
    network: dict[str, float | str] = Field(default_factory=dict); power_watts: float | None = None
    error: str | None = None
    schema_version: Literal[1, 2, 3] = 2
    placement_evidence: Literal["unverified"] | None = None
    runtime: RuntimeIdentity | None = None  # unbound historical records remain readable
    hardware_fingerprint: HardwareFingerprint | None = None
    combined_tps: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_placement_evidence(self) -> BenchmarkObservation:
        if self.placement_evidence is not None and self.schema_version < 3:
            raise ValueError("placement evidence requires benchmark schema version 3")
        if self.schema_version == 3 and self.placement_evidence != "unverified":
            raise ValueError("benchmark schema version 3 requires unverified placement evidence")
        return self

    def matches_workload(self, requested: Workload | None, *, historical_replay: bool = False) -> bool:
        # v1 producers wrote cache flags even when the source had no cache
        # measurement. Preserve those labels for descriptive replay only.
        if self.schema_version == 1 and not historical_replay:
            return False
        measured = self.workload
        if measured.prompt_tokens is None or measured.output_tokens is None:
            return False
        if measured.cold is None and not historical_replay:
            return False
        return measured.prompt_tokens + measured.output_tokens > 0 and measured == requested

    @model_validator(mode="before")
    @classmethod
    def read_unversioned_history(cls, data, info: ValidationInfo):
        if info.mode == "json" and isinstance(data, dict) and "schema_version" not in data:
            return {**data, "schema_version": 1}
        return data

    @model_serializer(mode="wrap")
    def serialize_observation(self, handler):
        record = handler(self)
        if self.hardware_fingerprint is None:
            record.pop("hardware_fingerprint", None)
        # Preserve the serialized evidence digest for fully specified v1 history.
        if self.schema_version == 1 and self.combined_tps is None:
            record.pop("combined_tps", None)
        if self.schema_version < 3:
            record.pop("placement_evidence", None)
        return record

class _EvidenceBinding(TypedDict, total=False):
    now: datetime | None
    hardware_fingerprint: str | None


class BenchmarkStore:
    """Append-only JSONL history.  Records are UTF-8 with LF terminators whatever the platform or locale.

    ``legacy_encoding`` is for history an older build wrote in the locale's default encoding (for example ``"cp1252"``
    on Windows): it is used only when a file is not valid UTF-8, and only if you name it.
    """

    def __init__(self, path: str | Path, *, legacy_encoding: str | None = None):
        self.path = Path(path)
        self.legacy_encoding = legacy_encoding

    def append(self, observation: BenchmarkObservation) -> BenchmarkObservation:
        observation.validate_placement_evidence()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(observation.model_dump_json() + "\n")
            f.flush()
            os.fsync(f.fileno())
        return observation

    def _records(self) -> list[str]:
        raw = self.path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            if self.legacy_encoding is None:
                raise ValueError(f"{self.path} is not valid UTF-8; if an older build wrote it in the locale encoding, pass legacy_encoding=") from None
            text = raw.decode(self.legacy_encoding)
        # Only LF separates records: str.splitlines() would also cut inside a string at U+2028, U+0085, form feed, ...
        return [line for line in text.split("\n") if line.strip()]

    def query(self, profile_id: str | None = None, mode: ExecutionMode | None = None, resources: set[str] | None = None) -> list[BenchmarkObservation]:
        """Retrieve history; these legacy filters do not certify comparability.

        One corrupt line must not make unrelated history unreadable: records that no longer
        parse are skipped, so a torn or foreign tail degrades the affected record rather than
        the whole history.
        """
        values: list[BenchmarkObservation] = []
        if self.path.exists():
            for line in self._records():
                try:
                    json.loads(line)
                except json.JSONDecodeError:
                    # A torn or foreign tail (a line that is not JSON at all) is quarantined so one
                    # interleaved write or crash cannot make the whole history unreadable.
                    continue
                # A parseable record with invalid semantics (e.g. an incompatible capacity) still
                # raises: dropping it would silently rewrite the history.
                values.append(BenchmarkObservation.model_validate_json(line))
        return [x for x in values if (profile_id is None or x.profile.id == profile_id)
                and (mode is None or x.plan_mode == mode)
                and (resources is None or resources <= set(x.resources))]

    def query_compatible(self, profile: InferenceProfile, runtime: RuntimeIdentity, workload: Workload, not_before: datetime, mode: ExecutionMode | None = None, **binding: Unpack[_EvidenceBinding]) -> list[BenchmarkObservation]:
        """Retrieve bound successful measurements; repetition policy is a consumer gate."""
        decision_time = binding.get("now") or datetime.now(UTC)
        hardware_fingerprint = binding.get("hardware_fingerprint")
        return [x for x in self.query(mode=mode) if
                x.hardware_fingerprint == hardware_fingerprint and
                x.profile.identity == profile.identity and x.runtime == runtime and x.matches_workload(workload)
                and x.resources == profile.participating_resources
                and x.provenance == "measured" and x.error is None and x.placement_evidence is None
                and evidence_is_fresh(x.timestamp, not_before, now=decision_time)]


def evidence_is_fresh(timestamp: datetime, not_before: datetime, *, now: datetime | None = None) -> bool:
    decision_time = now or datetime.now(UTC)
    return (all(t.tzinfo is not None and t.utcoffset() is not None for t in (timestamp, not_before, decision_time))
            and not_before <= timestamp <= decision_time)
