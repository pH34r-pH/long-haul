from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from long_haul.bridge.flash_sessions import (
    CODE_TTL_S,
    MAX_BAD_REDEEMS,
    FlashLedger,
    MemoryStore,
    PairingError,
    RateLimited,
)
from long_haul.bridge.fleet import FleetService, make_handler
from long_haul.bridge.identity import ALL_ROLES, Role, StaticAuthenticator

STATUS = {"Self": {"DNSName": "desk.ts.net.", "Online": True}, "Peer": {}}
PHONE = {"vessel": {"id": "phone-1234-abcd", "name": "Pixel",
                    "resources": [{"kind": "npu", "model": "Tensor", "memoryMiB": None}]}}


def _server(ledger, roles=ALL_ROLES):
    service = FleetService(None, lambda: STATUS, lambda _: None, ledger)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, StaticAuthenticator("me", roles)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _call(server, path, body=None):
    url = f"http://127.0.0.1:{server.server_port}{path}"
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def _verified_session(ledger):
    return ledger.record_session(contract_id="toy-f0-contract-v1", job_id="j", attempt_id="a1", tier="F0")


def test_pairing_links_a_verified_browser_session_to_an_enrolled_phone() -> None:
    ledger = FlashLedger(MemoryStore(), lambda: 1000.0)
    session, secret = _verified_session(ledger)
    code = ledger.issue_code(session, secret)
    server = _server(ledger)
    try:
        status, evidence = _call(server, "/v1/flash/pair", {"code": code.lower(), **PHONE})
        assert status == 200 and evidence["priorSessions"][0]["contractId"] == "toy-f0-contract-v1"
        assert _call(server, "/v1/flash/pair", {"code": code, **PHONE})[0] == 404  # single use
        phone = next(v for v in _call(server, "/v1/fleet")[1]["vessels"] if v["id"] == "phone-1234-abcd")
        assert phone["source"] == "enrolled" and phone["priorSessions"][0]["tier"] == "F0"
        assert "secretHash" not in json.dumps(phone) and secret not in json.dumps(phone)
    finally:
        server.shutdown()


def test_codes_expire_wrong_secrets_fail_and_guessing_is_rate_limited() -> None:
    now = [0.0]
    ledger = FlashLedger(MemoryStore(), lambda: now[0])
    session, secret = _verified_session(ledger)
    with pytest.raises(PairingError):
        ledger.issue_code(session, "wrong")
    code = ledger.issue_code(session, secret)
    now[0] += CODE_TTL_S + 1
    args = {"vessel_id": "v" * 8, "name": "n", "resources": [], "tailscale_name": None}
    with pytest.raises(PairingError):
        ledger.redeem(code, **args)
    for _ in range(MAX_BAD_REDEEMS - 1):
        with pytest.raises(PairingError):
            ledger.redeem("AAAAAAAA", **args)
    with pytest.raises(RateLimited):
        ledger.redeem("AAAAAAAA", **args)


def test_ledger_survives_a_restart_and_pairing_requires_operator() -> None:
    store = MemoryStore()
    ledger = FlashLedger(store, lambda: 5.0)
    session, secret = _verified_session(ledger)
    code = ledger.issue_code(session, secret)
    ledger.redeem(code, vessel_id="phone-1234-abcd", name="Pixel", resources=[], tailscale_name=None)
    assert FlashLedger(store).enrolled()[0]["priorSessions"][0]["attemptId"] == "a1"
    server = _server(ledger, frozenset({Role.OBSERVER}))
    try:
        assert _call(server, "/v1/flash/pair", {"code": "AAAAAAAA", **PHONE})[0] == 403
    finally:
        server.shutdown()


def test_enrolled_phone_can_contribute_and_only_as_itself() -> None:

    ledger = FlashLedger(MemoryStore(), lambda: 1.0)
    session, secret = _verified_session(ledger)
    ledger.redeem(ledger.issue_code(session, secret), vessel_id="phone-1234-abcd", name="Pixel", resources=[],
                  tailscale_name="localhost")
    server = _server(ledger)
    try:
        status, job = _call(server, "/v1/flash/claim", {})
        assert status == 200 and job["contractId"] == "toy-f0-contract-v1"
        answer = {"count": len(job["input"]), "sum": sum(job["input"])}
        body = {"vesselId": "phone-1234-abcd", "token": job["token"], "result": answer}
        assert _call(server, "/v1/flash/complete", {**body, "result": {"count": 1, "sum": 0}})[0] == 422
        assert _call(server, "/v1/flash/complete", {**body, "vesselId": "someone-else-1"})[0] == 403
        assert _call(server, "/v1/flash/complete", body)[0] == 200
        assert _call(server, "/v1/flash/complete", body)[0] == 409
        phone = next(v for v in _call(server, "/v1/fleet")[1]["vessels"] if v["id"] == "phone-1234-abcd")
        assert [s["source"] for s in phone["priorSessions"]] == ["browser", "app"]
    finally:
        server.shutdown()


def test_a_phone_can_enroll_without_a_code_and_ids_cannot_be_taken_over() -> None:
    ledger = FlashLedger(MemoryStore(), lambda: 1.0)
    server = _server(ledger)
    try:
        status, evidence = _call(server, "/v1/flash/enroll", PHONE)
        assert status == 200 and evidence["priorSessions"] == []
        assert any(v["id"] == "phone-1234-abcd" for v in _call(server, "/v1/fleet")[1]["vessels"])
        assert _call(server, "/v1/flash/enroll", {"vessel": {"id": "x"}})[0] == 400
    finally:
        server.shutdown()
    ledger.enroll(vessel_id="owned-by-a-1234", name="A", resources=[], tailscale_name="node-a")
    with pytest.raises(PairingError):
        ledger.enroll(vessel_id="owned-by-a-1234", name="B", resources=[], tailscale_name="node-b")
    session, secret = _verified_session(ledger)
    with pytest.raises(PairingError):
        ledger.redeem(ledger.issue_code(session, secret), vessel_id="owned-by-a-1234", name="B", resources=[], tailscale_name="node-b")
