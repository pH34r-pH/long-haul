"""Turn what a probe or manifest recorded about a resource into short lines a person can read."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..models import Resource


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _processors(metadata: Mapping[str, Any]) -> str | None:
    cores, threads = _count(metadata.get("cores")), _count(metadata.get("logical_processors"))
    if cores and threads:
        return f"{cores} cores · {threads} threads"
    return f"{threads} logical processors" if threads else None


def _clock(metadata: Mapping[str, Any]) -> str | None:
    mhz = _count(metadata.get("max_clock_mhz"))
    return f"Up to {mhz / 1000:.1f} GHz" if mhz else None


def _modules(metadata: Mapping[str, Any]) -> str | None:
    modules = metadata.get("modules")
    if not isinstance(modules, list) or not modules:
        return None
    speeds = {_count(m.get("configured_clock_mhz")) for m in modules if isinstance(m, Mapping)} - {None}
    speed = f" · {max(speeds)} MT/s" if speeds else ""
    return f"{len(modules)} {'module' if len(modules) == 1 else 'modules'}{speed}"


_LABELLED = (
    ("driver_version", "Driver {}"), ("driver", "Driver {}"), ("manufacturer", "{}"),
    ("device_id", "PCI {}"), ("transport", "Bus: {}"), ("status", "Status: {}"),
)


def details(resource: Resource) -> list[str]:
    metadata = resource.metadata
    board = metadata.get("board")
    lines = [board if isinstance(board, str) else None, _processors(metadata), _clock(metadata), _modules(metadata)]
    if metadata.get("unified_memory") is True:
        lines.append("Shares system memory")
    lines.extend(
        text.format(value) for key, text in _LABELLED if isinstance(value := metadata.get(key), str) and value.strip()
    )
    return [line[:120] for line in lines if line]
