"""Read-only fleet inventory for the Android client.

Serves ``GET /v1/fleet``: the vessels this host knows about, their typed
resources, and whether each is reachable over the tailnet right now. Identity is
the tailnet's (see ``identity.py``); there are no credentials here. Values that
were not measured are ``null`` rather than guessed.
"""
from __future__ import annotations

import argparse
import json
import platform
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml

from ..models import Resource, Vessel
from ..registry import load_vessel
from . import flash_gateway
from .deploy_control import DeployControl, DeployJobs
from .flash_sessions import FlashLedger, JsonFileStore, PairingError, RateLimited
from .hardware import details
from .identity import (
    Role,
    RolePolicy,
    StaticAuthenticator,
    TailnetAuthenticator,
    TailscaleCli,
    self_login,
)
from .ratings import annotate
from .releases import ReleaseStore
from .remote_deploy import RemoteDeploy
from .remotes import RemoteInventory
from .tailnet import deploy_plan, tailnet_peers

SCHEMA_VERSION = 1
MAX_MANIFESTS = 200
DEV_LOGIN = "dev@loopback"
HOST_TTL_S = 60.0


def _dns(name: object) -> str | None:
    return name.rstrip(".").casefold() if isinstance(name, str) and name.strip() else None


def tailnet_paths(status: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Map MagicDNS name to ``{online, path}``; ``path`` is direct, relay, or None."""
    if not status:
        return {}
    paths: dict[str, dict[str, Any]] = {}
    me = status.get("Self")
    if isinstance(me, Mapping) and (own := _dns(me.get("DNSName"))):
        paths[own] = {"online": True, "path": "local"}
    for node in (status.get("Peer") or {}).values():
        if not isinstance(node, Mapping) or (name := _dns(node.get("DNSName"))) is None:
            continue
        online = node.get("Online") if isinstance(node.get("Online"), bool) else None
        path = "direct" if node.get("CurAddr") else ("relay" if node.get("Relay") else None)
        paths[name] = {"online": online, "path": path if online else None}
    return paths


def resource_view(resource: Resource) -> dict[str, Any]:
    compute = next((c.amount for c in resource.capacities if c.kind == "compute"), None)
    return {
        "id": resource.id, "kind": resource.kind.value, "model": resource.model, "architecture": resource.architecture,
        "memoryMiB": resource.capacity_mib("memory"), "storageMiB": resource.capacity_mib("storage"),
        "computeTops": compute, "details": details(resource),
    }


def npu_probe(vessel: Vessel) -> str | None:
    """"found", "none" or "failed" from the host's own look for an NPU; None when nobody looked."""
    return next((r.metadata["npu_probe"] for r in vessel.resources if r.metadata.get("npu_probe")), None)


def vessel_view(vessel: Vessel, source: str, paths: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    reach = paths.get(_dns(vessel.tailscale_name) or "", {})
    return {
        "id": vessel.id, "name": vessel.name, "class": vessel.class_name, "lifecycle": vessel.lifecycle.value,
        "source": source, "tailscaleName": vessel.tailscale_name,
        "online": reach.get("online"), "path": reach.get("path"), "npuProbe": npu_probe(vessel),
        "resources": [resource_view(r) for r in vessel.resources],
    }


def enrolled_view(vessel: Mapping[str, Any], paths: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    reach = paths.get(_dns(vessel.get("tailscaleName")) or "", {})
    return {
        "id": vessel["id"], "name": vessel["name"], "class": "light_craft", "lifecycle": "persistent", "source": "enrolled",
        "tailscaleName": vessel.get("tailscaleName"), "online": reach.get("online"), "path": reach.get("path"),
        "resources": vessel["resources"], "priorSessions": vessel["priorSessions"],
    }


def _mib(value: object) -> float | None:
    valid = isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < 1e9
    return float(value) if valid else None


def _reported(item: Mapping[str, Any], index: int) -> dict[str, Any]:
    model, lines = item.get("model"), item.get("details")
    return {
        "id": f"r{index}", "kind": item["kind"], "architecture": None, "computeTops": None,
        "model": model[:80] if isinstance(model, str) else None,
        "memoryMiB": _mib(item.get("memoryMiB")), "storageMiB": _mib(item.get("storageMiB")),
        "details": [line[:80] for line in lines[:6] if isinstance(line, str)] if isinstance(lines, list) else [],
        # "specification" marks a part inferred from the chip's published design rather than probed.
        "basis": "specification" if item.get("basis") == "specification" else None,
    }


def clean_resources(raw: object) -> list[dict[str, Any]] | None:
    """Accept only the few typed fields a phone may report about itself."""
    if not isinstance(raw, list) or len(raw) > 16:
        return None
    kinds = {"cpu", "gpu", "npu", "memory", "storage", "other"}
    if not all(isinstance(item, Mapping) and item.get("kind") in kinds for item in raw):
        return None
    return [_reported(item, index) for index, item in enumerate(raw)]


def parse_pairing(body: object) -> tuple[str, str, str, list[dict[str, Any]]] | None:
    if not isinstance(body, Mapping) or not isinstance(body.get("vessel"), Mapping):
        return None
    vessel = body["vessel"]
    code, vid, name = body.get("code"), vessel.get("id"), vessel.get("name")
    resources = clean_resources(vessel.get("resources"))
    ok = (isinstance(code, str) and isinstance(vid, str) and isinstance(name, str) and resources is not None
          and 8 <= len(vid) <= 64 and vid.isascii() and vid.replace("-", "").isalnum() and name.strip())
    return (code, vid, name.strip(), resources) if ok else None  # type: ignore[return-value]


def load_manifests(directory: Path | None) -> list[Vessel]:
    if directory is None or not directory.is_dir():
        return []
    vessels = []
    for path in sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")])[:MAX_MANIFESTS]:
        try:
            vessels.append(load_vessel(path))
        except (OSError, ValueError, yaml.YAMLError):
            continue  # one malformed manifest must not hide the rest of the fleet
    return vessels


def discover_host(status: Mapping[str, Any] | None) -> Vessel | None:
    me = (status or {}).get("Self") or {}
    host = str(me.get("HostName") or platform.node() or "host")
    ident = "".join(c if c.isalnum() else "-" for c in host.lower()).strip("-") or "host"
    if sys.platform == "win32":
        from ..discovery.windows import GenericWindowsDiscovery as Discovery
    else:
        from ..discovery.linux import GenericLinuxDiscovery as Discovery
    try:
        vessel = Discovery(ident, host).discover()
    except (OSError, ValueError):
        return None
    return vessel.model_copy(update={"tailscale_name": (me.get("DNSName") or "").rstrip(".") or None})


@dataclass
class FleetService:
    manifests: Path | None
    status: Callable[[], Mapping[str, Any] | None]
    discover: Callable[[Mapping[str, Any] | None], Vessel | None] = discover_host
    ledger: FlashLedger | None = None
    claim_key: bytes = b""
    remotes: Any = None
    _host: tuple[float, Vessel | None] | None = None
    _probing: threading.Lock = field(default_factory=threading.Lock)

    def _read_host(self, status: Mapping[str, Any] | None) -> None:
        self._host = (time.monotonic(), self.discover(status))

    def _refresh_host(self, status: Mapping[str, Any] | None) -> None:
        try:
            self._read_host(status)
        finally:
            self._probing.release()

    def host(self, status: Mapping[str, Any] | None) -> Vessel | None:
        """Hardware changes rarely and probing takes seconds: only the first caller waits for it. Later
        callers get the last reading at once, and one older than a minute is replaced in the background."""
        if self._host is None:
            self._read_host(status)
        elif time.monotonic() - self._host[0] >= HOST_TTL_S and self._probing.acquire(blocking=False):
            threading.Thread(target=self._refresh_host, args=(status,), name="host-probe", daemon=True).start()
        return self._host[1]

    def __post_init__(self) -> None:
        self.claim_key = self.claim_key or secrets.token_bytes(32)

    def snapshot(self) -> dict[str, Any]:
        status = self.status()
        paths = tailnet_paths(status)
        rows = [vessel_view(v, "manifest", paths) for v in load_manifests(self.manifests)]
        host = self.host(status)
        if host is not None and all(row["id"] != host.id for row in rows):
            rows.insert(0, vessel_view(host, "discovered", paths))
        for remote in self.remotes.vessels() if self.remotes else []:
            reach = paths.get(_dns(remote.get("tailscaleName")) or "", {})
            rows.append({**remote, "online": reach.get("online", remote.get("online")), "path": reach.get("path")})
        known = {row["id"]: row for row in rows}
        for vessel in self.ledger.enrolled() if self.ledger else []:
            if vessel["id"] in known:  # e.g. this host, discovered live and also contributing
                known[vessel["id"]]["priorSessions"] = vessel["priorSessions"]
            else:
                rows.append(enrolled_view(vessel, paths))
        return {"schemaVersion": SCHEMA_VERSION, "generatedAt": datetime.now(UTC).isoformat(), "vessels": annotate(rows)}


def _json_headers(handler: BaseHTTPRequestHandler, status: HTTPStatus, content_type: str, length: int) -> None:
    handler.send_response(status)
    for key, value in (("Content-Type", content_type), ("Content-Length", str(length)), ("Cache-Control", "no-store")):
        handler.send_header(key, value)
    handler.end_headers()


class BridgeHandler(BaseHTTPRequestHandler):
    """Routes for the tailnet-facing bridge; `make_handler` binds the service, authenticator and releases."""

    server_version = "LongHaulBridge"
    service: FleetService
    authenticator: Any
    releases: ReleaseStore | None = None
    remote_deploy: RemoteDeploy | None = None

    def log_message(self, *_: object) -> None:
        return

    def _send(self, status: HTTPStatus, body: Mapping[str, Any]) -> None:
        data = json.dumps(body, separators=(",", ":")).encode()
        _json_headers(self, status, "application/json", len(data))
        self.wfile.write(data)

    def _body(self) -> object:
        try:
            length = int(self.headers.get("Content-Length", ""))
            return json.loads(self.rfile.read(length)) if 0 < length <= 4096 else None
        except ValueError:
            return None

    def _reply(self, status: int, body: Mapping[str, Any]) -> None:
        self._send(HTTPStatus(status), body)

    def _caller(self, role: Role, label: str) -> Any:
        caller = self.authenticator.authenticate(self.client_address[0], self.headers.get("X-Forwarded-For"))
        if caller is None:
            self._send(HTTPStatus.UNAUTHORIZED, {"error": "not a tailnet caller"})
        elif not caller.has(role):
            self._send(HTTPStatus.FORBIDDEN, {"error": f"{label} role required"})
            return None
        return caller

    def _pair(self, caller: Any, body: object) -> None:
        request = parse_pairing(body)
        if request is None:
            return self._send(HTTPStatus.BAD_REQUEST, {"error": "malformed request"})
        code, vid, name, resources = request
        try:
            evidence = self.service.ledger.redeem(code, vessel_id=vid, name=name, resources=resources,
                                                  tailscale_name=caller.peer.node_name)
        except RateLimited:
            return self._send(HTTPStatus.TOO_MANY_REQUESTS, {"error": "too many attempts; wait a few minutes"})
        except PairingError:
            return self._send(HTTPStatus.NOT_FOUND, {"error": "that code is not valid or has expired"})
        self._send(HTTPStatus.OK, evidence)

    def _enroll(self, caller: Any, body: object) -> None:
        request = parse_pairing({**body, "code": "-"}) if isinstance(body, Mapping) else None
        if request is None:
            return self._send(HTTPStatus.BAD_REQUEST, {"error": "malformed request"})
        _, vid, name, resources = request
        try:
            evidence = self.service.ledger.enroll(vessel_id=vid, name=name, resources=resources, tailscale_name=caller.peer.node_name)
        except PairingError:
            return self._send(HTTPStatus.CONFLICT, {"error": "that phone id belongs to another device"})
        self._send(HTTPStatus.OK, evidence)

    def _complete(self, caller: Any, body: object) -> None:
        service = self.service
        vessel = service.ledger.vessel(str(body.get("vesselId"))) if isinstance(body, Mapping) else None
        if vessel is None or vessel.get("tailscaleName") != caller.peer.node_name:
            return self._send(HTTPStatus.FORBIDDEN, {"error": "this phone is not enrolled from this device"})
        self._reply(*flash_gateway.complete(service.ledger, service.claim_key, body, source="app", vessel_id=vessel["id"]))

    def _claim(self, caller: Any, body: object) -> None:
        self._reply(*flash_gateway.claim(self.service.claim_key))

    def do_POST(self) -> None:
        caller = self._caller(Role.OPERATOR, "operator")
        if caller is None:
            return
        route = self.path.split("?")[0]
        if route == "/v1/deploy":
            return self._deploy(caller)
        handler = {"/v1/flash/pair": self._pair, "/v1/flash/enroll": self._enroll,
                   "/v1/flash/complete": self._complete, "/v1/flash/claim": self._claim}.get(route)
        if self.service.ledger is None or handler is None:
            return self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
        handler(caller, None if route.endswith("/claim") else self._body())

    def _deploy(self, caller: Any, query: Mapping[str, list[str]] | None = None) -> None:
        """A POST when ``query`` is None, otherwise a plan or run lookup."""
        remote = self.remote_deploy
        if remote is None:
            return self._send(HTTPStatus.FORBIDDEN, {"error": "deploy from other devices is off on this Fleet host"})
        reason = remote.refusal(caller, self.headers)
        if reason:
            return self._send(HTTPStatus.FORBIDDEN, {"error": reason})
        if query is None:
            return self._send(*remote.post(caller, self._body()))
        self._send(*remote.get(self.path.split("?")[0], query))

    def _tailnet(self) -> None:
        service = self.service
        names = [v.get("tailscaleName") for v in service.snapshot()["vessels"]]
        peers = tailnet_peers(service.status(), names)
        self._send(HTTPStatus.OK, {"peers": [{**peer, "plan": deploy_plan(peer)} for peer in peers],
                                   "deploy": self.remote_deploy is not None})

    def do_GET(self) -> None:
        caller = self._caller(Role.OBSERVER, "observer")
        if caller is None:
            return
        url = urlsplit(self.path)
        route = url.path
        if route.startswith("/v1/deploy/"):
            self._deploy(caller, parse_qs(url.query))
        elif route == "/v1/fleet":
            self._send(HTTPStatus.OK, self.service.snapshot())
        elif route == "/v1/tailnet":
            self._tailnet()
        elif self.releases is not None and route.startswith("/v1/releases/android/"):
            self._release(self.releases, route.removeprefix("/v1/releases/android/"))
        else:
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _release(self, releases: ReleaseStore, name: str) -> None:
        if name == "current":
            receipt = releases.current()
            if receipt is None:
                return self._send(HTTPStatus.NOT_FOUND, {"error": "no release published"})
            return self._send(HTTPStatus.OK, receipt)
        path = releases.apk_path(name.removeprefix("apk/")) if name.startswith("apk/") else None
        if path is None:
            return self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
        with path.open("rb") as handle:
            _json_headers(self, HTTPStatus.OK, "application/vnd.android.package-archive", path.stat().st_size)
            while block := handle.read(1 << 20):
                self.wfile.write(block)


def make_handler(service: FleetService, authenticator: Any, releases: ReleaseStore | None = None,
                 remote_deploy: RemoteDeploy | None = None) -> type[BaseHTTPRequestHandler]:
    return type("Handler", (BridgeHandler,), {"service": service, "authenticator": authenticator, "releases": releases,
                                              "remote_deploy": remote_deploy})


def open_ledger(args: argparse.Namespace) -> FlashLedger | None:
    if args.ledger_blob:
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import ContainerClient

        from .flash_azure import BlobStore

        return FlashLedger(BlobStore(ContainerClient.from_container_url(args.ledger_blob, credential=DefaultAzureCredential())))
    return FlashLedger(JsonFileStore(args.state)) if args.state else None


def onboarding_log(state: Path | None) -> Path:
    return (state.parent if state else Path.home() / ".long-haul") / "onboarding.jsonl"


def host_vessel(status: Mapping[str, Any] | None) -> dict[str, Any] | None:
    vessel = discover_host(status)
    if vessel is None:
        return None
    return {"id": vessel.id, "name": vessel.name, "tailscaleName": vessel.tailscale_name,
            "resources": [resource_view(r) for r in vessel.resources]}


def deploy_jobs(owners: list[str], state: Path | None) -> DeployJobs:
    from .deploy import Deployer, build_wheel

    return DeployJobs(Deployer(wheel=build_wheel(), owner=owners[0], log=onboarding_log(state)))


def start_console(service: FleetService, status: Callable[[], Mapping[str, Any] | None], port: int,
                  deploys: DeployJobs | None = None) -> None:
    """Serve the localhost console on a daemon thread; loopback only."""
    import threading

    from .console import make_console_handler
    from .host_contributor import HostContributor

    vessel = host_vessel(status()) if service.ledger else None
    contributor = HostContributor(service.ledger, vessel, service.claim_key) if service.ledger and vessel else None
    console = ThreadingHTTPServer(("127.0.0.1", port), make_console_handler(service, status, port, contributor, None, deploys))
    threading.Thread(target=console.serve_forever, name="console", daemon=True).start()
    print(f"local console on http://127.0.0.1:{port}/", flush=True)


def owners_of(args: argparse.Namespace, cli: TailscaleCli) -> list[str]:
    return args.owner or [login for login in [self_login(cli.status())] if login]


def choose_authenticator(args: argparse.Namespace, cli: TailscaleCli, parser: argparse.ArgumentParser) -> tuple[Any, str]:
    """Who may call, and the address to bind: loopback for tests, otherwise this node's tailnet address."""
    if args.dev_loopback:
        return StaticAuthenticator(DEV_LOGIN), args.host or "127.0.0.1"
    owners = owners_of(args, cli)
    if not owners:
        parser.error("no owner login: pass --owner or sign in to Tailscale")
    host = args.host or next(iter((cli.status() or {}).get("TailscaleIPs") or []), None) or parser.error("no tailnet address")
    return TailnetAuthenticator(cli, RolePolicy(frozenset(owners))), host


def deploy_setup(args: argparse.Namespace, cli: TailscaleCli,
                 service: FleetService) -> tuple[DeployJobs | None, RemoteDeploy | None]:
    """One job queue shared by the console and, when allowed, the app."""
    owners = owners_of(args, cli)
    if not (args.allow_deploy and owners):
        return None, None
    jobs = deploy_jobs(owners, args.state)
    if not args.allow_remote_deploy:
        return jobs, None
    callers = [DEV_LOGIN] if args.dev_loopback else owners
    return jobs, RemoteDeploy(DeployControl(service, cli.status, jobs), callers)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Serve the Long Haul fleet inventory over the tailnet.")
    parser.add_argument("--host", help="tailnet address to bind (default: this node's first tailnet IP)")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--vessels", type=Path, help="directory of Vessel YAML manifests")
    parser.add_argument("--releases", type=Path, help="directory holding android/current.json and its APK")
    parser.add_argument("--ledger-blob", help="shared Flash ledger container URL (https://<acct>.blob.core.windows.net/flash-state); uses az login or a managed identity")
    parser.add_argument("--allow-deploy", action="store_true", help="let the localhost console install the bridge on other devices over your SSH access")
    parser.add_argument("--allow-remote-deploy", action="store_true", help="also let the owner start deploys from the app over the tailnet (needs --allow-deploy)")
    parser.add_argument("--console-port", type=int, default=8788, help="localhost console port (0 turns it off)")
    parser.add_argument("--state", type=Path, help="JSON file holding enrolled vessels and flash-session evidence")
    parser.add_argument("--owner", action="append", default=[], help="tailnet login allowed to observe (default: this node's owner)")
    parser.add_argument("--dev-loopback", action="store_true", help="accept loopback callers (emulator/testing only)")
    args = parser.parse_args(argv)
    if args.allow_remote_deploy and not args.allow_deploy:
        parser.error("--allow-remote-deploy needs --allow-deploy")
    cli = TailscaleCli()
    authenticator, host = choose_authenticator(args, cli, parser)
    ledger = open_ledger(args)
    service = FleetService(args.vessels, cli.status, ledger=ledger, remotes=RemoteInventory(onboarding_log(args.state)))
    jobs, remote = deploy_setup(args, cli, service)
    releases = ReleaseStore(args.releases) if args.releases else None
    server = ThreadingHTTPServer((host, args.port), make_handler(service, authenticator, releases, remote))
    print(f"fleet inventory on http://{host}:{args.port}/v1/fleet", flush=True)
    if args.console_port:
        start_console(service, cli.status, args.console_port, jobs)
    server.serve_forever()


if __name__ == "__main__":
    main()
