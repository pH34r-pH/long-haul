"""Evidence of Flash sessions, and the opt-in pairing that attaches it to an enrolled vessel.

Evidence is created only from a Flash job whose result an external verifier already
accepted; a worker saying it finished is not evidence. A browser session has no
identity unless its owner presses "Remember this session": that issues a short,
single-use, expiring pairing code. Redeeming the code from an authenticated tailnet
caller enrols that caller's device as a vessel and links the session to it.
Only hashes of secrets are stored. Every change is a load-modify-conditional-save
transaction so several stateless workers can share one store.

This module is standard-library only: it also ships inside the Azure Function.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, TypeVar

CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L
CODE_LENGTH = 8
CODE_TTL_S = 600
MAX_SESSIONS = 5000
MAX_VESSELS = 200
MAX_JOBS = 20000
MAX_BAD_REDEEMS = 10
BAD_REDEEM_WINDOW_S = 300
TX_RETRIES = 8

T = TypeVar("T")


class PairingError(Exception):
    """Unknown, expired, or already-used code; deliberately indistinguishable to the caller."""


class RateLimited(Exception):
    pass


class ReplayError(Exception):
    """This attempt was already accepted once."""


class Conflict(Exception):
    """The store changed underneath a transaction too many times."""


class LedgerStore(Protocol):
    def load(self) -> tuple[dict[str, Any], str | None]: ...
    def save(self, state: Mapping[str, Any], token: str | None) -> bool:
        """Persist if nothing changed since ``load`` returned ``token``; return False on conflict."""


class MemoryStore:
    def __init__(self) -> None:
        self.state: dict[str, Any] = {}
        self.version = 0

    def load(self) -> tuple[dict[str, Any], str | None]:
        return json.loads(json.dumps(self.state)), str(self.version)

    def save(self, state: Mapping[str, Any], token: str | None) -> bool:
        if token != str(self.version):
            return False
        self.state, self.version = json.loads(json.dumps(state)), self.version + 1
        return True


class JsonFileStore:
    """Atomic single-file store, adequate for one process."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> tuple[dict[str, Any], str | None]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, None
        return (data if isinstance(data, dict) else {}), None

    def save(self, state: Mapping[str, Any], token: str | None) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, separators=(",", ":"))
        os.replace(tmp, self.path)
        return True


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _trim(table: dict[str, Any], limit: int, age_key: str) -> None:
    while len(table) > limit:
        del table[min(table, key=lambda key: table[key][age_key])]


class FlashLedger:
    def __init__(self, store: LedgerStore, clock: Callable[[], float] = time.time) -> None:
        self.store, self.clock = store, clock
        self._lock = threading.Lock()
        self._bad: list[float] = []

    def _tx(self, change: Callable[[dict[str, Any]], T]) -> T:
        with self._lock:
            for _ in range(TX_RETRIES):
                state, token = self.store.load()
                for table in ("sessions", "vessels", "codes", "jobs"):
                    state.setdefault(table, {})
                result = change(state)
                if self.store.save(state, token):
                    return result
            raise Conflict

    def record_session(self, *, contract_id: str, job_id: str, attempt_id: str, tier: str,
                       source: str = "browser", vessel_id: str | None = None) -> tuple[str, str]:
        """Record a verified result once. Returns (session_id, session_secret); the secret is shown once."""
        session_id, secret = secrets.token_hex(8), secrets.token_urlsafe(24)

        def change(state: dict[str, Any]) -> tuple[str, str]:
            if attempt_id in state["jobs"]:
                raise ReplayError
            now = self.clock()
            state["jobs"][attempt_id] = {"at": now}
            _trim(state["jobs"], MAX_JOBS, "at")
            state["sessions"][session_id] = {
                "secretHash": _hash(secret), "acceptedAt": now, "contractId": contract_id, "jobId": job_id,
                "attemptId": attempt_id, "tier": tier, "source": source, "vesselId": vessel_id}
            _trim(state["sessions"], MAX_SESSIONS, "acceptedAt")
            return session_id, secret

        return self._tx(change)

    def issue_code(self, session_id: str, session_secret: str) -> str:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))

        def change(state: dict[str, Any]) -> str:
            session = state["sessions"].get(session_id)
            if session is None or not hmac.compare_digest(session["secretHash"], _hash(session_secret)):
                raise PairingError
            now = self.clock()
            state["codes"] = {h: c for h, c in state["codes"].items() if c["expires"] > now and c["sessionId"] != session_id}
            state["codes"][_hash(code)] = {"sessionId": session_id, "expires": now + CODE_TTL_S}
            return code

        return self._tx(change)

    def redeem(self, code: str, *, vessel_id: str, name: str, resources: list[dict[str, Any]],
               tailscale_name: str | None) -> dict[str, Any]:
        """Enrol the caller's device and link the session to it."""
        normalized = "".join(ch for ch in code.upper() if ch in CODE_ALPHABET)
        now = self.clock()
        with self._lock:
            self._bad = [t for t in self._bad if now - t < BAD_REDEEM_WINDOW_S]
            if len(self._bad) >= MAX_BAD_REDEEMS:
                raise RateLimited

        def change(state: dict[str, Any]) -> dict[str, Any]:
            entry = state["codes"].pop(_hash(normalized), None) if len(normalized) == CODE_LENGTH else None
            session = state["sessions"].get(entry["sessionId"]) if entry and entry["expires"] > now else None
            full = vessel_id not in state["vessels"] and len(state["vessels"]) >= MAX_VESSELS
            owner = state["vessels"].get(vessel_id, {}).get("tailscaleName")
            if session is None or full or owner not in (None, tailscale_name):
                raise PairingError
            state["vessels"][vessel_id] = {
                "name": name[:80], "resources": resources[:16], "tailscaleName": tailscale_name,
                "enrolledAt": state["vessels"].get(vessel_id, {}).get("enrolledAt", now)}
            session["vesselId"] = vessel_id
            return _evidence(state, vessel_id)

        try:
            return self._tx(change)
        except PairingError:
            with self._lock:
                self._bad.append(now)
            raise

    def enroll(self, *, vessel_id: str, name: str, resources: list[dict[str, Any]], tailscale_name: str | None) -> dict[str, Any]:
        """Enrol a device with no session attached (it may have never used the browser)."""
        now = self.clock()

        def change(state: dict[str, Any]) -> dict[str, Any]:
            known = state["vessels"].get(vessel_id)
            if known is None and len(state["vessels"]) >= MAX_VESSELS:
                raise PairingError
            if known is not None and known.get("tailscaleName") not in (None, tailscale_name):
                raise PairingError  # a vessel id belongs to the device that first enrolled it
            state["vessels"][vessel_id] = {"name": name[:80], "resources": resources[:16], "tailscaleName": tailscale_name,
                                           "enrolledAt": (known or {}).get("enrolledAt", now)}
            return _evidence(state, vessel_id)

        return self._tx(change)

    def enrolled(self) -> list[dict[str, Any]]:
        def change(state: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"id": vid, **vessel, "priorSessions": _evidence(state, vid)["priorSessions"]}
                    for vid, vessel in state["vessels"].items()]
        state, _ = self.store.load()
        for table in ("sessions", "vessels", "codes", "jobs"):
            state.setdefault(table, {})
        return change(state)

    def vessel(self, vessel_id: str) -> dict[str, Any] | None:
        return next((v for v in self.enrolled() if v["id"] == vessel_id), None)


def _evidence(state: Mapping[str, Any], vessel_id: str) -> dict[str, Any]:
    sessions = sorted((s for s in state["sessions"].values() if s["vesselId"] == vessel_id), key=lambda s: s["acceptedAt"])
    return {"vesselId": vessel_id, "priorSessions": [
        {"source": s["source"], "acceptedAt": s["acceptedAt"], "contractId": s["contractId"], "tier": s["tier"],
         "attemptId": s["attemptId"]} for s in sessions]}
