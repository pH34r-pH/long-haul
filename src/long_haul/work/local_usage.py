"""Local counters for one task or plan invocation. Never used for acceptance."""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    version: Literal[1] = 1
    scope: Literal["plan", "task"]
    disposition: str = "ERROR"
    calls: int = Field(default=0, ge=0)
    unmetered_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    generated_tokens: int = Field(default=0, ge=0)
    completion_seconds: float = Field(default=0.0, ge=0)
    wall_seconds: float = Field(default=0.0, ge=0)


_active: ContextVar[tuple[Usage, ...]] = ContextVar("local_usage", default=())


@contextmanager
def measure(out: Path, scope: str, summary: dict):
    """A nested task contributes to both its own counters and its enclosing plan."""
    row = Usage(scope=scope)
    token = _active.set((*_active.get(), row))
    start = time.monotonic()
    try:
        yield
        row.disposition = summary["disposition"]
    finally:
        _active.reset(token)
        row.wall_seconds = time.monotonic() - start
        (out / "usage.json").write_text(row.model_dump_json(indent=2), encoding="utf8")


def complete(session, prompt, count, **options):
    """Count even calls whose reply is malformed, rejected or never returned."""
    start = time.monotonic()
    generated = None
    try:
        result = session.complete(prompt, count, **options)
        generated = result[1].get("generated_tokens")
        return result
    finally:
        duration = time.monotonic() - start
        for row in _active.get():
            row.calls += 1
            row.completion_seconds += duration
            row.input_tokens += count
            if type(generated) is int and generated >= 0:
                row.generated_tokens += generated
            else:
                row.unmetered_calls += 1


def report(folder: Path, input_rate=None, output_rate=None):
    usage = Usage.model_validate_json((folder / "usage.json").read_bytes())
    if (
        usage.model_fields_set != set(Usage.model_fields)
        or usage.unmetered_calls > usage.calls
    ):
        raise ValueError("incomplete or inconsistent usage record")
    result = usage.model_dump()
    if input_rate is None and output_rate is None:
        return result
    try:
        rates = [Decimal(str(x)) for x in (input_rate, output_rate)]
    except InvalidOperation as exc:
        raise ValueError(
            "supply both input and output USD rates per million tokens"
        ) from exc
    if any(not x.is_finite() or x < 0 or x > 1_000_000 for x in rates):
        raise ValueError("rates must be finite and between 0 and 1000000")
    result.update(
        input_per_million=str(rates[0]),
        output_per_million=str(rates[1]),
        same_token_api_usd=None,
    )
    if not usage.unmetered_calls:
        amount = (
            usage.input_tokens * rates[0] + usage.generated_tokens * rates[1]
        ) / 1_000_000
        result["same_token_api_usd"] = str(amount)
    return result
