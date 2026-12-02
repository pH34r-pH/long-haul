"""What the localhost console and the phone share when they ask this host to deploy.

The host holds the SSH access; callers only name a tailnet device and quote the hash of the plan
they saw. One run at a time, whoever asked.
"""
from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from typing import Any

from .remotes import registered_remotes
from .ssh_access import check_access, config_aliases, match_alias
from .tailnet import deploy_plan, plan_hash, tailnet_peers


class DeployJobs:
    """Runs one deploy at a time in the background and keeps its progress for callers to poll."""

    def __init__(self, deployer: Any) -> None:
        self.deployer = deployer
        self.jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def start(self, alias: str, address: str, kind: str = "deploy", by: str | None = None) -> str | None:
        with self._lock:
            if any(job["state"] == "running" for job in self.jobs.values()):
                return None
            job_id = secrets.token_hex(6)
            self.jobs[job_id] = {"state": "running", "kind": kind, "steps": []}
            for old in list(self.jobs)[:-10]:
                del self.jobs[old]
        threading.Thread(target=self._run, args=(job_id, alias, address, kind, by), daemon=True, name="deploy").start()
        return job_id

    def _run(self, job_id: str, alias: str, address: str, kind: str, by: str | None) -> None:
        job = self.jobs[job_id]
        try:
            if kind == "undo":
                steps = self.deployer.undo(alias, requested_by=by)
                job["steps"] = [s.view() for s in steps]
            else:
                steps = self.deployer.deploy(alias, address, lambda step: job["steps"].append(step.view()), requested_by=by)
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


def _refusal(plan: Mapping[str, Any], kind: str, seen: object) -> str | None:
    """Why this run may not start, or None. A deploy must quote the hash of the plan the caller saw."""
    if kind == "undo" and not plan["canUndo"]:
        return "this host did not deploy that device"
    if kind == "deploy" and (plan["blockers"] or seen != plan["hash"]):
        return "the plan changed or has blockers; review it again"
    if not plan.get("alias") or not plan.get("address"):
        return "no SSH access to that device"
    return None


class DeployControl:
    """Plans and starts deploys for the devices on this host's tailnet; ``jobs`` is None when deploy is off."""

    def __init__(self, service: Any, status: Callable[[], Mapping[str, Any] | None], jobs: DeployJobs | None) -> None:
        self.service, self.status, self.jobs = service, status, jobs
        self.aliases = AliasCache()

    def peers(self, vessels: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Tailnet devices with the owner's SSH alias: a name match only, no connection is made."""
        peers = tailnet_peers(self.status(), [v.get("tailscaleName") for v in vessels])
        for peer in peers:
            peer["sshAlias"] = self.aliases.get(peer) if peer["os"] == "linux" else None
        return peers

    def plan(self, target: str) -> dict[str, Any] | None:
        peer = next((p for p in self.peers(self.service.snapshot()["vessels"]) if p["dnsName"] == target), None)
        if peer is None:
            return None
        alias = peer.get("sshAlias")
        access = check_access(alias) if alias and peer["online"] else ("unchecked", "")
        ours = {r["alias"] for r in registered_remotes(getattr(self.service.remotes, "log", None))}
        update = bool(alias in ours)  # a device this host deployed can be redeployed in place
        plan = deploy_plan({**peer, "inFleet": peer["inFleet"] and not update},
                           {"alias": alias, "status": access[0], "detail": access[1]})
        return {**plan, "hash": plan_hash(plan), "deployEnabled": self.jobs is not None, "canUndo": update,
                "update": update, "address": (peer.get("addresses") or [None])[0]}

    def run(self, body: object, by: str | None = None) -> tuple[HTTPStatus, dict[str, Any]]:
        """Start the run ``body`` asks for: ``{"peer", "plan", "kind"}``."""
        if self.jobs is None:
            return HTTPStatus.FORBIDDEN, {"error": "deploy is off; start the bridge with --allow-deploy"}
        body = body if isinstance(body, dict) else {}
        peer, kind = body.get("peer"), body.get("kind", "deploy")
        if not isinstance(peer, str) or kind not in {"deploy", "undo"}:
            return HTTPStatus.BAD_REQUEST, {"error": "malformed request"}
        plan = self.plan(peer)
        if plan is None:
            return HTTPStatus.NOT_FOUND, {"error": "unknown device"}
        reason = _refusal(plan, kind, body.get("plan"))
        if reason:
            return HTTPStatus.CONFLICT, {"error": reason}
        job = self.jobs.start(plan["alias"], plan["address"], kind, by)
        if job is None:
            return HTTPStatus.CONFLICT, {"error": "another run is in progress"}
        return HTTPStatus.ACCEPTED, {"id": job}

    def job(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.jobs.get(job_id) if self.jobs else None
