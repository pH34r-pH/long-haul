"""Electricity: unit conversions, tariff maths and honest power observations.

    incremental_kWh = (active_system_W - idle_system_W) * hours / 1000
    cost            = incremental_kWh * rate

The rate is a price per kWh in the person's own currency (default 0.16). Measured power is kept
apart from estimated power, and graphics-card board power alone never claims to be whole-PC cost.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Protocol

DEFAULT_RATE = 0.16  # per kWh, major currency unit
DEFAULT_SUBSCRIPTION = 20.0  # per month, user editable; a comparison only
HOURS_PER_MONTH = 24 * 30

SCOPE_SYSTEM = "whole_pc"
SCOPE_GPU_ONLY = "graphics_card_only"
SCOPE_ESTIMATE = "estimate"
SCOPE_UNKNOWN = "unavailable"


@dataclass(frozen=True)
class PowerObservation:
    """What we know about extra power draw while the assistant works."""

    watts: float | None  # incremental watts above idle, when known
    source: str  # measured | estimated | unavailable
    scope: str  # whole_pc | graphics_card_only | estimate | unavailable
    low: float | None = None
    high: float | None = None


def kwh(watts: float, hours: float) -> float:
    if watts < 0 or hours < 0:
        raise ValueError("watts and hours must not be negative")
    return watts * hours / 1000.0


def incremental_kwh(active_w: float, idle_w: float | None, hours: float) -> float:
    """Energy above idle. Without an idle reading the whole draw is charged (the safe, higher side)."""
    extra = active_w - (idle_w or 0.0)
    return kwh(max(extra, 0.0), hours)


def cost(kwh_used: float, rate_per_kwh: float) -> float:
    if rate_per_kwh < 0:
        raise ValueError("rate must not be negative")
    return kwh_used * rate_per_kwh


def cost_cents(extra_watts: float, seconds: float, rate_per_kwh: float) -> float:
    """Cents (1/100 of the currency unit) for `seconds` of `extra_watts`: the S2 formula."""
    return cost(kwh(extra_watts, seconds / 3600.0), rate_per_kwh) * 100.0


def per_hour_cents(extra_watts: float, rate_per_kwh: float) -> float:
    return cost_cents(extra_watts, 3600.0, rate_per_kwh)


def monthly_cost(extra_watts: float, hours_per_day: float, rate_per_kwh: float, days: int = 30) -> float:
    return cost(kwh(extra_watts, hours_per_day * days), rate_per_kwh)


def nonstop_month_cost(extra_watts: float, rate_per_kwh: float) -> float:
    return cost(kwh(extra_watts, HOURS_PER_MONTH), rate_per_kwh)


def reply_cost(obs: PowerObservation, seconds: float, rate: float) -> float | None:
    """Cents for one reply, or None when power is unavailable (never a made-up number)."""
    return None if obs.watts is None else cost_cents(obs.watts, seconds, rate)


def estimate_from_limits(power_limit_w: list[float | None], low_share: float = 0.6,
                         high_share: float = 1.0) -> PowerObservation:
    if not power_limit_w or any(v is None for v in power_limit_w):
        return PowerObservation(None, "unavailable", SCOPE_UNKNOWN)
    total = float(sum(power_limit_w))  # type: ignore[arg-type]
    return PowerObservation(round(total * (low_share + high_share) / 2, 1), "estimated", SCOPE_ESTIMATE,
                            round(total * low_share, 1), round(total * high_share, 1))


def observation_from_samples(active_gpu_w: list[float], idle_gpu_w: list[float] | None,
                             system_active_w: float | None = None,
                             system_idle_w: float | None = None) -> PowerObservation:
    """Measured power. Whole-PC readings win; otherwise graphics-card power is labelled as such."""
    if system_active_w is not None and system_idle_w is not None:
        extra = max(system_active_w - system_idle_w, 0.0)
        return PowerObservation(round(extra, 1), "measured", SCOPE_SYSTEM)
    if not active_gpu_w:
        return PowerObservation(None, "unavailable", SCOPE_UNKNOWN)
    avg = sum(active_gpu_w) / len(active_gpu_w)
    idle = (sum(idle_gpu_w) / len(idle_gpu_w)) if idle_gpu_w else 0.0
    return PowerObservation(round(max(avg - idle, 0.0), 1), "measured", SCOPE_GPU_ONLY)


def comparison(extra_watts: float | None, rate: float, hours_per_day: float = 1.0,
               subscription: float = DEFAULT_SUBSCRIPTION) -> dict[str, object]:
    """The honest local-versus-plan panel. Caveats are part of the data, not decoration."""
    data: dict[str, object] = {
        "hours_per_day": hours_per_day, "rate": rate, "subscription_per_month": subscription,
        "caveat": ("Doesn't include what your PC cost. Free plans exist; the cloud may answer harder "
                   "questions better."),
    }
    if extra_watts is None:
        data.update(local_per_month=None, nonstop_per_month=None, kwh_per_month=None)
        return data
    data.update(local_per_month=round(monthly_cost(extra_watts, hours_per_day, rate), 2),
                nonstop_per_month=round(nonstop_month_cost(extra_watts, rate), 2),
                kwh_per_month=round(kwh(extra_watts, hours_per_day * 30), 2))
    return data


# ---------------------------------------------------------------- power sampling

class PowerSampler(Protocol):
    def gpu_watts(self) -> list[float]: ...


class NvidiaSmiSampler:
    """Reads `power.draw` per card. Read-only and cheap; returns [] when unavailable."""

    def gpu_watts(self) -> list[float]:
        try:
            out = subprocess.check_output(["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
                                          text=True, stderr=subprocess.DEVNULL, timeout=5,
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return []
        values = []
        for line in out.splitlines():
            try:
                values.append(float(line.strip()))
            except ValueError:
                continue
        return values
