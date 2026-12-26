from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from long_haul.bridge import flash_jobs as jobs
from long_haul.bridge.console import make_console_handler
from long_haul.bridge.flash_sessions import FlashLedger, MemoryStore
from long_haul.bridge.fleet import FleetService
from long_haul.bridge.host_contributor import HostContributor, run_worker
from long_haul.bridge.tailnet import deploy_plan, plan_hash, tailnet_peers

STATUS = {
    "Self": {"DNSName": "desk.ts.net.", "Online": True},
    "Peer": {
        "a": {"DNSName": "kestrel.ts.net.", "HostName": "kestrel", "OS": "linux", "Online": True, "Relay": "sea"},
        "b": {"DNSName": "pixel.ts.net.", "HostName": "Pixel", "OS": "android", "Online": True, "CurAddr": "1.2.3.4:1"},
        "c": {"DNSName": "box.ts.net.", "HostName": "box", "OS": "linux", "Online": True, "TailscaleIPs": ["100.1.1.1"],
              "Tags": ["tag:long-haul-runner"]},
    },
}
HOST = {"id": "desk", "name": "Desk", "tailscaleName": "desk.ts.net", "resources": []}
TOKEN = "t" * 32


def _solve(numbers):
    return {"count": len(numbers), "sum": sum(numbers)}


def test_peers_are_listed_with_fleet_membership_and_addresses() -> None:
    peers = {p["name"]: p for p in tailnet_peers(STATUS, ["pixel.ts.net"])}
    assert peers["Pixel"]["inFleet"] and not peers["kestrel"]["inFleet"]
    assert peers["box"]["addresses"] == ["100.1.1.1"] and peers["kestrel"]["addresses"] == []
    assert peers["kestrel"]["path"] == "relay" and peers["box"]["tags"] == ["tag:long-haul-runner"]


def test_plan_names_blockers_and_routes_phones_to_the_app() -> None:
    peers = {p["name"]: p for p in tailnet_peers(STATUS, [])}
    assert any("No SSH access yet" in b for b in deploy_plan(peers["kestrel"], {"alias": None, "status": "none"})["blockers"])
    denied = deploy_plan(peers["box"], {"alias": "box", "status": "denied", "detail": "The host refused your key."})
    assert denied["blockers"] == ["The host refused your key."]
    ready = deploy_plan(peers["box"], {"alias": "box", "status": "ok"})
    assert ready["blockers"] == [] and ready["method"] == "ssh" and "ssh box" in ready["steps"][0]
    assert plan_hash(ready) == plan_hash(dict(ready)) and plan_hash(ready) != plan_hash(denied)
    assert deploy_plan(peers["Pixel"])["method"] == "app"
    assert deploy_plan({**peers["box"], "online": False}, {"alias": "box", "status": "ok"})["blockers"] == ["The device is offline."]
    assert deploy_plan({**peers["box"], "os": "windows"})["method"] == "local"


def test_host_contributes_through_a_separate_worker_and_is_verified() -> None:
    ledger = FlashLedger(MemoryStore())
    contributor = HostContributor(ledger, HOST, b"k" * 32)
    ledger.enroll(vessel_id="desk", name="Desk", resources=[], tailscale_name="desk.ts.net")
    contributor.run_once()  # real child process
    sessions = ledger.vessel("desk")["priorSessions"]
    assert [s["source"] for s in sessions] == ["host"] and contributor.accepted == 1
    liar = HostContributor(ledger, HOST, b"k" * 32, worker=lambda numbers: {"count": len(numbers), "sum": 0})
    with pytest.raises(jobs.ResultRejected):
        liar.run_once()
    assert liar.accepted == 0
    assert run_worker([1, 2, 3]) == {"count": 3, "sum": 6}


@pytest.fixture
def console():
    ledger = FlashLedger(MemoryStore())
    service = FleetService(None, lambda: STATUS, lambda _: None, ledger)
    contributor = HostContributor(ledger, HOST, b"k" * 32, worker=_solve)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(service, lambda: STATUS, 0, contributor, TOKEN))
    port = server.server_port
    server.RequestHandlerClass = make_console_handler(service, lambda: STATUS, port, contributor, TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield port, contributor
    contributor.set(False)
    server.shutdown()


def _call(port, method, path, *, host=None, token=TOKEN, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token:
        headers["X-Console-Token"] = token
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
    response = conn.getresponse()
    return response.status, response.read(), dict(response.getheaders())


def test_page_embeds_the_token_and_sends_a_strict_csp(console) -> None:
    port, _ = console
    status, body, headers = _call(port, "GET", "/", token=None)
    assert status == 200 and TOKEN.encode() in body and b"{{CONSOLE_TOKEN}}" not in body
    assert "default-src 'none'" in headers["Content-Security-Policy"] and "frame-ancestors 'none'" in headers["Content-Security-Policy"]


def test_api_needs_token_and_loopback_host(console) -> None:
    port, _ = console
    assert _call(port, "GET", "/api/state", token=None)[0] == 403
    assert _call(port, "GET", "/api/state", token="wrong")[0] == 403
    assert _call(port, "GET", "/api/state", host="evil.example:80")[0] == 421  # DNS rebinding
    assert _call(port, "GET", "/", host="evil.example", token=None)[0] == 421
    status, body, _ = _call(port, "GET", "/api/state")
    state = json.loads(body)
    assert status == 200 and {p["name"] for p in state["tailnet"]} == {"kestrel", "Pixel", "box"}


def test_switch_starts_and_stops_host_contribution(console) -> None:
    port, contributor = console
    assert _call(port, "POST", "/api/contribute", body={"on": "yes"})[0] == 400
    assert _call(port, "POST", "/api/contribute", body={"on": True}, token=None)[0] == 403
    status, body, _ = _call(port, "POST", "/api/contribute", body={"on": True})
    assert status == 200 and json.loads(body)["on"] is True
    for _ in range(50):
        if contributor.accepted:
            break
        threading.Event().wait(0.05)
    assert contributor.accepted >= 1
    assert json.loads(_call(port, "POST", "/api/contribute", body={"on": False})[1])["on"] is False


def test_plan_endpoint(console) -> None:
    port, _ = console
    status, body, _ = _call(port, "GET", "/api/plan?peer=box.ts.net")
    assert status == 200 and json.loads(body)["method"] == "ssh"
    assert _call(port, "GET", "/api/plan?peer=nope")[0] == 404


def test_a_discovered_host_shows_its_own_contributions() -> None:
    from long_haul.models import Vessel

    ledger = FlashLedger(MemoryStore())
    host = Vessel(id="desk", name="Desk", class_name="station", tailscale_name="desk.ts.net")
    HostContributor(ledger, HOST, b"k" * 32, worker=_solve).set(True)
    service = FleetService(None, lambda: STATUS, lambda _: host, ledger)
    for _ in range(50):
        rows = service.snapshot()["vessels"]
        if rows[0].get("priorSessions"):
            break
        threading.Event().wait(0.05)
    assert len(rows) == 1 and rows[0]["source"] == "discovered" and rows[0]["priorSessions"][0]["source"] == "host"


def test_bridge_tailnet_endpoint_embeds_each_plan() -> None:
    import urllib.request

    from long_haul.bridge.fleet import make_handler
    from long_haul.bridge.identity import ALL_ROLES, StaticAuthenticator

    service = FleetService(None, lambda: STATUS, lambda _: None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, StaticAuthenticator("me", ALL_ROLES)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/v1/tailnet", timeout=5) as response:
            peers = {p["name"]: p for p in json.load(response)["peers"]}
        assert peers["Pixel"]["plan"]["method"] == "app" and peers["box"]["plan"]["method"] == "ssh"
    finally:
        server.shutdown()
