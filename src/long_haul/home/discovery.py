"""What this computer can run: graphics cards, memory, disk and driver, as typed facts.

Unknown stays unknown (``None``). Graphics-card memory is per device and is never summed.
The real probe supplements ``GenericWindowsDiscovery`` with *free* memory, available RAM and the
free bytes on the volume that will hold the model. Fixture mode never touches the machine.
"""
from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("long_haul.home")

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_GIB = 1024 ** 3


@dataclass(frozen=True)
class GpuInfo:
    ordinal: int
    name: str
    vram_total_mib: int | None = None
    vram_free_mib: int | None = None
    driver: str | None = None
    power_limit_w: float | None = None
    vendor: str = "nvidia"

    @property
    def gpu_class(self) -> str:
        """Normalised family used to match measurements: 'NVIDIA GeForce GTX 1070' -> 'gtx-1070'."""
        words = self.name.lower().replace("nvidia", "").replace("geforce", "").split()
        return "-".join(words)


@dataclass(frozen=True)
class HardwareProfile:
    gpus: tuple[GpuInfo, ...] = ()
    ram_total_bytes: int | None = None
    ram_available_bytes: int | None = None
    disk_free_bytes: int | None = None
    disk_is_ssd: bool | None = None
    cpu_name: str | None = None
    cpu_threads: int | None = None
    runtime_available: bool = True
    source: str = "probe"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def nvidia_gpus(self) -> tuple[GpuInfo, ...]:
        return tuple(g for g in self.gpus if g.vendor == "nvidia")


class HardwareProbe(Protocol):
    def probe(self, target_dir: Path) -> HardwareProfile: ...


# ---------------------------------------------------------------- parsing

def _number(text: str) -> float | None:
    text = text.strip()
    if not text or text.startswith("[") or text.upper() == "N/A":
        return None
    try:
        return float(text.split()[0])
    except ValueError:
        return None


def parse_nvidia_smi(text: str) -> tuple[GpuInfo, ...]:
    """Parse `--query-gpu=index,name,memory.total,memory.free,driver_version,power.limit` (csv, nounits)."""
    gpus: list[GpuInfo] = []
    for line in text.splitlines():
        fields = [f.strip() for f in line.split(",")]
        if len(fields) < 6 or not fields[0].isdigit():
            continue
        total, free, limit = _number(fields[2]), _number(fields[3]), _number(fields[5])
        driver = fields[4] if fields[4] and not fields[4].startswith("[") else None
        gpus.append(GpuInfo(ordinal=int(fields[0]), name=fields[1],
                            vram_total_mib=int(total) if total is not None else None,
                            vram_free_mib=int(free) if free is not None else None,
                            driver=driver, power_limit_w=limit))
    return tuple(gpus)


def driver_at_least(driver: str | None, minimum: str | None) -> bool | None:
    """True/False when comparable, None when the driver version is unknown."""
    if minimum is None:
        return True
    if driver is None:
        return None
    def parts(v: str) -> tuple[int, ...]:
        return tuple(int(p) for p in v.split(".") if p.isdigit())
    return parts(driver) >= parts(minimum)


# ---------------------------------------------------------------- the real probe

def _ram_bytes() -> tuple[int | None, int | None]:
    if os.name == "nt":
        import ctypes

        class _Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                        ("avail", ctypes.c_ulonglong), ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong),
                        ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("ave", ctypes.c_ulonglong)]

        status = _Status()
        status.length = ctypes.sizeof(_Status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return int(status.total), int(status.avail)
        return None, None
    try:
        page = os.sysconf("SC_PAGE_SIZE")
        return os.sysconf("SC_PHYS_PAGES") * page, os.sysconf("SC_AVPHYS_PAGES") * page
    except (ValueError, OSError, AttributeError):
        return None, None


class SystemProbe:
    """Reads this computer. Read-only: it never loads a model or starts a GPU workload."""

    def __init__(self, timeout_seconds: float = 8.0, typed_inventory: bool = True):
        self.timeout = timeout_seconds
        self.typed_inventory = typed_inventory

    def _smi(self) -> tuple[GpuInfo, ...]:
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=index,name,memory.total,memory.free,driver_version,power.limit",
                 "--format=csv,noheader,nounits"], text=True, stderr=subprocess.DEVNULL,
                timeout=self.timeout, creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return ()
        return parse_nvidia_smi(out)

    def _cpu_name(self) -> str | None:
        """Reuse the existing typed Windows inventory for the CPU model when it is available."""
        if self.typed_inventory and os.name == "nt":
            try:
                from ..discovery.windows import GenericWindowsDiscovery
                from ..models import ResourceKind

                vessel = GenericWindowsDiscovery("home", "This PC", timeout_seconds=self.timeout).discover()
                cpu = next((r for r in vessel.resources if r.kind == ResourceKind.CPU), None)
                if cpu and cpu.model:
                    return cpu.model
            except Exception:  # discovery is best effort; unknown stays unknown
                log.debug("CPU model discovery failed", exc_info=True)
        return platform.processor() or None

    def probe(self, target_dir: Path) -> HardwareProfile:
        total, avail = _ram_bytes()
        probe_dir = Path(target_dir)
        while not probe_dir.exists() and probe_dir != probe_dir.parent:
            probe_dir = probe_dir.parent
        try:
            free = shutil.disk_usage(probe_dir).free
        except OSError:
            free = None
        return HardwareProfile(gpus=self._smi(), ram_total_bytes=total, ram_available_bytes=avail,
                               disk_free_bytes=free, disk_is_ssd=None, cpu_name=self._cpu_name(),
                               cpu_threads=os.cpu_count(), source="probe")
