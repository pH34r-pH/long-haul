"""Ask the host's policy whether local inference may run now (for example Anchorage's schedule)."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .config import AdmissionHook

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class Decision:
    admitted: bool
    reason: str
    checked: float = field(default_factory=time.time)
    detail: dict[str, Any] | None = None


def _last_json_object(text: str) -> dict[str, Any] | None:
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return None


def evaluate(hook: AdmissionHook | None) -> Decision:
    if hook is None:
        return Decision(True, "no admission policy configured")
    try:
        done = subprocess.run(list(hook.command), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=hook.timeout_seconds, creationflags=_NO_WINDOW, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return Decision(False, f"admission policy did not answer: {error}")
    detail = _last_json_object(done.stdout)
    described = ""
    if detail:
        described = str(detail.get("reason") or (f"mode {detail['mode']}" if detail.get("mode") else ""))
    if done.returncode == 3:
        return Decision(False, described or "deferred by policy", detail=detail)
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-1:] or [""]
        return Decision(False, f"admission policy exited {done.returncode}: {tail[0][:200]}", detail=detail)
    if not detail or not isinstance(detail.get("admitted"), bool):
        return Decision(False, "admission policy printed no JSON object with an 'admitted' boolean", detail=detail)
    return Decision(detail["admitted"], described or ("admitted" if detail["admitted"] else "deferred"), detail=detail)


class AdmissionCache:
    """Re-asks the policy at most every `recheck_seconds` unless a caller wants a fresher answer."""

    def __init__(self, hook: AdmissionHook | None):
        self.hook = hook
        self._last: Decision | None = None
        self._lock = threading.Lock()

    @property
    def last(self) -> Decision | None:
        return self._last

    def get(self, max_age: float | None = None) -> Decision:
        if self.hook is None:
            return evaluate(None)
        limit = self.hook.recheck_seconds if max_age is None else max_age
        with self._lock:
            if self._last is None or time.time() - self._last.checked >= limit:
                self._last = evaluate(self.hook)
            return self._last
