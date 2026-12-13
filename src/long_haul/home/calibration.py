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


def run_calibration(engine: Engine, *, model_id: str, placement: str, sampler: PowerSampler | None = None,
                    gpu_memory_gb: Callable[[], float | None] = lambda: None, max_seconds: float = 90.0,
                    max_tokens: int = 64, clock: Callable[[], float] = time.monotonic) -> CalibrationResult:
    """Never runs longer than `max_seconds` nor generates more than `max_tokens` tokens."""
    cancel = threading.Event()
    timer = threading.Timer(max_seconds, cancel.set)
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
    started, first, last, tokens, peak = clock(), None, None, 0, None
    completed = False
    try:
        for kind, data in engine.stream_chat([{"role": "user", "content": PROMPT}], max_tokens=max_tokens,
                                             cancel=cancel):
            if kind == "token":
                now = clock()
                first = first if first is not None else now
                last, tokens = now, tokens + 1
                used = gpu_memory_gb()
                peak = used if peak is None or (used is not None and used > peak) else peak
                if tokens >= max_tokens:
                    cancel.set()
            elif kind == "usage" and data.get("completion_tokens"):
                tokens = int(data["completion_tokens"])
        completed = not (cancel.is_set() and tokens < max_tokens)
    except EngineError:
        completed = False
    finally:
        stop.set()
        timer.cancel()
    decode = None
    if first is not None and last is not None and last > first and tokens > 1:
        decode = round((tokens - 1) / (last - first), 1)
    active = [sum(s) / len(s) for s in samples if s]
    obs = observation_from_samples([sum(active) / len(active)] if active else [], [sum(idle)] if idle else None)
    return CalibrationResult(model_id, placement, completed, round(first - started, 2) if first else None, decode,
                             tokens, peak, obs.watts, obs.scope, datetime.now(UTC).isoformat(timespec="seconds"))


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
