"""Deterministic model recommendation with plain-English fit explanations.

Rules (from the Home blueprint):
  * filter the catalog by runtime, placement, memory headroom, free disk and measured evidence;
  * recommend the highest-quality *qualified* option, labelling experimental placements;
  * never sum graphics-card capacities as if interchangeable; unknown stays unknown;
  * remaining download bytes come from the manifest minus verified cached files.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

from .catalog import Catalog, CatalogModel, Evidence, Placement
from .discovery import GpuInfo, HardwareProfile, driver_at_least

GIB = 1024 ** 3
DEFAULT_HEADROOM_BYTES = 2 * GIB
STALE_AFTER_DAYS = 180
# Heuristic share of the board power limit drawn while generating. Used only until measured.
WATTS_LOW_SHARE, WATTS_HIGH_SHARE = 0.6, 1.0

REASON_TEXT = {
    "no_nvidia_gpu": "No compatible graphics card was found.",
    "not_enough_gpus": "This assistant needs a second graphics card.",
    "gpu_memory_low": "Your graphics card has less memory than this assistant needs.",
    "gpu_memory_unknown": "We couldn't read how much memory your graphics card has, so we can't promise it fits.",
    "driver_too_old": "Your graphics driver is too old. Updating it from NVIDIA usually fixes this.",
    "driver_unknown": "We couldn't read your graphics driver version.",
    "ram_low": "Your PC needs more memory (RAM) for this assistant.",
    "ram_unknown": "We couldn't read how much memory (RAM) your PC has.",
    "disk_low": "There isn't enough free disk space.",
    "runtime_missing": "The program that runs the assistant isn't available on this PC.",
    "unqualified_model": "A small assistant for PCs without a graphics card isn't ready yet.",
    "stale_benchmark": "The speed we measured on similar PCs is more than six months old.",
}


@dataclass(frozen=True)
class Reason:
    code: str
    message: str
    detail: str = ""


@dataclass(frozen=True)
class Candidate:
    model_id: str
    model_name: str
    size_label: str
    blurb: str
    placement: str
    placement_label: str
    evidence_status: str  # measured | stale | provisional | calibrated
    experimental: bool
    download_bytes: int
    total_bytes: int
    context_tokens: int
    tps: tuple[float, float] | None
    tps_basis: str | None
    watts: tuple[float, float] | None
    watts_basis: str | None  # measured | estimated | None
    release_pending: bool
    devices: tuple[int, ...]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Recommendation:
    tier: str  # full | light | none
    headline: str
    primary: Candidate | None
    alternative: Candidate | None
    reasons: tuple[Reason, ...]
    under_the_hood: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------- one model against one machine

@dataclass
class _Fit:
    placement: Placement | None = None
    devices: tuple[GpuInfo, ...] = ()
    failures: list[Reason] = field(default_factory=list)


def _remaining_bytes(model: CatalogModel, cached: dict[str, int]) -> int:
    return sum(max(0, f.size_bytes - min(cached.get(f"{model.id}/{f.name}", 0), f.size_bytes)) for f in model.files)


def _check_placement(placement: Placement, hw: HardwareProfile) -> tuple[tuple[GpuInfo, ...], list[Reason]]:
    failures: list[Reason] = []
    gpus = sorted(hw.nvidia_gpus, key=lambda g: (g.vram_free_mib or g.vram_total_mib or -1), reverse=True)
    chosen = tuple(gpus[: placement.min_gpus])
    if not gpus:
        return (), [Reason("no_nvidia_gpu", REASON_TEXT["no_nvidia_gpu"])]
    if len(gpus) < placement.min_gpus:
        failures.append(Reason("not_enough_gpus", REASON_TEXT["not_enough_gpus"],
                               f"{len(gpus)} found, {placement.min_gpus} needed"))
        return chosen, failures
    for gpu in chosen:  # each device is judged on its own; capacities are never pooled
        have = gpu.vram_free_mib if gpu.vram_free_mib is not None else gpu.vram_total_mib
        if have is None:
            failures.append(Reason("gpu_memory_unknown", REASON_TEXT["gpu_memory_unknown"], gpu.name))
        elif have < placement.min_vram_mib_each:
            failures.append(Reason("gpu_memory_low", REASON_TEXT["gpu_memory_low"],
                                   f"{gpu.name}: {have} MiB available, {placement.min_vram_mib_each} MiB needed"))
        ok = driver_at_least(gpu.driver, placement.min_driver)
        if ok is False:
            failures.append(Reason("driver_too_old", REASON_TEXT["driver_too_old"],
                                   f"{gpu.name}: driver {gpu.driver}, {placement.min_driver} needed"))
        elif ok is None:
            failures.append(Reason("driver_unknown", REASON_TEXT["driver_unknown"], gpu.name))
    ram = hw.ram_available_bytes if hw.ram_available_bytes is not None else hw.ram_total_bytes
    if ram is None:
        failures.append(Reason("ram_unknown", REASON_TEXT["ram_unknown"]))
    elif ram < placement.min_ram_bytes:
        failures.append(Reason("ram_low", REASON_TEXT["ram_low"],
                               f"{ram / GIB:.0f} GB available, {placement.min_ram_bytes / GIB:.0f} GB needed"))
    if not hw.runtime_available:
        failures.append(Reason("runtime_missing", REASON_TEXT["runtime_missing"]))
    return chosen, failures


def _fit(model: CatalogModel, hw: HardwareProfile, remaining: int, headroom: int) -> _Fit:
    fit = _Fit()
    if not model.qualified:
        fit.failures.append(Reason("unqualified_model", REASON_TEXT["unqualified_model"], model.id))
        return fit
    if not model.needs_gpu or not model.placements:
        fit.failures.append(Reason("unqualified_model", REASON_TEXT["unqualified_model"], model.id))
        return fit
    seen: set[str] = set()
    for placement in model.placements:
        devices, failures = _check_placement(placement, hw)
        if not failures:
            fit.placement, fit.devices = placement, devices
            break
        for failure in failures:
            if failure.code not in seen:
                seen.add(failure.code)
                fit.failures.append(failure)
    if fit.placement is not None:
        fit.failures.clear()
        need = remaining + headroom
        if hw.disk_free_bytes is not None and hw.disk_free_bytes < need:
            fit.placement = None
            fit.failures.append(Reason(
                "disk_low", REASON_TEXT["disk_low"] + f" You need about {need / GIB:.0f} GB free.",
                f"{hw.disk_free_bytes} bytes free, {need} needed"))
    return fit


def _evidence_for(placement: Placement, devices: tuple[GpuInfo, ...]) -> Evidence | None:
    classes = {g.gpu_class for g in devices}
    if len(classes) != 1:
        return None
    matches = [e for e in placement.evidence if e.gpu_class in classes and e.gpu_count == len(devices)]
    return max(matches, key=lambda e: e.measured_at) if matches else None


def _watts_estimate(evidence: Evidence | None, fit: _Fit) -> tuple[tuple[float, float] | None, str | None]:
    """Measured incremental watts when the benchmark has them, else a share of the cards' power limits."""
    if evidence is not None and evidence.incremental_watts is not None:
        return (evidence.incremental_watts,) * 2, "measured"
    limits = [g.power_limit_w for g in fit.devices]
    if limits and all(v is not None for v in limits):
        total = float(sum(limits))  # type: ignore[arg-type]
        return (round(total * WATTS_LOW_SHARE, 1), round(total * WATTS_HIGH_SHARE, 1)), "estimated"
    return None, None


def _candidate(model: CatalogModel, fit: _Fit, remaining: int, today: date,
               calibration: dict[str, Any] | None, stale_days: int) -> tuple[Candidate, list[Reason]]:
    placement = fit.placement
    assert placement is not None
    extra: list[Reason] = []
    evidence = _evidence_for(placement, fit.devices)
    status, tps, basis = "provisional", None, None
    if evidence is not None:
        age = (today - date.fromisoformat(evidence.measured_at)).days
        status = "measured" if age <= stale_days else "stale"
        tps, basis = (evidence.decode_tps_min, evidence.decode_tps_max), evidence.id
        if status == "stale":
            extra.append(Reason("stale_benchmark", REASON_TEXT["stale_benchmark"], f"{evidence.id}: {age} days old"))
    watts, watts_basis = _watts_estimate(evidence, fit)
    if calibration and calibration.get("model_id") == model.id:  # measured on this PC replaces every estimate
        status = "calibrated"
        if calibration.get("decode_tps"):
            tps, basis = (calibration["decode_tps"],) * 2, "calibration"
        if calibration.get("incremental_watts"):
            watts, watts_basis = (calibration["incremental_watts"],) * 2, "measured"
    notes = []
    if status == "provisional":
        notes.append("Not yet measured on a PC like yours. Expect a short pause the first time you ask something.")
    return Candidate(
        model_id=model.id, model_name=model.name, size_label=model.size_label, blurb=model.blurb,
        placement=placement.profile, placement_label=placement.label, evidence_status=status,
        experimental=placement.experimental or status == "provisional", download_bytes=remaining,
        total_bytes=model.total_bytes, context_tokens=model.context_tokens, tps=tps, tps_basis=basis,
        watts=watts, watts_basis=watts_basis, release_pending=model.release_pending,
        devices=tuple(g.ordinal for g in fit.devices), notes=tuple(notes)), extra


# ---------------------------------------------------------------- the recommendation

def _evaluation_record(model: CatalogModel, fit: _Fit) -> dict[str, Any]:
    return {"model": model.id, "fits": fit.placement is not None,
            "placement": fit.placement.profile if fit.placement else None,
            "failures": [f.code for f in fit.failures]}


def _headline(tier: str, model: CatalogModel) -> str:
    if tier == "full":
        return f"Your PC can run {model.name} — privately, on your own graphics card."
    return (f"Your PC can run a smaller, faster assistant ({model.name}, {model.size_label}). "
            "Good for everyday writing and summaries.")


def recommend(hw: HardwareProfile, catalog: Catalog, *, cached_bytes: dict[str, int] | None = None,  # key: 'model/file'
              today: date | None = None, calibration: dict[str, Any] | None = None,
              headroom_bytes: int = DEFAULT_HEADROOM_BYTES, stale_days: int = STALE_AFTER_DAYS) -> Recommendation:
    today = today or datetime.now().astimezone().date()
    cached = cached_bytes or {}
    ranked = sorted(catalog.models, key=lambda m: (-m.quality_rank, m.id))
    top = next((m for m in ranked if m.qualified), None)
    eligible: list[tuple[CatalogModel, Candidate]] = []
    all_reasons: list[Reason] = []
    unqualified: list[Reason] = []
    hood: dict[str, Any] = {"catalog": catalog.version, "evaluated": []}
    for model in ranked:
        remaining = _remaining_bytes(model, cached)
        fit = _fit(model, hw, remaining, headroom_bytes)
        hood["evaluated"].append(_evaluation_record(model, fit))
        if fit.placement is not None:
            candidate, extra = _candidate(model, fit, remaining, today, calibration, stale_days)
            all_reasons.extend(extra)
            eligible.append((model, candidate))
        else:
            (all_reasons if model.qualified else unqualified).extend(fit.failures)
    # De-duplicate reasons by code, keep first detail.
    unique: dict[str, Reason] = {}
    for reason in all_reasons:
        unique.setdefault(reason.code, reason)
    reasons = tuple(unique.values())
    if not eligible:
        if any(r.code == "no_nvidia_gpu" for r in reasons):  # say why the CPU fallback is not offered
            reasons += tuple(unqualified[:1])
        return Recommendation(
            tier="none", primary=None, alternative=None, reasons=reasons, under_the_hood=hood,
            headline="Your PC isn't a match yet. Nothing was installed. Check again after a hardware change.")
    (model, primary) = eligible[0]
    alternative = eligible[1][1] if len(eligible) > 1 else None
    tier = "full" if top is not None and model.id == top.id else "light"
    headline = _headline(tier, model)
    hood.update(profile=primary.placement, devices=list(primary.devices), context_tokens=primary.context_tokens)
    return Recommendation(tier=tier, headline=headline, primary=primary, alternative=alternative,
                          reasons=reasons, under_the_hood=hood)


def describe_hardware(hw: HardwareProfile) -> list[dict[str, Any]]:
    """Lines for the 'Your PC' card: `name · what it means`, with ok=False when unknown or absent."""
    lines: list[dict[str, Any]] = []
    gpus = hw.nvidia_gpus
    if not gpus:
        lines.append({"text": "No NVIDIA graphics card found", "ok": False})
    for gpu in gpus:
        mem = f"{gpu.vram_total_mib / 1024:.0f} GB graphics memory" if gpu.vram_total_mib else "graphics memory unknown"
        lines.append({"text": f"{gpu.name} · {mem}", "ok": gpu.vram_total_mib is not None})
    if hw.ram_total_bytes is not None:
        lines.append({"text": f"{hw.ram_total_bytes / GIB:.0f} GB memory (RAM)", "ok": True})
    else:
        lines.append({"text": "Memory (RAM) unknown", "ok": False})
    if hw.disk_free_bytes is not None:
        lines.append({"text": f"{hw.disk_free_bytes / GIB:.0f} GB free disk space", "ok": True})
    else:
        lines.append({"text": "Free disk space unknown", "ok": False})
    return lines
