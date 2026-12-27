"""The Long Haul provider instance in T3 Code's settings file.

T3 owns `settings.json` and may write it at any time, so every change here is a short
read-modify-write of one `providerInstances` entry, written atomically and read back to confirm it
stuck. The file as it was before the provider was first installed is copied once and never
overwritten, so repeated installs or switches cannot lose the original.
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

from .config import ProviderConfig


def default_path() -> Path:
    return Path.home() / ".t3" / "userdata" / "settings.json"


def instance(config: ProviderConfig, agent_dir: Path, pi_binary: Path, *, enabled: bool) -> dict[str, Any]:
    launch = ["--no-approve"]  # Pi then ignores project-local settings, extensions and MCP config.
    if config.pi.tools:
        launch += ["--tools", ",".join(config.pi.tools)]
    environment = {"PI_CODING_AGENT_DIR": str(agent_dir), "PI_OFFLINE": "1"}
    return {
        "driver": "pi",
        "displayName": config.display_name,
        "enabled": enabled,
        "environment": [{"name": name, "value": value, "sensitive": False} for name, value in environment.items()],
        "config": {"enabled": enabled, "binaryPath": str(pi_binary), "launchArgs": " ".join(launch)},
    }


def read(settings: Path) -> dict[str, Any]:
    if not settings.exists():
        return {}
    value = json.loads(settings.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError(f"{settings} does not hold a JSON object")
    return value


def _write(settings: Path, value: dict[str, Any]) -> None:
    settings.parent.mkdir(parents=True, exist_ok=True)
    partial = settings.with_name(settings.name + ".long-haul.partial")
    partial.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    partial.replace(settings)


def backup_once(settings: Path, backup: Path) -> bool:
    """Copy the original settings the first time only. Returns True when a copy was made."""
    if backup.exists() or not settings.exists():
        return False
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(settings, backup)
    return True


def get_instance(settings: Path, instance_id: str) -> dict[str, Any] | None:
    found = read(settings).get("providerInstances", {}).get(instance_id)
    return found if isinstance(found, dict) else None


def _update(settings: Path, instance_id: str, change, *, attempts: int = 3) -> None:
    for _ in range(attempts):
        current = read(settings)
        instances = current.setdefault("providerInstances", {})
        expected = change(instances)
        _write(settings, current)
        time.sleep(0.05)
        if read(settings).get("providerInstances", {}).get(instance_id) == expected:
            return
    raise RuntimeError(f"T3 kept replacing {settings}; close T3 Code and retry")


def put_instance(settings: Path, instance_id: str, value: dict[str, Any]) -> None:
    def change(instances):
        instances[instance_id] = value
        return value

    _update(settings, instance_id, change)


def set_enabled(settings: Path, instance_id: str, enabled: bool) -> bool:
    """Show or hide the provider in T3. Returns False when the instance is not registered."""
    current = get_instance(settings, instance_id)
    if current is None:
        return False

    def change(instances):
        updated = dict(instances[instance_id])
        updated["enabled"] = enabled
        updated["config"] = {**updated.get("config", {}), "enabled": enabled}
        instances[instance_id] = updated
        return updated

    _update(settings, instance_id, change)
    return True


def remove_instance(settings: Path, instance_id: str) -> dict[str, Any] | None:
    """Remove the instance, keeping everything else T3 saved. Returns what was removed."""
    removed = get_instance(settings, instance_id)
    if removed is None:
        return None

    def change(instances):
        instances.pop(instance_id, None)

    _update(settings, instance_id, change)
    return removed
