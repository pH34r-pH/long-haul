"""Bounded local qualification: replace estimates with what this PC actually measured.

One short generation, hard-capped in time and tokens. Records time to first reply (startup plus
prefill), decode speed, graphics memory in use, and incremental power when a sensor is available.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .energy import PowerSampler, observation_from_samples
from .lifecycle import Engine, EngineError

PROMPT = "In two short sentences, say what you can help me with today."


@dataclass(frozen=True)
class CalibrationResult:
    model_id: str
    placement: str
    completed: bool
    first_reply_s: float | None
    decode_tps: float | None
    completion_tokens: int
    peak_vram_gb: float | None
    incremental_watts: float | None
    power_scope: str
    measured_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CalibrationLimits:
    """Hard bounds on one calibration run, plus the clock used to time it."""

    max_seconds: float = 90.0
    max_tokens: int = 64
    clock: Callable[[], float] = time.monotonic


class _Progress:
    """What one calibration stream has produced so far."""

    def __init__(self) -> None:
        self.first: float | None = None
        self.last: float | None = None
        self.tokens = 0
        self.peak: float | None = None

    def token(self, now: float, used: float | None) -> None:
        self.first = self.first if self.first is not None else now
        self.last, self.tokens = now, self.tokens + 1
        self.peak = used if self.peak is None or (used is not None and used > self.peak) else self.peak

    def decode_tps(self) -> float | None:
        if self.first is not None and self.last is not None and self.last > self.first and self.tokens > 1:
            return round((self.tokens - 1) / (self.last - self.first), 1)
        return None


def _stream_probe(engine: Engine, cancel: threading.Event, gpu_memory_gb: Callable[[], float | None],
                  limits: CalibrationLimits) -> tuple[_Progress, bool]:
    """Stream the fixed prompt; returns the progress made and whether the run completed unaided."""
    progress = _Progress()
    try:
        for kind, data in engine.stream_chat([{"role": "user", "content": PROMPT}], max_tokens=limits.max_tokens,
                                             cancel=cancel):
            if kind == "token":
                progress.token(limits.clock(), gpu_memory_gb())
                if progress.tokens >= limits.max_tokens:
                    cancel.set()
            elif kind == "usage" and data.get("completion_tokens"):
                progress.tokens = int(data["completion_tokens"])
        return progress, not (cancel.is_set() and progress.tokens < limits.max_tokens)
    except EngineError:
        return progress, False


def run_calibration(engine: Engine, *, model_id: str, placement: str, sampler: PowerSampler | None = None,
                    gpu_memory_gb: Callable[[], float | None] = lambda: None,
                    limits: CalibrationLimits | None = None) -> CalibrationResult:
    """Never runs longer than `limits.max_seconds` nor generates more than `limits.max_tokens` tokens."""
    limits = limits or CalibrationLimits()
    cancel = threading.Event()
    timer = threading.Timer(limits.max_seconds, cancel.set)
    timer.daemon = True
    timer.start()
    idle = sampler.gpu_watts() if sampler else []
    samples: list[list[float]] = []
    stop = threading.Event()

    def sample() -> None:
        while sampler and not stop.wait(0.5):
            samples.append(sampler.gpu_watts())

    sampler_thread = threading.Thread(target=sample, name="home-power-sampler", daemon=True)
    sampler_thread.start()
    started = limits.clock()
    try:
        progress, completed = _stream_probe(engine, cancel, gpu_memory_gb, limits)
    finally:
        stop.set()
        timer.cancel()
    active = [sum(s) / len(s) for s in samples if s]
    obs = observation_from_samples([sum(active) / len(active)] if active else [], [sum(idle)] if idle else None)
    first = progress.first
    return CalibrationResult(model_id, placement, completed, round(first - started, 2) if first else None,
                             progress.decode_tps(), progress.tokens, progress.peak, obs.watts, obs.scope,
                             datetime.now(UTC).isoformat(timespec="seconds"))


def save_calibration(path: Path, result: CalibrationResult) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result.to_dict(), indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_calibration(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if data.get("completed") else None
    except (OSError, ValueError):
        return None
