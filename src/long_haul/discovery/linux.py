"""Best-effort generic Linux probes. Unknown capability is explicit, never inferred."""
from __future__ import annotations

import platform
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..memory import discover_memory_domains
from ..models import Resource, ResourceKind, Vessel
from .accelerators import linux_npus, npu_resources, probe_status
from .parsers import parse_lsblk, parse_lscpu, parse_meminfo, parse_nvidia_smi_csv


@dataclass
class Capability:
    name: str
    supported: bool
    detail: str | None = None

class GenericLinuxDiscovery:
    def __init__(self, vessel_id: str, name: str, class_name: str = "station", root: Path = Path("/")):
        self.vessel_id, self.name, self.class_name, self.root = vessel_id, name, class_name, root
    def _run(self, *command: str) -> str | None:
        try: return subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired): return None
    def _read(self, relative: str) -> str | None:
        try: return (self.root / relative).read_text(errors="replace").strip("\x00 \n") or None
        except OSError: return None
    def _cpu(self, npu_probe: str) -> Resource:
        observed = parse_lscpu(self._run("lscpu") or "")
        model = observed.pop("model", None) or platform.processor() or platform.machine()
        board = self._read("proc/device-tree/model")
        metadata = {**observed, **({"board": board} if board else {}), "npu_probe": npu_probe}
        return Resource(id=f"{self.vessel_id}-CPU", kind=ResourceKind.CPU, model=str(model), architecture=platform.machine() or None, metadata=metadata)
    def _gpus(self) -> list[Resource]:
        smi = self._run("nvidia-smi", "--query-gpu=name,memory.total,driver_version,uuid,memory.free,pci.bus_id",
                        "--format=csv,noheader,nounits")
        gpus = parse_nvidia_smi_csv(smi, f"{self.vessel_id}-GPU") if smi else []
        # A Jetson's GPU has no memory of its own; its clock ceiling is listed under devfreq.
        clocks = [self._read(str(p.relative_to(self.root))) for p in sorted(self.root.glob("sys/class/devfreq/*.gpu/max_freq"))]
        if "jetson" in (self._read("proc/device-tree/model") or "").lower() and len(gpus) == 1:
            extra = {"unified_memory": True}
            if clocks and (clocks[0] or "").isdigit(): extra["max_clock_mhz"] = int(clocks[0]) // 1_000_000
            gpus = [gpus[0].model_copy(update={"metadata": {**gpus[0].metadata, **extra}})]
        return gpus
    def capabilities(self) -> list[Capability]:
        return [Capability("proc_meminfo", True), Capability("nvidia_smi", self._run("nvidia-smi", "--help") is not None), Capability("tailscale", self._run("tailscale", "version") is not None)]
    def discover(self) -> Vessel:
        observed_at = datetime.now(UTC)
        npus = linux_npus(self.root)
        resources=[self._cpu(probe_status(npus))]
        meminfo=self._run("cat","/proc/meminfo")
        if meminfo: resources.append(parse_meminfo(meminfo,f"{self.vessel_id}-MEM"))
        resources.extend(self._gpus())
        resources.extend(npu_resources(npus or [], f"{self.vessel_id}-NPU-"))
        disks=self._run("lsblk","-J","-b","-d","-o","NAME,MODEL,SIZE,TYPE,TRAN")
        resources.extend(parse_lsblk(disks or "", f"{self.vessel_id}-STO-"))
        return Vessel(id=self.vessel_id,name=self.name,class_name=self.class_name,resources=resources,
                      memory_domains=discover_memory_domains(resources, observed_at=observed_at))
