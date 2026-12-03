"""Pure parsers are unit-testable with captured command output."""
from __future__ import annotations

import json
import re

from ..models import Capacity, Resource, ResourceKind


def parse_nvidia_smi_csv(text: str, prefix: str = "GPU") -> list[Resource]:
    """One GPU per row. A row whose memory is not a number (Jetson reports ``[N/A]`` for unified memory)
    is still a measured GPU: it is kept with no memory capacity rather than dropped or guessed."""
    resources = []
    for index, line in enumerate(text.splitlines()):
        bits = [b.strip() for b in line.split(",")]
        if len(bits) < 2 or not bits[0]:
            continue
        memory = bits[1].split()[0] if bits[1] else ""
        driver = {"driver_version": bits[2]} if bits[2:] and bits[2] else {}
        if memory.isdigit():
            resources.append(Resource(id=f"{prefix}-{index}", kind=ResourceKind.GPU, model=bits[0], capacities=[Capacity(kind="memory", amount=float(memory), unit="MiB")], metadata={"discovery": "probe", **driver}))
        else:
            resources.append(Resource(id=f"{prefix}-{index}", kind=ResourceKind.GPU, model=bits[0], metadata={"discovery": "probe", "memory": "unreported", **driver}))
    return resources
def parse_lscpu(text: str) -> dict[str, object]:
    """Model name, logical processor count and top clock, each only if ``lscpu`` printed it."""
    fields = {
        key.strip(): value.strip() for key, _, value in (line.partition(":") for line in text.splitlines()) if value.strip()
    }
    observed: dict[str, object] = {}
    if model := fields.get("Model name"):
        observed["model"] = model
    if fields.get("CPU(s)", "").isdigit():
        observed["logical_processors"] = int(fields["CPU(s)"])
    if clock := re.match(r"\d+(\.\d+)?", fields.get("CPU max MHz", "")):
        observed["max_clock_mhz"] = round(float(clock.group()))
    return observed


def parse_lsblk(text: str, prefix: str) -> list[Resource]:
    """Whole disks from ``lsblk -J -b -d``; loop, RAM and sub-gigabyte boot partitions are left out."""
    try:
        devices = json.loads(text)["blockdevices"]
    except (ValueError, KeyError, TypeError):
        return []
    disks = [
        d for d in devices
        if d.get("type") == "disk" and int(d.get("size") or 0) >= 10**9 and not str(d.get("name")).startswith(("zram", "ram"))
    ]
    return [
        Resource(
            id=f"{prefix}{index}",
            kind=ResourceKind.STORAGE,
            model=(disk.get("model") or "").strip() or str(disk.get("name")),
            capacities=[Capacity(kind="storage", amount=int(disk["size"]), unit="bytes")],
            metadata={"discovery": "probe", **({"transport": disk["tran"]} if disk.get("tran") else {})},
        )
        for index, disk in enumerate(disks)
    ]


def parse_meminfo(text: str, resource_id: str) -> Resource:
    match = re.search(r"MemTotal:\s+(\d+) kB", text)
    if not match: raise ValueError("MemTotal not found")
    return Resource(id=resource_id, kind=ResourceKind.MEMORY, model="system RAM", capacities=[Capacity(kind="memory", amount=int(match.group(1))/1024, unit="MiB")])
