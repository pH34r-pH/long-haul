"""Localhost console: the app's Fleet screen in a browser on this host, with a contribute switch.

Served on 127.0.0.1 only. Every API call must carry the per-run token embedded in the page,
and the Host header must name the loopback listener, which defeats cross-site requests and
DNS rebinding. Nothing here is reachable from the tailnet.
"""
from __future__ import annotations

import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .host_contributor import HostContributor
from .remotes import registered_remotes
from .ssh_access import check_access, config_aliases, match_alias
from .tailnet import deploy_plan, plan_hash, tailnet_peers

ASSETS = {"/": ("index.html", "text/html; charset=utf-8"), "/console.js": ("console.js", "text/javascript; charset=utf-8")}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def _asset(name: str) -> bytes:
    return resources.files("long_haul.bridge").joinpath("console_assets", name).read_bytes()


class DeployJobs:
    """Runs one deploy at a time in the background and keeps its progress for the page to poll."""

    def __init__(self, deployer: Any) -> None:
        self.deployer = deployer
        self.jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def start(self, alias: str, address: str, kind: str = "deploy") -> str | None:
        with self._lock:
            if any(job["state"] == "running" for job in self.jobs.values()):
                return None
            job_id = secrets.token_hex(6)
            self.jobs[job_id] = {"state": "running", "kind": kind, "steps": []}
            for old in list(self.jobs)[:-10]:
                del self.jobs[old]
        threading.Thread(target=self._run, args=(job_id, alias, address, kind), daemon=True, name="deploy").start()
        return job_id

    def _run(self, job_id: str, alias: str, address: str, kind: str) -> None:
        job = self.jobs[job_id]
        try:
            if kind == "undo":
                steps = self.deployer.undo(alias)
                job["steps"] = [s.view() for s in steps]
            else:
                steps = self.deployer.deploy(alias, address, lambda step: job["steps"].append(step.view()))
            job["state"] = "done" if steps and all(s.ok for s in steps) else "failed"
        except Exception as error:  # noqa: BLE001 - a crashed run must still end as failed
            job["steps"].append({"name": "Run", "ok": False, "detail": f"Stopped unexpectedly ({type(error).__name__})."})
            job["state"] = "failed"


class AliasCache:
    """The owner's SSH alias for a peer, remembered for a minute so polling does not re-run ssh."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[float, str | None]] = {}

    def get(self, peer: Mapping[str, Any]) -> str | None:
        now = time.monotonic()
        hit = self.entries.get(peer["dnsName"])
        if hit and now - hit[0] < 60:
            return hit[1]
        alias = match_alias(peer, config_aliases())
        self.entries[peer["dnsName"]] = (now, alias)
        return alias


def _read_json(handler: BaseHTTPRequestHandler, limit: int) -> object:
    try:
        length = int(handler.headers.get("Content-Length", ""))
        return json.loads(handler.rfile.read(length)) if 0 < length <= limit else None
    except ValueError:
        return None


class ConsoleHandler(BaseHTTPRequestHandler):
    """Loopback console routes; `make_console_handler` binds the service and per-run settings."""

    server_version = "LongHaulConsole"
    service: Any
    status: Callable[[], Mapping[str, Any] | None]
    contributor: HostContributor | None
    token: str
    deploys: DeployJobs | None
    hosts: frozenset[str]
    aliases: AliasCache

    def log_message(self, *_: object) -> None:
        return

    def _send(self, code: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(code)
        for key, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                           ("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"),
                           ("Referrer-Policy", "no-referrer")):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, body: Mapping[str, Any]) -> None:
        self._send(code, json.dumps(body, separators=(",", ":")).encode())

    def _allowed(self, api: bool) -> bool:
        if self.headers.get("Host") not in self.hosts:
            self._json(HTTPStatus.MISDIRECTED_REQUEST, {"error": "open this console at http://127.0.0.1"})
            return False
        if api and not hmac.compare_digest(self.headers.get("X-Console-Token", ""), self.token):
            self._json(HTTPStatus.FORBIDDEN, {"error": "missing console token; reload the page"})
            return False
        return True

    def _state(self) -> dict[str, Any]:
        snapshot = self.service.snapshot()
        names = [v.get("tailscaleName") for v in snapshot["vessels"]]
        peers = tailnet_peers(self.status(), names)
        for peer in peers:  # a name match only: no connection is made until the owner opens a plan
            peer["sshAlias"] = self.aliases.get(peer) if peer["os"] == "linux" else None
        contributor = self.contributor
        return {"fleet": snapshot, "tailnet": peers, "contribute": contributor.state() if contributor else None,
                "deploy": self.deploys is not None}

    def _plan(self, target: str) -> dict[str, Any] | None:
        peer = next((p for p in self._state()["tailnet"] if p["dnsName"] == target), None)
        if peer is None:
            return None
        alias = peer.get("sshAlias")
        access = check_access(alias) if alias and peer["online"] else ("unchecked", "")
        ours = {r["alias"] for r in registered_remotes(getattr(self.service.remotes, "log", None))}
        update = bool(alias in ours)  # a device this host deployed can be redeployed in place
        plan = deploy_plan({**peer, "inFleet": peer["inFleet"] and not update}, {"alias": alias, "status": access[0], "detail": access[1]})
        return {**plan, "hash": plan_hash(plan), "deployEnabled": self.deploys is not None, "canUndo": update, "update": update,
                "address": (peer.get("addresses") or [None])[0]}

    def _asset(self, path: str) -> None:
        if not self._allowed(api=False):
            return
        name, kind = ASSETS[path]
        body = _asset(name)
        self._send(HTTPStatus.OK, body.replace(b"{{CONSOLE_TOKEN}}", self.token.encode()) if name == "index.html" else body, kind)

    def _lookup(self, found: Mapping[str, Any] | None, missing: str) -> None:
        if found:
            self._json(HTTPStatus.OK, found)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": missing})

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/favicon.ico":
            self._send(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
        elif url.path in ASSETS:
            self._asset(url.path)
        elif not self._allowed(api=True):
            return
        elif url.path == "/api/state":
            self._json(HTTPStatus.OK, self._state())
        elif url.path == "/api/plan":
            self._lookup(self._plan(query.get("peer", [""])[0]), "unknown device")
        elif url.path == "/api/deploy":
            self._lookup((self.deploys.jobs if self.deploys else {}).get(query.get("id", [""])[0]), "unknown run")
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    @staticmethod
    def _deploy_refusal(plan: Mapping[str, Any], kind: str, seen: object) -> tuple[HTTPStatus, str] | None:
        """Why this request may not run, or None. Deploy must quote the hash of the plan the owner saw."""
        if kind == "undo" and not plan["canUndo"]:
            return HTTPStatus.CONFLICT, "this host did not deploy that device"
        if kind == "deploy" and (plan["blockers"] or seen != plan["hash"]):
            return HTTPStatus.CONFLICT, "the plan changed or has blockers; review it again"
        if not plan.get("alias") or not plan.get("address"):
            return HTTPStatus.CONFLICT, "no SSH access to that device"
        return None

    def _deploy(self) -> None:
        if self.deploys is None:
            return self._json(HTTPStatus.FORBIDDEN, {"error": "deploy is off; start the bridge with --allow-deploy"})
        body = _read_json(self, 512)
        body = body if isinstance(body, dict) else {}
        peer, kind = body.get("peer"), body.get("kind", "deploy")
        if not isinstance(peer, str) or kind not in {"deploy", "undo"}:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "malformed request"})
        plan = self._plan(peer)
        if plan is None:
            return self._json(HTTPStatus.NOT_FOUND, {"error": "unknown device"})
        refusal = self._deploy_refusal(plan, kind, body.get("plan"))
        if refusal:
            return self._json(refusal[0], {"error": refusal[1]})
        job = self.deploys.start(plan["alias"], plan["address"], kind)
        if job is None:
            return self._json(HTTPStatus.CONFLICT, {"error": "another run is in progress"})
        self._json(HTTPStatus.ACCEPTED, {"id": job})

    def _contribute(self) -> None:
        contributor = self.contributor
        if contributor is None:
            return self._json(HTTPStatus.CONFLICT, {"error": "start the bridge with --ledger-blob or --state to record contributions"})
        body = _read_json(self, 256)
        if not isinstance(body, dict) or not isinstance(body.get("on"), bool):
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "malformed request"})
        contributor.set(body["on"])
        self._json(HTTPStatus.OK, contributor.state())

    def do_POST(self) -> None:
        if not self._allowed(api=True):
            return
        routes = {"/api/deploy": self._deploy, "/api/contribute": self._contribute}
        routes.get(self.path, lambda: self._json(HTTPStatus.NOT_FOUND, {"error": "not found"}))()


def make_console_handler(service: Any, status: Callable[[], Mapping[str, Any] | None], port: int,
                         contributor: HostContributor | None, token: str | None = None,
                         deploys: DeployJobs | None = None) -> type[BaseHTTPRequestHandler]:
    return type("Console", (ConsoleHandler,), {
        "service": service, "status": staticmethod(status), "contributor": contributor,
        "token": token or secrets.token_urlsafe(24), "deploys": deploys,
        "hosts": frozenset({f"127.0.0.1:{port}", f"localhost:{port}"}), "aliases": AliasCache()})
