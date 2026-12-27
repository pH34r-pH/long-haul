"""Stateless F0 toy job: signed claim tokens and an external verifier.

Contract ``toy-f0-contract-v1`` is the synthetic F0 fixture: one CPU thread, no model,
no GPU, no sensors. The claim token carries its own seed and deadline and is signed with
a server key, so any gateway instance can verify a result without shared state. The
verifier recomputes the answer itself; the worker's word is never evidence. This is a
toy workload, not a hardware qualification, and is labelled as such everywhere it shows.

Standard-library only: it also ships inside the Azure Function.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import secrets
import time
from collections.abc import Callable
from typing import Any

CONTRACT_ID = "toy-f0-contract-v1"
TIER = "F0"
ITEMS = 2000
WALL_SECONDS = 120


class ClaimError(Exception):
    """Token is malformed, forged, or expired."""


class ResultRejected(Exception):
    """The worker's result does not match the verifier's own computation."""


def _numbers(seed: str) -> list[int]:
    rng = random.Random(seed)
    return [rng.randrange(1000) for _ in range(ITEMS)]


def expected(seed: str) -> dict[str, int]:
    numbers = _numbers(seed)
    return {"count": len(numbers), "sum": sum(numbers)}


def _sign(key: bytes, body: str) -> str:
    return base64.urlsafe_b64encode(hmac.new(key, body.encode(), hashlib.sha256).digest()).decode().rstrip("=")


def claim(key: bytes, clock: Callable[[], float] = time.time) -> dict[str, Any]:
    job_id = secrets.token_hex(8)
    payload = {"v": 1, "jid": job_id, "seed": secrets.token_hex(8), "exp": int(clock()) + WALL_SECONDS}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    return {"contractId": CONTRACT_ID, "tier": TIER, "jobId": job_id, "wallSeconds": WALL_SECONDS,
            "fixture": "synthetic_contract_test_only_not_hardware_qualification",
            "input": _numbers(payload["seed"]), "token": f"{body}.{_sign(key, body)}"}


def verify(key: bytes, token: str, result: object, clock: Callable[[], float] = time.time) -> dict[str, str]:
    """Return ``{job_id, attempt_id}`` for an accepted result; raise otherwise."""
    try:
        body, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(key, body)):
            raise ClaimError
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        seed, job_id, deadline = payload["seed"], payload["jid"], payload["exp"]
    except (ValueError, KeyError, TypeError) as error:
        raise ClaimError from error
    if clock() > deadline:
        raise ClaimError
    if result != expected(seed):
        raise ResultRejected
    return {"job_id": job_id, "attempt_id": job_id}
