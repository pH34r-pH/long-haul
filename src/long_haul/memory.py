"""Physical memory stores, adapter allocation reports and admission checks."""
from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import (
    ByteCount,
    InferenceProfile,
    MemoryDomain,
    Resource,
    ResourceKind,
    Vessel,
    canonical_json,
    resource_owners,
)

if TYPE_CHECKING:
    from .runtime import RuntimeIdentity


def runtime_digest(runtime: RuntimeIdentity) -> str:
    """Bind every runtime field, including paths and backend-specific capabilities."""
    encoded = canonical_json(runtime.model_dump(mode="json")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class MemoryAllocation(BaseModel):
    """Disjoint, simultaneous byte charges assigned to one participating resource."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")
    resource_id: str = Field(pattern=r"\S")
    domain_id: str = Field(pattern=r"\S")
    weights_bytes: ByteCount
    kv_bytes: ByteCount
    compute_bytes: ByteCount
    auxiliary_bytes: ByteCount
    overhead_bytes: ByteCount

    @property
    def total_bytes(self) -> int:
        return self.weights_bytes + self.kv_bytes + self.compute_bytes + self.auxiliary_bytes + self.overhead_bytes


class PlacementReport(BaseModel):
    """An adapter's demand for an exact profile. A fit cannot qualify the runtime."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")
    profile_id: str = Field(pattern=r"\S")
    profile_fingerprint: str = Field(pattern=r"^profile-v2:[0-9a-f]{64}$")
    runtime_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    allocations: tuple[MemoryAllocation, ...] = Field(min_length=1)
    provenance: Literal["estimated", "measured", "simulated"]

    @model_validator(mode="after")
    def unique_resources(self) -> PlacementReport:
        if len({row.resource_id for row in self.allocations}) != len(self.allocations):
            raise ValueError("duplicate allocation for a resource")
        if not any(row.total_bytes for row in self.allocations):
            raise ValueError("empty allocation census")
        return self

    @classmethod
    def from_census(cls, profile: InferenceProfile, runtime: RuntimeIdentity,
                    allocations: Iterable[MemoryAllocation | Mapping[str, object]], *,
                    provenance: Literal["estimated", "measured", "simulated"] = "estimated") -> PlacementReport:
        """Bind a complete adapter census in profile order, preserving explicit zero charges."""
        if profile.runtime_id != runtime.runtime_id:
            raise ValueError("profile and census runtime differ")
        rows = [MemoryAllocation.model_validate(item) for item in allocations]
        by_resource = {row.resource_id: row for row in rows}
        resources = profile.participating_resources
        if len(rows) != len(by_resource) or len(rows) != len(resources) or by_resource.keys() != set(resources):
            raise ValueError("allocation census must cover every participating resource once")
        return cls(profile_id=profile.id, profile_fingerprint=profile.fingerprint,
                   runtime_fingerprint=runtime_digest(runtime), provenance=provenance,
                   allocations=tuple(by_resource[key] for key in resources))


def check_placement(report: PlacementReport, profile: InferenceProfile, runtime: RuntimeIdentity | None,
                    vessels: Iterable[Vessel], *, as_of: datetime, max_age: timedelta | None = None) -> tuple[str, ...]:
    """Check capacity, or also require fresh headroom when an age bound is supplied."""
    if as_of.utcoffset() is None or (max_age is not None and max_age < timedelta(0)):
        raise ValueError("placement requires an aware decision time and a nonnegative headroom age")
    report = PlacementReport.model_validate(report)
    if (report.profile_id != profile.id or report.profile_fingerprint != profile.fingerprint
            or [row.resource_id for row in report.allocations] != profile.participating_resources):
        return ("memory placement profile mismatch",)
    if runtime is None or runtime.runtime_id != profile.runtime_id or runtime_digest(runtime) != report.runtime_fingerprint:
        return ("memory placement runtime mismatch",)
    if max_age is not None and report.provenance == "simulated":
        return ("simulated memory placement cannot authorize live dispatch",)

    inventory = tuple(vessels)
    owners = resource_owners(inventory)
    domains = {(v.id, domain.id): MemoryDomain.model_validate(domain)
               for v in inventory for domain in v.memory_domains}
    required: dict[tuple[str, str], int] = defaultdict(int)
    reasons = []
    for row in report.allocations:
        key = (owners.get(row.resource_id), row.domain_id)
        if key not in domains or row.resource_id not in domains[key].resources:
            reasons.append(f"missing or changed memory domain {row.domain_id} for {row.resource_id}")
            continue
        required[key] += row.total_bytes

    for key, demand in sorted(required.items()):
        domain = domains[key]
        label = f"memory domain {key[0]}/{key[1]}"
        available = domain.capacity_bytes
        if available is None:
            reasons.append(f"{label} capacity unknown")
            continue
        if max_age is not None:
            if domain.provenance == "simulated" or domain.available_bytes is None or domain.observed_at is None:
                reasons.append(f"{label} live headroom unknown")
                continue
            age = as_of.astimezone(UTC) - domain.observed_at.astimezone(UTC)
            if not timedelta(0) <= age <= max_age:
                reasons.append(f"{label} stale or future headroom")
                continue
            available = domain.available_bytes
        if demand > available:
            short = demand - available
            unit = "byte" if short == 1 else "bytes"
            reasons.append(f"{label} requires {demand} bytes, {available} available, short {short} {unit}")
    return tuple(reasons)


def _domain(key: str, members: list[Resource], sources: list[Resource], observed_at: datetime) -> MemoryDomain:
    """Alias readings describe one store. Disagreeing totals leave capacity unknown."""
    totals = {mib * 2**20 for source in sources if (mib := source.capacity_mib()) is not None}
    total = totals.pop() if len(totals) == 1 else None
    capacity = int(total) if total is not None and total.is_integer() else None
    free = [value for source in sources if type(value := source.metadata.get("free_bytes")) is int and value >= 0]
    available = min(free) if free and capacity is not None and max(free) <= capacity else None
    simulated = any(resource.metadata.get("provenance") == "simulated" for resource in members)
    return MemoryDomain(id=key, resources=tuple(sorted(resource.id for resource in members)),
                        capacity_bytes=capacity, available_bytes=available,
                        observed_at=observed_at if available is not None else None,
                        provenance="simulated" if simulated else "probe")


def discover_memory_domains(resources: Iterable[Resource], *, observed_at: datetime) -> tuple[MemoryDomain, ...]:
    """Normalize one vessel's probe. Never identify a physical store by GPU index or model."""
    resources = tuple(resources)
    ram = [r for r in resources if r.kind is ResourceKind.MEMORY]
    host = [r for r in resources if r.kind in (ResourceKind.CPU, ResourceKind.MEMORY)]
    devices: dict[str, list[Resource]] = defaultdict(list)
    for resource in resources:
        if resource.kind is not ResourceKind.GPU:
            continue
        uuid = resource.metadata.get("device_uuid")
        if isinstance(uuid, str) and uuid.strip().lower() not in {"", "[n/a]", "n/a", "unknown"}:
            devices[uuid.strip().lower()].append(resource)
        elif resource.metadata.get("unified_memory") is True:
            host.append(resource)
    domains = []
    for uuid, aliases in sorted(devices.items()):
        if any(r.metadata.get("unified_memory") is True for r in aliases):
            host.extend(aliases)
        else:
            domains.append(_domain("device:" + uuid, aliases, aliases, observed_at))
    if len(ram) == 1:
        domains.append(_domain("system", host, ram, observed_at))
    return tuple(domains)
