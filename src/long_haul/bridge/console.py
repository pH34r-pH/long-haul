"""Localhost console: the app's Fleet screen in a browser on this host, with a contribute switch.

Served on 127.0.0.1 only. Every API call must carry the per-run token embedded in the page,
and the Host header must name the loopback listener, which defeats cross-site requests and
DNS rebinding. Nothing here is reachable from the tailnet.
"""
from __future__ import annotations

import hmac
import json
import secrets
from collections.abc import Callable, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .deploy_control import DeployControl, DeployJobs
from .host_contributor import HostContributor

ASSETS = {"/": ("index.html", "text/html; charset=utf-8"), "/console.js": ("console.js", "text/javascript; charset=utf-8")}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def _asset(name: str) -> bytes:
    return resources.files("long_haul.bridge").joinpath("console_assets", name).read_bytes()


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
    contributor: HostContributor | None
    token: str
    control: DeployControl
    hosts: frozenset[str]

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
        contributor = self.contributor
        return {"fleet": snapshot, "tailnet": self.control.peers(snapshot["vessels"]),
                "contribute": contributor.state() if contributor else None, "deploy": self.control.jobs is not None}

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
            self._lookup(self.control.plan(query.get("peer", [""])[0]), "unknown device")
        elif url.path == "/api/deploy":
            self._lookup(self.control.job(query.get("id", [""])[0]), "unknown run")
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _deploy(self) -> None:
        self._json(*self.control.run(_read_json(self, 512) if self.control.jobs else None))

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
        "service": service, "contributor": contributor, "token": token or secrets.token_urlsafe(24),
        "control": DeployControl(service, status, deploys), "hosts": frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})})
