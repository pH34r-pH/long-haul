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


UNANSWERED_RETRY_SECONDS = 10


@dataclass(frozen=True)
class Decision:
    """The policy's answer. `answered` is False when it could not say: a timeout, a crash or no JSON."""

    admitted: bool
    reason: str
    checked: float = field(default_factory=time.time)
    detail: dict[str, Any] | None = None
    answered: bool = True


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
        return Decision(False, f"admission policy did not answer: {error}", answered=False)
    detail = _last_json_object(done.stdout)
    described = ""
    if detail:
        described = str(detail.get("reason") or (f"mode {detail['mode']}" if detail.get("mode") else ""))
    if done.returncode == 3:
        return Decision(False, described or "deferred by policy", detail=detail)
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-1:] or [""]
        return Decision(False, f"admission policy exited {done.returncode}: {tail[0][:200]}", detail=detail,
                        answered=False)
    if not detail or not isinstance(detail.get("admitted"), bool):
        return Decision(False, "admission policy printed no JSON object with an 'admitted' boolean", detail=detail,
                        answered=False)
    return Decision(detail["admitted"], described or ("admitted" if detail["admitted"] else "deferred"), detail=detail)


class AdmissionCache:
    """Re-asks the policy at most every `recheck_seconds` unless a caller wants a fresher answer.

    A policy that did not answer is asked again after `UNANSWERED_RETRY_SECONDS` instead.
    """

    def __init__(self, hook: AdmissionHook | None):
        self.hook = hook
        self._last: Decision | None = None
        self._lock = threading.Lock()
        self._checked_at = 0.0

    @property
    def last(self) -> Decision | None:
        return self._last

    def get(self, max_age: float | None = None) -> Decision:
        if self.hook is None:
            return evaluate(None)
        limit = self.hook.recheck_seconds if max_age is None else min(max_age, self.hook.recheck_seconds)
        with self._lock:
            if self._last is not None and not self._last.answered:
                limit = min(limit, UNANSWERED_RETRY_SECONDS)
            if self._last is None or time.monotonic() - self._checked_at >= limit:
                self._last = evaluate(self.hook)
                self._checked_at = time.monotonic()
            return self._last
