"""Stable physical placement keys. Resource IDs still select a vessel-local handle."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import Annotated

from pydantic import Field

from .models import Link, Resource, Vessel, canonical_json, resource_owners

HardwareFingerprint = Annotated[str, Field(strict=True, pattern=r"^hardware-v1:[0-9a-f]{64}$")]
# Only identity and structure belong here. Headroom, utilization, clocks and sample
# times are volatile and must never invalidate an otherwise compatible measurement.
_FIELDS = ("device_uuid", "device_id", "pci_bus_id", "driver_version", "firmware_revision",
           "probe_revision", "unified_memory", "cores", "logical_processors", "board", "backend",
           "requires_device_uuid")


def needs_binding(resource: Resource) -> bool:
    """Inventory from a probe cannot opt out by omitting an unavailable UUID."""
    meta = resource.metadata
    return (meta.get("discovery") == "probe" or meta.get("provenance") == "observed"
            or (meta.get("provenance") != "simulated" and bool(resource.model or resource.architecture))
            or any(k in meta for k in _FIELDS))


def identifiable(resource: Resource) -> bool:
    """Respect identity requirements declared by discovery without assuming a backend."""
    meta = resource.metadata
    if meta.get("provenance") == "simulated":
        return False
    if meta.get("requires_device_uuid"):
        return all(isinstance(meta.get(key), str) and meta[key].strip().lower() not in {"", "[n/a]", "n/a", "unknown"}
                   for key in ("device_uuid", "driver_version"))
    return True


def _structure(resource: Resource) -> dict:
    return {
        "id": resource.id, "kind": resource.kind.value, "model": resource.model,
        "architecture": resource.architecture,
        "capacities": sorted((c.model_dump(mode="json") for c in resource.capacities), key=canonical_json),
        "identity": {k: resource.metadata[k] for k in (*_FIELDS, "discovery", "provenance") if k in resource.metadata},
    }


def _host_structure(host: Vessel, ids: set[str]) -> dict:
    domains = [d for d in host.memory_domains if ids.intersection(d.resources)]
    physical = ids.union(*(d.resources for d in domains))
    return {
        "vessel": host.id,
        "resources": sorted((_structure(r) for r in host.resources if r.id in physical), key=lambda r: r["id"]),
        "domains": sorted((d.id, sorted(d.resources), d.capacity_bytes, d.provenance) for d in domains),
        "links": _links(link for link in host.links if {link.source, link.target} & physical),
    }


def hardware_fingerprint(vessels: Iterable[Vessel], resources: Iterable[str],
                         links: Iterable[Link] = ()) -> str:
    """Bind selected resources, their physical memory and incident topology.

    Inventory order is immaterial. Execution order remains part of the profile.
    Runtime builds and backends are compared independently by the scheduler.
    """
    inventory = tuple(vessels)
    owners = resource_owners(inventory)
    ids = set(resources)
    if not ids or ids - owners.keys():
        raise ValueError("hardware fingerprint requires known participating resources")
    hosts = {owners[key] for key in ids}
    structures = [_host_structure(host, ids) for host in sorted(inventory, key=lambda v: v.id) if host.id in hosts]
    paths = _links(link for link in links if {link.source, link.target} <= hosts | ids)
    encoded = canonical_json(["hardware-v1", sorted(ids), structures, paths])
    return "hardware-v1:" + hashlib.sha256(encoded.encode()).hexdigest()


def _links(links: Iterable[Link]) -> list:
    return sorted(([link.source, link.target, link.kind, link.path, link.direct] for link in links),
                  key=canonical_json)
