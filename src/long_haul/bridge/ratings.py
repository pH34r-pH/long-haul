"""A rough "how much AI power" reading for the Fleet cards, from a table of chip specifications.

These are peak figures from published material, not measurements, and exist only for people to
compare devices at a glance. They are added to the fleet view and never to a vessel's capacities,
so nothing that schedules or qualifies work can mistake them for evidence.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

# A 4-bit quantised model takes about this much space per billion parameters (Qwen3.5 9B: 5.7 GB).
GB_PER_BILLION = 0.63
GB_PER_GIB = 1.0737
# The share of memory left for weights after context and, on shared memory, the rest of the system.
DEDICATED_SHARE, SHARED_SHARE = 0.75, 0.5


@dataclass(frozen=True)
class Chip:
    name: str
    generation: str
    tflops: float
    bandwidth_gbs: float
    shared: bool
    basis: str
    source: str
    accelerator: str | None = None


GTX_1070 = Chip(
    "GeForce GTX 1070", "Pascal · 2016", 6.5, 256, False,
    "NVIDIA's published specification.", "https://www.anandtech.com/show/10336",
)
RAPHAEL_IGPU = Chip(
    "Radeon Graphics (Ryzen 7000)", "RDNA 2 · 2022", 0.56, 83.2, True,
    "Published peak; bandwidth assumes two memory channels.",
    "https://www.anandtech.com/show/17585/amd-zen-4-ryzen-9-7950x-and-ryzen-5-7600x-review-retaking-the-high-end/6",
)
ORIN_NANO_SUPER = Chip(
    "Jetson Orin Nano 8GB Super", "Ampere · 2024", 2.1, 102, True,
    "FP32 calculated from 1,024 cores at 1,020 MHz; the rest is NVIDIA's specification.",
    "https://developer.nvidia.com/blog/?p=93942", "67 TOPS INT8 sparse (33 dense)",
)
SOCS = {
    "SM8850": Chip(
        "Snapdragon 8 Elite Gen 5", "Snapdragon 8 Elite Gen 5 · 2025", 3.7, 84.8, True,
        "FP32 from a third-party database; the NPU figure is as reported in the press.",
        "https://www.notebookcheck.net/Qualcomm-Snapdragon-8-Elite-Gen-5-Processor-Benchmarks-and-Specs.1123169.0.html",
        "NPU about 100 TOPS",
    ),
    "SM8550": Chip(
        "Snapdragon 8 Gen 2", "Snapdragon 8 Gen 2 · 2022", 2.1, 67, True,
        "Figures from third-party databases.",
        "https://www.notebookcheck.net/Qualcomm-Snapdragon-8-Gen-2-Processor-Benchmarks-and-Specs.670032.0.html",
    ),
    "SM7250": Chip(
        "Snapdragon 765G", "Snapdragon 765G · 2019", 0.59, 17.1, True,
        "Figures from third-party databases.", "https://www.cpu-monkey.com/en/cpu-qualcomm_snapdragon_765g",
    ),
}


def _of(vessel: Mapping[str, Any], kind: str) -> list[Mapping[str, Any]]:
    return [r for r in vessel.get("resources") or [] if isinstance(r, Mapping) and r.get("kind") == kind]


def _text(resource: Mapping[str, Any]) -> str:
    return " ".join(str(part) for part in [resource.get("model") or "", *(resource.get("details") or [])])


def _soc(vessel: Mapping[str, Any]) -> Chip | None:
    for cpu in _of(vessel, "cpu"):
        if match := re.match(r"SM\d{4}", str(cpu.get("model"))):
            return SOCS.get(match.group())
    return None


_GPUS: tuple[tuple[Chip, Callable[[str, str], bool]], ...] = (
    (GTX_1070, lambda gpu, cpu: bool(re.search(r"GeForce GTX 1070(?! Ti| with| Laptop)", gpu))),
    # Windows calls many AMD integrated GPUs just "Radeon Graphics", so the processor has to say which.
    (RAPHAEL_IGPU, lambda gpu, cpu: "Radeon(TM) Graphics" in gpu and bool(re.search(r"Ryzen \d 7\d{3}X?\b", cpu))),
    (ORIN_NANO_SUPER, lambda gpu, cpu: "Orin" in gpu and "Orin Nano" in cpu and "Super" in cpu),
)


def gpu_chips(vessel: Mapping[str, Any]) -> list[tuple[Chip, Mapping[str, Any] | None]]:
    """Each recognised graphics processor with its own resource row; a phone is rated by its chip."""
    if soc := _soc(vessel):
        return [(soc, None)]
    processor = " ".join(_text(cpu) for cpu in _of(vessel, "cpu"))
    found = []
    for gpu in _of(vessel, "gpu"):
        chip = next((chip for chip, matches in _GPUS if matches(_text(gpu), processor)), None)
        if chip:
            found.append((chip, gpu))
    return found


def _memory_gib(vessel: Mapping[str, Any], chip: Chip, row: Mapping[str, Any] | None) -> float | None:
    rows = _of(vessel, "memory") if chip.shared else [row or {}]
    mib = next((r.get("memoryMiB") for r in rows if isinstance(r.get("memoryMiB"), int | float)), None)
    return mib / 1024 if mib else None


def model_size(memory_gib: float, shared: bool) -> int:
    """Billions of parameters that should fit at 4-bit, rounded down."""
    share = SHARED_SHARE if shared else DEDICATED_SHARE
    return int(memory_gib * share * GB_PER_GIB / GB_PER_BILLION)


def rating(vessel: Mapping[str, Any]) -> dict[str, Any] | None:
    chips = gpu_chips(vessel)
    if not chips:
        return None
    best, row = max(chips, key=lambda pair: pair[0].tflops)
    count = sum(1 for chip, _ in chips if chip == best)
    compute = f"{f'{count}× ' if count > 1 else ''}{best.tflops:g} TFLOPS FP32"
    if best.accelerator:
        compute += f" · {best.accelerator}"
    memory = _memory_gib(vessel, best, row)
    llm = f"{best.bandwidth_gbs:g} GB/s{' shared' if best.shared else ''}"
    if memory and (size := model_size(memory, best.shared)):
        llm += f" · about a {size}B model{' per GPU' if count > 1 else ''}"
    seen = dict.fromkeys(chip for chip, _ in chips)
    return {
        "generation": best.generation, "compute": compute, "llm": llm,
        "totalTflops": round(sum(chip.tflops for chip, _ in chips), 2),
        "notes": [f"{chip.name}: {chip.basis}" for chip in seen],
    }


def annotate(vessels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add a rating to each recognised vessel and rank those by the FP32 total of their graphics processors."""
    rated = [(vessel, value) for vessel in vessels if (value := rating(vessel))]
    totals = [value["totalTflops"] for _, value in rated]
    for vessel, value in rated:
        value["rank"] = 1 + sum(total > value["totalTflops"] for total in totals)
        value["ranked"] = len(rated)
    ratings = {id(vessel): value for vessel, value in rated}
    return [{**vessel, "rating": ratings.get(id(vessel))} for vessel in vessels]
