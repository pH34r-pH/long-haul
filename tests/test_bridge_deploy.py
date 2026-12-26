from __future__ import annotations

import hashlib
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

from long_haul.bridge.console import DeployJobs, make_console_handler
from long_haul.bridge.deploy import Deployer, bootstrap_script
from long_haul.bridge.flash_sessions import FlashLedger, MemoryStore
from long_haul.bridge.fleet import FleetService
from long_haul.bridge.remotes import RemoteInventory
from long_haul.bridge.ssh_access import (
    Result,
    check_access,
    config_aliases,
    match_alias,
)

WHEEL_BYTES = b"wheel-bytes"
DIGEST = hashlib.sha256(WHEEL_BYTES).hexdigest()


class FakeSsh:
    """Stands in for OpenSSH; records each remote command and what was streamed to it."""

    def __init__(self, *, linger="Linger=yes", system="Linux aarch64", corrupt=False, deny=False, install_ok=True) -> None:
        self.calls: list[tuple[str, bytes | None]] = []
        self.linger, self.system, self.corrupt, self.deny, self.install_ok = linger, system, corrupt, deny, install_ok

    def __call__(self, command, stdin=None, timeout=60.0):
        remote = command[-1]
        self.calls.append((remote, stdin))
        if self.deny:
            return Result(255, b"", "Permission denied (publickey).")
        if remote == "true":
            return Result(0, b"", "")
        if remote.startswith("uname"):
            return Result(0, f"{self.system}\nrunning\n{self.linger}\n".encode(), "")
        if remote.startswith("mkdir"):
            digest = "0" * 64 if self.corrupt else DIGEST
            return Result(0, f"{digest}  path\n".encode(), "")
        if remote.startswith("sh -s"):
            out = b"STEP fetch\nSTEP done\nactive\n" if self.install_ok else b"STEP fetch\n"
            return Result(0 if self.install_ok else 1, out, "" if self.install_ok else "curl failed")
        if "disable --now" in remote:
            return Result(0, b"removed\n", "")
        return Result(1, b"", "unexpected command")


def _deployer(tmp_path, ssh, probe=lambda url: {"vessels": [{"name": "kestrel", "resources": [1, 2]}]}):
    wheel = tmp_path / "long_haul-0.1.0-py3-none-any.whl"
    wheel.write_bytes(WHEEL_BYTES)
    return Deployer(wheel=wheel, owner="owner@example.com", log=tmp_path / "onboarding.jsonl", run=ssh, probe=probe, clock=lambda: 1.0)


def test_a_clean_deploy_verifies_every_step_and_records_it(tmp_path) -> None:
    ssh = FakeSsh()
    steps = _deployer(tmp_path, ssh).deploy("kestrel", "100.64.0.10")
    assert [s.ok for s in steps] == [True] * 5
    install = next(remote for remote, _ in ssh.calls if remote.startswith("sh -s"))
    assert f"{DIGEST[:12]}/long_haul-0.1.0-py3-none-any.whl" in install  # installers read the version and tags from the filename
    sent = next(stdin for remote, stdin in ssh.calls if remote.startswith("sh -s"))
    assert sent == bootstrap_script()
    log = [json.loads(line) for line in (tmp_path / "onboarding.jsonl").read_text().splitlines()]
    assert [e["event"] for e in log] == ["deploy-started", "deploy-finished"] and log[-1]["wheelSha256"] == DIGEST


def test_failures_stop_the_run_and_stay_on_record(tmp_path) -> None:
    denied = _deployer(tmp_path, FakeSsh(deny=True)).deploy("kestrel", "100.1.1.1")
    assert len(denied) == 1 and "without a password prompt" in denied[0].detail
    no_linger = _deployer(tmp_path, FakeSsh(linger="Linger=no")).deploy("kestrel", "100.1.1.1")
    assert no_linger[-1].name == "Inspect the device" and "enable-linger" in no_linger[-1].detail
    not_linux = _deployer(tmp_path, FakeSsh(system="Darwin arm64")).deploy("mac", "100.1.1.1")
    assert not_linux[-1].ok is False and "only Linux" in not_linux[-1].detail
    corrupt = _deployer(tmp_path, FakeSsh(corrupt=True)).deploy("kestrel", "100.1.1.1")
    assert corrupt[-1].name == "Send the release" and not corrupt[-1].ok
    failed_install = FakeSsh(install_ok=False)
    steps = _deployer(tmp_path, failed_install).deploy("kestrel", "100.1.1.1")
    assert steps[-1].name == "Install and start the service" and "curl failed" in steps[-1].detail
    events = [json.loads(line)["event"] for line in (tmp_path / "onboarding.jsonl").read_text().splitlines()]
    assert events.count("deploy-failed") == 5


def test_nothing_is_run_when_names_look_unsafe(tmp_path) -> None:
    ssh = FakeSsh()
    steps = _deployer(tmp_path, ssh).deploy("kestrel; rm -rf /", "100.1.1.1")
    assert steps[0].ok is False and ssh.calls == []
    assert [json.loads(line)["event"] for line in (tmp_path / "onboarding.jsonl").read_text().splitlines()] == ["deploy-refused"]


def test_probe_must_answer_or_the_device_is_not_added(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("long_haul.bridge.deploy.time.sleep", lambda _: None)

    def silent(url):
        raise OSError("connection refused")

    steps = _deployer(tmp_path, FakeSsh(), probe=silent).deploy("kestrel", "100.1.1.1")
    assert steps[-1].name == "Probe it over the tailnet" and not steps[-1].ok


def test_undo_removes_only_what_deploy_made(tmp_path) -> None:
    ssh = FakeSsh()
    assert _deployer(tmp_path, ssh).undo("kestrel")[0].ok
    command = ssh.calls[0][0]
    assert "long-haul-bridge.service" in command and ".local/share/long-haul" in command and "/ " not in command


def test_ssh_access_uses_only_the_owners_own_config(tmp_path) -> None:
    config = tmp_path / "config"
    config.write_text("Host kestrel\n  HostName kestrel\n\nHost *\n  User x\n\nHost box dev-*\n  HostName 100.1.1.1\n# Host hidden\n")
    assert config_aliases(config) == ["kestrel", "box"]
    seen = []

    def fake(command, stdin=None, timeout=1.0):
        seen.append(command)
        host = "100.1.1.1" if command[-1] == "box" else "elsewhere"
        return Result(0, f"hostname {host}\nuser me\n".encode(), "")

    peer = {"name": "something", "dnsName": "something.ts.net", "addresses": ["100.1.1.1"]}
    assert match_alias(peer, ["kestrel", "box"], fake) == "box"
    assert match_alias({"name": "kestrel", "dnsName": "kestrel.ts.net"}, ["kestrel"], fake) == "kestrel"
    assert check_access("x", lambda *_: Result(255, b"", "Host key verification failed."))[0] == "host-key"
    assert check_access("x", lambda *_: Result(255, b"", "ssh: connect to host x port 22: Connection timed out"))[0] == "unreachable"


def test_console_deploy_is_off_by_default_and_needs_the_plan_the_owner_saw(tmp_path, monkeypatch) -> None:
    status = {"Self": {"DNSName": "desk.ts.net.", "Online": True},
              "Peer": {"a": {"DNSName": "box.ts.net.", "HostName": "box", "OS": "linux", "Online": True, "TailscaleIPs": ["100.1.1.1"]}}}
    monkeypatch.setattr("long_haul.bridge.deploy_control.config_aliases", lambda: ["box"])
    monkeypatch.setattr("long_haul.bridge.deploy_control.check_access", lambda alias: ("ok", ""))
    service = FleetService(None, lambda: status, lambda _: None, FlashLedger(MemoryStore()))
    jobs = DeployJobs(_deployer(tmp_path, FakeSsh()))

    def serve(deploys):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(service, lambda: status, 0, None, "tok", deploys))
        server.RequestHandlerClass = make_console_handler(service, lambda: status, server.server_port, None, "tok", deploys)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def call(server, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request(method, path, body=None if body is None else json.dumps(body),
                     headers={"Host": f"127.0.0.1:{server.server_port}", "X-Console-Token": "tok"})
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"{}")

    off, on = serve(None), serve(jobs)
    try:
        status_code, plan = call(on, "GET", "/api/plan?peer=box.ts.net")
        assert status_code == 200 and plan["blockers"] == [] and plan["deployEnabled"] and plan["alias"] == "box"
        assert call(off, "POST", "/api/deploy", {"peer": "box.ts.net", "plan": plan["hash"]})[0] == 403
        assert call(on, "POST", "/api/deploy", {"peer": "box.ts.net", "plan": "stale"})[0] == 409
        code, started = call(on, "POST", "/api/deploy", {"peer": "box.ts.net", "plan": plan["hash"]})
        assert code == 202
        for _ in range(100):
            job = call(on, "GET", f"/api/deploy?id={started['id']}")[1]
            if job["state"] != "running":
                break
            threading.Event().wait(0.05)
        assert job["state"] in {"done", "failed"} and job["steps"][0]["ok"]
        assert call(on, "POST", "/api/deploy", {"peer": "box.ts.net", "kind": "undo"})[0] == 409
        # once this host has deployed it, the same device can be updated in place
        log = tmp_path / "onboarding.jsonl"
        entry = {"event": "deploy-finished", "alias": "box", "address": "100.1.1.1"}
        log.write_text(json.dumps(entry) + chr(10))
        service.remotes = RemoteInventory(log, lambda address: [])
        status["Peer"]["a"]["DNSName"] = "box.ts.net."
        fresh = call(on, "GET", "/api/plan?peer=box.ts.net")[1]
        assert fresh["update"] and fresh["canUndo"] and "Already in the fleet." not in fresh["blockers"]  # it only undoes what it deployed
    finally:
        off.shutdown()
        on.shutdown()


def test_bootstrap_script_is_posix_clean() -> None:
    script = bootstrap_script()
    assert b"\r" not in script and script.startswith(b"#!/bin/sh\n") and not any(line.lstrip().startswith("sudo") for line in script.decode().splitlines())


def test_deployed_devices_join_the_fleet_view_and_leave_on_undo(tmp_path) -> None:
    NL = chr(10)
    from long_haul.bridge.remotes import RemoteInventory, registered_remotes

    log = tmp_path / "onboarding.jsonl"
    log.write_text(NL.join(json.dumps(e) for e in [
        {"event": "deploy-failed", "alias": "ghost", "address": "100.9.9.9"},
        {"event": "deploy-finished", "alias": "kestrel", "address": "100.64.0.10"},
        {"event": "deploy-finished", "alias": "gone", "address": "100.1.2.3"},
        {"event": "undo-finished", "alias": "gone"},
    ]) + NL + "not json" + NL)
    assert registered_remotes(log) == [{"alias": "kestrel", "address": "100.64.0.10"}]
    rows = [{"id": "kestrel", "name": "kestrel", "source": "discovered", "tailscaleName": "kestrel.ts.net", "resources": [], "path": "local"}]
    status = {"Self": {"DNSName": "desk.ts.net.", "Online": True},
              "Peer": {"a": {"DNSName": "kestrel.ts.net.", "Online": True, "Relay": "sea"}}}
    service = FleetService(None, lambda: status, lambda _: None, remotes=RemoteInventory(log, lambda address: rows))
    (vessel,) = service.snapshot()["vessels"]
    assert vessel["source"] == "remote" and vessel["path"] == "relay" and vessel["online"] is True  # reachability is judged from here

    def down(address):
        raise OSError("refused")

    (stub,) = FleetService(None, lambda: status, lambda _: None, remotes=RemoteInventory(log, down)).snapshot()["vessels"]
    assert stub["unreachable"] and stub["online"] is None and stub["name"] == "kestrel"


def test_bootstrap_restarts_the_service_so_updates_take_effect() -> None:
    text = bootstrap_script().decode()
    assert "systemctl --user restart long-haul-bridge.service" in text and "enable --now" not in text
