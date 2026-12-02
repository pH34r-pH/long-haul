"""Other devices on the tailnet, and a dry-run plan for adding one to the fleet.

Everything here is read-only. ``deploy_plan`` describes what an onboarding run would do and
what blocks it; it never connects to the device. Execution is a separate, owner-confirmed step
(design: docs/design/onboarding.md).
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

SERVICE = "long-haul-bridge"
FLEET_PORT = 8787


def _dns(name: object) -> str | None:
    return name.rstrip(".").casefold() if isinstance(name, str) and name.strip() else None


def _path(node: Mapping[str, Any], online: bool | None) -> str | None:
    if not online:
        return None
    return "direct" if node.get("CurAddr") else "relay" if node.get("Relay") else None


def _strings(value: object) -> list[str]:
    return [item for item in value or [] if isinstance(item, str)]


def _peer_view(node: Mapping[str, Any], known: set[str | None]) -> dict[str, Any]:
    dns = _dns(node.get("DNSName")) or ""
    online = node.get("Online") if isinstance(node.get("Online"), bool) else None
    return {
        "name": str(node.get("HostName") or dns.split(".")[0]),
        "dnsName": dns,
        "os": str(node.get("OS") or "unknown"),
        "online": online,
        "path": _path(node, online),
        "tags": _strings(node.get("Tags")),
        "addresses": _strings(node.get("TailscaleIPs")),
        "inFleet": dns in known,
    }


def tailnet_peers(status: Mapping[str, Any] | None, fleet_names: Iterable[str | None]) -> list[dict[str, Any]]:
    """Peers as Tailscale reports them, marked with whether they are already fleet vessels."""
    known = {_dns(name) for name in fleet_names} - {None}
    nodes = ((status or {}).get("Peer") or {}).values()
    peers = [_peer_view(node, known) for node in nodes if isinstance(node, Mapping) and _dns(node.get("DNSName"))]
    return sorted(peers, key=lambda p: (p["inFleet"], not p["online"], p["name"].casefold()))


def plan_hash(plan: Mapping[str, Any]) -> str:
    """Identifies the exact plan the owner saw; a deploy request must quote it."""
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def deploy_plan(peer: Mapping[str, Any], ssh: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What adding ``peer`` would involve. ``blockers`` must be empty before a run may start.

    ``ssh`` is ``{"alias": str | None, "status": "ok" | "unchecked" | <failure>, "detail": str}`` describing the
    owner's own SSH access to the device; ``None`` means access has not been looked at.
    """
    os_name = peer.get("os")
    blockers: list[str] = []
    if peer.get("inFleet"):
        blockers.append("Already in the fleet.")
    if os_name in {"android", "iOS", "ios"}:
        return {"device": peer.get("name"), "method": "app", "blockers": blockers, "steps": [
            "Open flash.tyharbin.com/app.html on the phone and install Long Haul with your download key.",
            "Turn on Tailscale, open Long Haul, enter the Fleet address, then Enroll this phone.",
        ]}
    if os_name == "windows":
        return {"device": peer.get("name"), "method": "local", "blockers": blockers, "steps": [
            "This installer uses SSH and systemd, so Windows devices are set up on the device itself.",
            ("On the device, install Long Haul (`uv tool install long-haul` from the signed release) and run "
             f"`python -m long_haul.bridge.fleet`; it serves the Fleet inventory on its tailnet address, port {FLEET_PORT}."),
            "Open http://127.0.0.1:8788 on that device to check it, then it appears here once its probe answers.",
        ]}
    if os_name != "linux":
        blockers.append(f"No installer for {os_name} yet.")
    if not peer.get("online"):
        blockers.append("The device is offline.")
    alias = (ssh or {}).get("alias")
    if ssh is not None and not alias:
        blockers.append("No SSH access yet. Add a `Host` entry for it to ~/.ssh/config and make sure `ssh <name>` "
                        "works without a password prompt.")
    elif ssh is not None and ssh.get("status") not in {"ok", "unchecked"}:
        blockers.append(str(ssh.get("detail") or "SSH access is not working."))
    target = alias or peer.get("name")
    steps = [
        f"Connect with your own SSH access (`ssh {target}`). Nothing is added to the device's SSH setup, and no keys are copied.",
        "Check it is Linux with systemd user services and linger on, and show what was found before changing anything.",
        "Send the Long Haul release over that connection and verify its SHA-256 on the device.",
        "Install a pinned private Python and a virtual environment under ~/.local/share/long-haul. No sudo, no system changes.",
        (f"Start a user service `{SERVICE}` that serves the read-only Fleet inventory on the device's tailnet address "
         f"only, port {FLEET_PORT}, for your tailnet account only."),
        "Probe it from here over the tailnet; the device counts as added only if the probe answers.",
        "Append an onboarding record (who, which release, result). Undo removes the service and the install.",
    ]
    return {"device": peer.get("name"), "method": "ssh", "alias": alias, "blockers": blockers, "steps": steps}
