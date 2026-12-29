"""Compare two implementations of the same pinned projects at the same hosted rates."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .local_handoff import digest, load_record
from .local_project import project_receipt
from .local_usage import report

Count = Annotated[int, Field(ge=0)]
Amount = Annotated[Decimal, Field(ge=0, max_digits=20, decimal_places=10)]
Name = Annotated[str, Field(min_length=1)]
Runs = Annotated[list[Name], Field(min_length=1)]


class _Row(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Turn(_Row):
    id: Name
    phase: Literal["handoff", "implementation", "escalation", "review", "planning"]
    input_tokens: Count
    cached_input_tokens: Count
    output_tokens: Count
    reasoning_output_tokens: Count
    cache_write_input_tokens: Literal[0] = 0


class Arm(_Row):
    turns: list[Turn] = Field(min_length=1)
    projects: dict[Name, Runs] = Field(min_length=1)
    energy_wh: Amount
    other_usd: Amount


class Prices(_Row):
    model: Name
    as_of: Name
    input_per_million: Amount
    cached_per_million: Amount
    output_per_million: Amount
    usd_per_kwh: Amount


class Study(_Row):
    prices: Prices
    energy_scope: Name
    direct: Arm
    supervised: Arm


def _local(folder, runs, seen):
    pin = None
    previous = None
    counts = {"calls": 0, "input_tokens": 0, "generated_tokens": 0}
    for name in runs:
        path = (folder / name).resolve()
        if not path.is_relative_to(folder) or path in seen:
            raise ValueError("duplicate or external plan run")
        seen.add(path)
        usage = report(path)
        result = load_record(path / "plan-result.json")
        if (
            usage["scope"] != "plan"
            or usage["unmetered_calls"]
            or usage["disposition"] != result["disposition"]
        ):
            raise ValueError("inconsistent or unmetered plan")
        if result.get("reply_to") != previous:
            raise ValueError("missing or reordered escalation")
        current = (
            result["base_commit"],
            digest(load_record(path / "admission.json")),
            digest(load_record(path / "validators.json")),
        )
        if result["admission"] != current[1] or (pin and current != pin):
            raise ValueError("project changed across runs")
        pin = current
        for k in counts:
            counts[k] += usage[k]
        accepted = result["disposition"] == "ACCEPTED"
        if accepted:
            if (
                path != (folder / runs[-1]).resolve()
                or project_receipt(path, result) != result["verification"]
            ):
                raise ValueError("invalid final project receipt")
        else:
            previous = result["escalation"]["request_id"]
    return pin, accepted, counts


def _arm(arm, rates, folder, seen):
    cost = Decimal(0)
    tokens = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    phases = {}
    for t in arm.turns:
        if (
            t.id in seen
            or t.cached_input_tokens > t.input_tokens
            or t.reasoning_output_tokens > t.output_tokens
        ):
            raise ValueError("duplicate turn or inconsistent token counts")
        seen.add(t.id)
        for k in tokens:
            tokens[k] += getattr(t, k)
        amount = (
            (t.input_tokens - t.cached_input_tokens) * rates.input_per_million
            + t.cached_input_tokens * rates.cached_per_million
            + t.output_tokens * rates.output_per_million
        ) / 1_000_000
        cost += amount
        phases[t.phase] = phases.get(t.phase, Decimal(0)) + amount
    verified = []
    pins = {}
    local = {"calls": 0, "input_tokens": 0, "generated_tokens": 0}
    for name, runs in arm.projects.items():
        pin, accepted, counts = _local(folder, runs, seen)
        if pin in pins.values():
            raise ValueError("repeated project admission")
        pins[name] = pin
        if accepted:
            verified.append(name)
        for k in local:
            local[k] += counts[k]
    electricity = arm.energy_wh * rates.usd_per_kwh / 1000
    total = cost + electricity + arm.other_usd
    return pins, {
        "verified": sorted(verified),
        "hosted_tokens": tokens,
        "hosted_usd": cost,
        "phases_usd": phases,
        "local": local,
        "electricity_usd": electricity,
        "other_usd": arm.other_usd,
        "estimated_usd": total,
        "per_verified_usd": total / len(verified) if verified else None,
    }


def compare(path: Path):
    study = Study.model_validate_json(path.read_bytes())
    folder = path.resolve().parent
    seen = set()
    pins, direct = _arm(study.direct, study.prices, folder, seen)
    paired, supervised = _arm(study.supervised, study.prices, folder, seen)
    if pins != paired or direct["local"]["calls"]:
        raise ValueError(
            "require matching admissions and validators with no local inference in direct arm"
        )
    equal = bool(direct["verified"]) and direct["verified"] == supervised["verified"]
    delta = direct["estimated_usd"] - supervised["estimated_usd"] if equal else None
    return {
        "prices": study.prices.model_dump(mode="json"),
        "energy_scope": study.energy_scope,
        "projects": len(pins),
        "direct": direct,
        "supervised": supervised,
        "estimated_savings_usd": delta,
    }
