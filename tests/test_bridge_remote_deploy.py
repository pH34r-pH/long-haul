"""Deploy asked for over the tailnet: off by default, owner only, never from a browser."""
from __future__ import annotations

import http.client
import json
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

import pytest

from long_haul.bridge.deploy import Deployer
from long_haul.bridge.deploy_control import DeployControl, DeployJobs
from long_haul.bridge.fleet import FleetService, main, make_handler
from long_haul.bridge.identity import ALL_ROLES, Caller, TailnetPeer
from long_haul.bridge.remote_deploy import HEADER, RemoteDeploy
from long_haul.bridge.ssh_access import Result

OWNER = "owner@example.com"
STATUS = {"Self": {"DNSName": "desk.ts.net.", "Online": True},
          "Peer": {"a": {"DNSName": "box.ts.net.", "HostName": "box", "OS": "linux", "Online": True,
                         "TailscaleIPs": ["100.1.1.1"]}}}


class As:
    def __init__(self, login=OWNER, tags=()):
        self.caller = Caller(peer=TailnetPeer(node_id="n", node_name="phone.ts.net", host_name="phone", login=login,
                                              display_name=login, tags=tags), roles=ALL_ROLES, address="100.2.2.2")

    def authenticate(self, *_):
        return self.caller


def _jobs(tmp_path):
    wheel = tmp_path / "long_haul-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    # every ssh call is refused, so a started run ends quickly and touches nothing
    return DeployJobs(Deployer(wheel=wheel, owner=OWNER, log=tmp_path / "onboarding.jsonl",
                               run=lambda *_a, **_k: Result(255, b"", "Permission denied (publickey).")))


@contextmanager
def _bridge(tmp_path, monkeypatch, who=None, enabled=True):
    monkeypatch.setattr("long_haul.bridge.deploy_control.config_aliases", lambda: ["box"])
    monkeypatch.setattr("long_haul.bridge.deploy_control.check_access", lambda alias: ("ok", ""))
    service = FleetService(None, lambda: STATUS, lambda _: None)
    remote = RemoteDeploy(DeployControl(service, lambda: STATUS, _jobs(tmp_path)), [OWNER]) if enabled else None
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, who or As(), None, remote))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request(method, path, body=None if body is None else json.dumps(body),
                     headers={HEADER: "1"} if headers is None else headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"{}")

    try:
        yield call
    finally:
        server.shutdown()


def test_the_bridge_refuses_deploys_unless_the_host_allows_them(tmp_path, monkeypatch) -> None:
    with _bridge(tmp_path, monkeypatch, enabled=False) as call:
        assert call("GET", "/v1/deploy/plan?peer=box.ts.net")[0] == 403
        assert call("POST", "/v1/deploy", {"peer": "box.ts.net", "plan": "x"})[0] == 403
        assert call("GET", "/v1/tailnet")[1]["deploy"] is False
    assert not (tmp_path / "onboarding.jsonl").exists()


@pytest.mark.parametrize("who", [As(login="guest@example.com"), As(login=None), As(tags=("tag:server",))])
def test_only_the_owner_may_deploy_even_with_every_role(tmp_path, monkeypatch, who) -> None:
    with _bridge(tmp_path, monkeypatch, who=who) as call:
        assert call("GET", "/v1/deploy/plan?peer=box.ts.net")[0] == 403
        assert call("POST", "/v1/deploy", {"peer": "box.ts.net", "plan": "x"})[0] == 403


@pytest.mark.parametrize("headers", [{}, {HEADER: "1", "Origin": "https://evil.example"}, {"Content-Type": "text/plain"}])
def test_a_web_page_on_the_owners_device_cannot_deploy(tmp_path, monkeypatch, headers) -> None:
    with _bridge(tmp_path, monkeypatch) as call:
        assert call("GET", "/v1/deploy/plan?peer=box.ts.net", headers=headers)[0] == 403
        assert call("POST", "/v1/deploy", {"peer": "box.ts.net", "plan": "x"}, headers)[0] == 403
    assert not (tmp_path / "onboarding.jsonl").exists()


def test_the_owner_reviews_a_plan_then_runs_it_and_the_phone_is_on_record(tmp_path, monkeypatch) -> None:
    with _bridge(tmp_path, monkeypatch) as call:
        status, plan = call("GET", "/v1/deploy/plan?peer=box.ts.net")
        assert status == 200 and plan["blockers"] == [] and plan["hash"]
        assert call("POST", "/v1/deploy", {"peer": "box.ts.net", "plan": "stale"})[0] == 409
        status, started = call("POST", "/v1/deploy", {"peer": "box.ts.net", "plan": plan["hash"]})
        assert status == 200
        for _ in range(100):
            job = call("GET", f"/v1/deploy/run?id={started['id']}")[1]
            if job["state"] != "running":
                break
            threading.Event().wait(0.05)
        assert job["state"] == "failed" and job["steps"][0]["ok"] is False
    events = [json.loads(line) for line in (tmp_path / "onboarding.jsonl").read_text().splitlines()]
    assert {event["requestedBy"] for event in events} == {"phone.ts.net"}


def test_remote_deploy_cannot_be_switched_on_alone(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["--allow-remote-deploy"])
    assert "needs --allow-deploy" in capsys.readouterr().err
