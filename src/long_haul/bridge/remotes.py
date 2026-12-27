"""Devices this host deployed the bridge to, and their inventory.

The onboarding log is the only registry: a device is a remote vessel after a finished deploy and stops
being one after a finished undo. The log is append-only, so the latest event per device decides.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PORT = 8787
TTL_S = 8.0
ADDRESS = re.compile(r"[0-9a-fA-F:.]{3,45}")


def registered_remotes(log: Path | None) -> list[dict[str, str]]:
    """``[{alias, address}]`` for every device whose most recent finished event was a deploy."""
    state: dict[str, dict[str, str]] = {}
    try:
        lines = log.read_text(encoding="utf-8").splitlines() if log else []
    except OSError:
        return []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        alias, kind = event.get("alias"), event.get("event")
        if kind == "deploy-finished" and isinstance(alias, str) and ADDRESS.fullmatch(str(event.get("address", ""))):
            state[alias] = {"alias": alias, "address": event["address"]}
        elif kind == "undo-finished":
            state.pop(str(alias), None)
    return list(state.values())


def fetch_vessels(address: str) -> list[dict[str, Any]]:
    with urllib.request.urlopen(f"http://{address}:{PORT}/v1/fleet", timeout=4) as response:
        body = json.load(response)
    return [row for row in body.get("vessels", []) if isinstance(row, dict) and isinstance(row.get("id"), str)]


class RemoteInventory:
    """Remote vessels merged into the local fleet view; an unreachable device stays listed with unknown state."""

    def __init__(self, log: Path | None, fetch: Callable[[str], list[dict[str, Any]]] = fetch_vessels,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.log, self.fetch, self.clock = log, fetch, clock
        self._cache: tuple[float, list[dict[str, Any]]] | None = None

    def vessels(self) -> list[dict[str, Any]]:
        now = self.clock()
        if self._cache and now - self._cache[0] < TTL_S:
            return self._cache[1]
        remotes = registered_remotes(self.log)

        def one(remote: dict[str, str]) -> list[dict[str, Any]]:
            try:
                rows = self.fetch(remote["address"])[:20]
            except (urllib.error.URLError, OSError, ValueError):
                rows = []
            if not rows:
                return [{"id": f"remote-{remote['alias']}", "name": remote["alias"], "class": "station", "lifecycle": "persistent",
                         "source": "remote", "tailscaleName": None, "online": None, "path": None, "resources": [],
                         "unreachable": True}]
            return [{**row, "source": "remote"} for row in rows]

        with ThreadPoolExecutor(max_workers=4) as pool:
            merged = [row for rows in pool.map(one, remotes[:20]) for row in rows]
        self._cache = (now, merged)
        return merged
