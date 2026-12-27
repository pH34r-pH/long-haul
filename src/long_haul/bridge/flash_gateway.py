"""Transport-neutral Flash gateway operations: claim, complete, issue a pairing code.

Each returns ``(http_status, json_body)``. The Azure Function wraps these for browsers; the
bridge wraps ``claim`` and ``complete`` for the enrolled phone. Standard-library only.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import flash_jobs as jobs
from .flash_sessions import FlashLedger, PairingError, ReplayError

Reply = tuple[int, dict[str, Any]]


def claim(key: bytes) -> Reply:
    return 200, jobs.claim(key)


def complete(ledger: FlashLedger, key: bytes, body: object, *, source: str, vessel_id: str | None = None) -> Reply:
    if not isinstance(body, Mapping) or not isinstance(body.get("token"), str):
        return 400, {"error": "malformed request"}
    try:
        accepted = jobs.verify(key, body["token"], body.get("result"))
    except jobs.ClaimError:
        return 410, {"error": "that job is invalid or has expired; claim a new one"}
    except jobs.ResultRejected:
        return 422, {"error": "the result did not match the verifier"}
    try:
        session_id, secret = ledger.record_session(
            contract_id=jobs.CONTRACT_ID, job_id=accepted["job_id"], attempt_id=accepted["attempt_id"],
            tier=jobs.TIER, source=source, vessel_id=vessel_id)
    except ReplayError:
        return 409, {"error": "that job was already accepted"}
    return 200, {"accepted": True, "sessionId": session_id, "sessionSecret": secret, "contractId": jobs.CONTRACT_ID}


def pair_code(ledger: FlashLedger, body: object) -> Reply:
    if not isinstance(body, Mapping) or not isinstance(body.get("sessionId"), str) or not isinstance(body.get("sessionSecret"), str):
        return 400, {"error": "malformed request"}
    try:
        return 200, {"code": ledger.issue_code(body["sessionId"], body["sessionSecret"]), "expiresInSeconds": 600}
    except PairingError:
        return 404, {"error": "unknown session"}
