"""NPUs and other fixed-function AI accelerators that the operating system lists.

A probe returns ``None`` when it could not look, and an empty list when it looked and found none.
Presence says nothing about speed or about which runtimes can use the device.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..models import Resource, ResourceKind

_ACCEL_DRIVERS = {"intel_vpu": "Intel NPU", "amdxdna": "AMD XDNA NPU", "qaic": "Qualcomm Cloud AI accelerator"}


def _text(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace").strip() or None
    except OSError:
        return None


def _accel_class(root: Path) -> list[dict[str, Any]]:
    found = []
    for node in sorted(root.glob("sys/class/accel/accel*")):
        link = node / "device" / "driver"
        driver = os.path.basename(os.path.realpath(link)) if link.exists() else None
        vendor, device = _text(node / "device" / "vendor"), _text(node / "device" / "device")
        pci = f"{vendor}:{device}".replace("0x", "") if vendor and device else None
        model = _ACCEL_DRIVERS.get(driver or "", "Compute accelerator")
        found.append({"model": model, "driver": driver, "device_id": pci})
    return found


def linux_npus(root: Path) -> list[dict[str, Any]] | None:
    if not (root / "sys").is_dir():
        return None
    dla = [*root.glob("sys/devices/platform/*nvdla*"), *root.glob("sys/devices/platform/*/*nvdla*")]
    return [
        *_accel_class(root),
        *({"model": "Hailo accelerator"} for _ in sorted(root.glob("dev/hailo*"))),
        *({"model": "NVIDIA Deep Learning Accelerator"} for _ in dla),
    ]


def npu_resources(found: list[dict[str, Any]], prefix: str) -> list[Resource]:
    return [
        Resource(
            id=f"{prefix}{index}",
            kind=ResourceKind.NPU,
            model=item["model"],
            metadata={"provenance": "observed", **{k: v for k, v in item.items() if k != "model" and v}},
        )
        for index, item in enumerate(found)
    ]


def probe_status(found: list[Any] | None) -> str:
    if found is None:
        return "failed"
    return "found" if found else "none"
