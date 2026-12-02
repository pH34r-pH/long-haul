"""Pure parsers are unit-testable with captured command output."""
from __future__ import annotations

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
        if memory.isdigit():
            resources.append(Resource(id=f"{prefix}-{index}", kind=ResourceKind.GPU, model=bits[0], capacities=[Capacity(kind="memory", amount=float(memory), unit="MiB")], metadata={"discovery": "probe"}))
        else:
            resources.append(Resource(id=f"{prefix}-{index}", kind=ResourceKind.GPU, model=bits[0], metadata={"discovery": "probe", "memory": "unreported"}))
    return resources
def parse_meminfo(text: str, resource_id: str) -> Resource:
    match = re.search(r"MemTotal:\s+(\d+) kB", text)
    if not match: raise ValueError("MemTotal not found")
    return Resource(id=resource_id, kind=ResourceKind.MEMORY, model="system RAM", capacities=[Capacity(kind="memory", amount=int(match.group(1))/1024, unit="MiB")])
