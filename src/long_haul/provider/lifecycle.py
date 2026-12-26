"""Install once, then switch on and off with one command each; uninstall removes what install added.

* `install` writes everything under one root (configuration, gateway runtime, generated Pi agent,
  logs), registers a disabled per-user scheduled task, and adds the provider to T3 hidden. It does
  not start anything. Re-running it updates an installed provider that is off.
* `on` enables and starts the task and shows the provider in T3. A model loads only when a request
  needs it and the admission policy allows it.
* `off` stops the gateway and its model server, disables the task and hides the provider in T3.
  Nothing is removed; `on` brings it back.
* `uninstall` turns the provider off, deletes the task and the T3 entry, and deletes the root.
  Models are referenced by path and never deleted.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import t3_settings
from .admission import evaluate
from .backends import BackendFailed, launch_spec, require_cuda
from .config import ProviderConfig, load, missing_files
from .gateway import SERVICE
from .layout import Layout
from .pi_agent import write_agent_dir
from .pi_files import write_json
from .scheduler import TASK_NAME, TaskScheduler, current_user, task_enabled, task_xml

LEGACY_TASK = "Long Haul Fleet model"
LEGACY_INSTANCE = "long_haul_fleet"
LEGACY_NODE = Path.home() / ".long-haul" / "model" / "node.json"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ProviderError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def read_manifest(layout: Layout) -> dict[str, Any]:
    if not layout.manifest.exists():
        raise ProviderError(f"the Long Haul provider is not installed in {layout.root}; run `long-haul provider install`")
    return json.loads(layout.manifest.read_text(encoding="utf-8"))


def _config(layout: Layout) -> ProviderConfig:
    return ProviderConfig.model_validate_json(layout.config.read_text(encoding="utf-8"))


# -- gateway client ----------------------------------------------------------------------------
def _request(port: int, method: str, path: str, key: str | None = None, timeout: float = 2) -> tuple[int, Any] | None:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        try:
            return response.status, json.loads(body)
        except ValueError:
            return response.status, None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def gateway_up(port: int) -> bool:
    answer = _request(port, "GET", "/healthz", timeout=1)
    return bool(answer and answer[0] == 200 and isinstance(answer[1], dict) and answer[1].get("service") == SERVICE)


def _port_taken(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _wait(predicate, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.25)
    return predicate()


# -- command shim ------------------------------------------------------------------------------
SHIM_NAME = "long-haul-provider.cmd"


def _shim_dir() -> Path | None:
    """`~/.local/bin` when it is on PATH (uv and pipx put tools there), else None."""
    candidate = Path.home() / ".local" / "bin"
    on_path = {os.path.normcase(os.path.abspath(part)) for part in os.environ.get("PATH", "").split(os.pathsep) if part}
    return candidate if os.path.normcase(os.path.abspath(candidate)) in on_path else None


def write_shim(layout: Layout, executable: Path) -> Path | None:
    """`long-haul-provider on|off|status|...` from any shell, without activating the private environment."""
    folder = _shim_dir()
    if os.name != "nt" or folder is None:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    shim = folder / SHIM_NAME
    # One line ending in `exit /b`, so cmd never reads the file again after uninstall deletes it.
    shim.write_text(f'@"{executable}" provider %* --root "{layout.root}" & exit /b\r\n', encoding="utf-8")
    return shim


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def _delete_after_exit(root: Path, shim: Path | None) -> None:
    """Windows cannot delete the running interpreter, so a detached shell finishes the removal."""
    command = f'ping -n 3 127.0.0.1 >nul & rmdir /s /q "{root}"'
    if shim is not None:
        command += f' & del /f /q "{shim}"'
    subprocess.Popen(["cmd.exe", "/d", "/c", command], cwd=os.environ.get("SystemRoot") or str(Path.home()),
                     creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)


# -- runtime and Pi ----------------------------------------------------------------------------
def _source_root() -> Path:
    root = Path(__file__).resolve().parents[3]
    if not (root / "pyproject.toml").is_file():
        raise ProviderError("cannot find the Long Haul source folder; pass --source or use --runtime current")
    return root


def _venv_python(venv: Path, windowed: bool = False) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / ("pythonw.exe" if windowed else "python.exe")
    return venv / "bin" / "python"


def _prepare_runtime(layout: Layout, runtime: str, source: Path | None) -> tuple[Path, Path, bool]:
    """Return (python, windowless python, owned) for the gateway."""
    if runtime == "current":
        python = Path(sys.executable)
        windowed = python.with_name("pythonw.exe")
        return python, windowed if windowed.is_file() else python, False
    if not _venv_python(layout.venv).is_file():
        subprocess.run([sys.executable, "-m", "venv", str(layout.venv)], check=True, creationflags=_NO_WINDOW)
    python = _venv_python(layout.venv)
    pip = [str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--quiet"]
    tree = str(source or _source_root())
    subprocess.run([*pip, tree], check=True, creationflags=_NO_WINDOW)  # dependencies
    # The package version does not change between source revisions, so replace the package itself explicitly.
    subprocess.run([*pip, "--force-reinstall", "--no-deps", tree], check=True, creationflags=_NO_WINDOW)
    windowed = _venv_python(layout.venv, windowed=True)
    return python, windowed if windowed.is_file() else python, True


def _prepare_pi(config: ProviderConfig, layout: Layout, pi: Path | None) -> tuple[Path, bool]:
    chosen = pi or config.pi.binary
    if chosen:
        if not chosen.is_file():
            raise ProviderError(f"Pi was not found at {chosen}")
        return chosen.resolve(), False
    npm = shutil.which("npm")
    if not npm:
        raise ProviderError("Pi is not configured and npm is not on PATH; install Node.js or pass --pi")
    subprocess.run([npm, "install", "--prefix", str(layout.pi), "--no-audit", "--no-fund", config.pi.package],
                   check=True, creationflags=_NO_WINDOW)
    binary = layout.pi / "node_modules" / ".bin" / ("pi.cmd" if os.name == "nt" else "pi")
    if not binary.is_file():
        raise ProviderError(f"npm finished but {binary} is missing")
    return binary, True


# -- legacy single-model provider --------------------------------------------------------------
def _listener_pids(port: int) -> list[int]:
    if os.name != "nt":
        return []
    done = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, errors="replace",
                          creationflags=_NO_WINDOW, check=False)
    pids = set()
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "LISTENING" and re.search(rf"[:.]{port}$", parts[1]):
            pids.add(int(parts[4]))
    return sorted(pids)


def _image(pid: int) -> str:
    done = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                          errors="replace", creationflags=_NO_WINDOW, check=False)
    first = done.stdout.strip().splitlines()[:1]
    return first[0].split('","')[0].strip('"').lower() if first else ""


def _retire_legacy(scheduler: TaskScheduler, settings: Path, layout: Layout) -> dict[str, Any] | None:
    record: dict[str, Any] = {}
    xml = scheduler.export(LEGACY_TASK)
    if xml is not None:
        saved = layout.backups / "legacy-task.xml"
        saved.write_text(xml, encoding="utf-16")
        scheduler.end(LEGACY_TASK)
        scheduler.delete(LEGACY_TASK)
        record["task"] = {"name": LEGACY_TASK, "xml": str(saved)}
    if LEGACY_NODE.is_file():
        port = int(json.loads(LEGACY_NODE.read_text(encoding="utf-8")).get("port", 0) or 0)
        # The old supervisor did not own its server in a job, so ending the task can leave it running.
        stopped = []
        for pid in _listener_pids(port) if port else []:
            if _image(pid) == "llama-server.exe":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=_NO_WINDOW,
                               check=False)
                stopped.append(pid)
        if stopped:
            record["stopped_servers"] = stopped
    removed = t3_settings.remove_instance(settings, LEGACY_INSTANCE)
    if removed is not None:
        record["instance"] = {"id": LEGACY_INSTANCE, "value": removed}
    return record or None


def _restore_legacy(scheduler: TaskScheduler, settings: Path, legacy: dict[str, Any]) -> list[str]:
    restored = []
    task = legacy.get("task")
    if task and Path(task["xml"]).is_file():
        scheduler.create(task["name"], Path(task["xml"]).read_text(encoding="utf-16"))
        restored.append(f"scheduled task {task['name']!r}")
    instance = legacy.get("instance")
    if instance:
        t3_settings.put_instance(settings, instance["id"], instance["value"])
        restored.append(f"T3 provider {instance['id']!r}")
    return restored


# -- commands ----------------------------------------------------------------------------------
@dataclass(frozen=True)
class InstallOptions:
    pi: Path | None = None  # an existing pi or pi.cmd; otherwise the configured one or a fresh npm install
    runtime: str = "venv"  # "venv": private environment under the root; "current": this interpreter
    source: Path | None = None  # Long Haul source for the private environment
    replace_legacy: bool = False


def _validated(config_path: Path, layout: Layout) -> ProviderConfig:
    config = load(config_path)
    missing = missing_files(config)
    if missing:
        raise ProviderError("files named in the configuration are missing:\n  " + "\n  ".join(missing))
    for entry in (entry for entry in config.models if not entry.variant_of):  # profile options and CUDA devices
        try:
            require_cuda(entry, launch_spec(entry, 1, layout.state / "backend.key", "check"))
        except BackendFailed as error:
            raise ProviderError(str(error)) from error
    return config


def _previous_install(layout: Layout, settings: Path, config: ProviderConfig) -> dict[str, Any] | None:
    if not layout.manifest.exists():
        return None
    previous = json.loads(layout.manifest.read_text(encoding="utf-8"))
    if gateway_up(_config(layout).port):
        raise ProviderError("the provider is on; run `long-haul provider off` before reinstalling")
    if previous.get("instance_id") not in (None, config.instance_id):
        t3_settings.remove_instance(settings, previous["instance_id"])
    return previous


def _write_config_and_key(layout: Layout, config: ProviderConfig) -> str:
    layout.ensure()
    layout.config.write_text(config.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if not layout.gateway_key.exists():
        layout.gateway_key.write_text(secrets.token_urlsafe(32) + "\n", encoding="ascii")
    return layout.gateway_key.read_text(encoding="ascii").strip()


def _register(layout: Layout, settings: Path, scheduler: TaskScheduler, config: ProviderConfig,
              windowed: Path, pi_binary: Path) -> bool:
    """Create the disabled task and the hidden T3 entry. Returns True when the T3 backup was taken now."""
    arguments = f'-m long_haul provider serve --root "{layout.root}"'
    scheduler.create(TASK_NAME, task_xml(user=current_user(), command=windowed, arguments=arguments,
                                         working_directory=layout.root, enabled=False))
    backed_up = t3_settings.backup_once(settings, layout.t3_backup)
    t3_settings.put_instance(settings, config.instance_id,
                             t3_settings.instance(config, layout.agent, pi_binary, enabled=False))
    return backed_up


def install(config_path: Path, *, layout: Layout, settings: Path, scheduler: TaskScheduler,
            options: InstallOptions | None = None) -> dict[str, Any]:
    options = options or InstallOptions()
    config = _validated(config_path, layout)
    previous = _previous_install(layout, settings, config)
    key = _write_config_and_key(layout, config)
    python, windowed, runtime_owned = _prepare_runtime(layout, options.runtime, options.source)
    pi_binary, pi_owned = _prepare_pi(config, layout, options.pi)
    write_agent_dir(layout.agent, config, key)
    shim = write_shim(layout, python.with_name("long-haul.exe")) if runtime_owned else None
    backed_up = _register(layout, settings, scheduler, config, windowed, pi_binary)
    legacy = previous.get("legacy") if previous else None
    if options.replace_legacy:
        legacy = _retire_legacy(scheduler, settings, layout) or legacy
    write_json(layout.manifest, {
        "schema_version": 1,
        "installed": previous["installed"] if previous else _now(),
        "updated": _now(),
        "root": str(layout.root),
        "task": TASK_NAME,
        "t3_settings": str(settings),
        "instance_id": config.instance_id,
        "runtime": {"python": str(python), "windowless": str(windowed), "owned": runtime_owned},
        "pi": {"binary": str(pi_binary), "owned": pi_owned},
        "t3_backup": str(layout.t3_backup) if layout.t3_backup.exists() else None,
        "shim": str(shim) if shim else None,
        "legacy": legacy,
    })
    command = "long-haul-provider" if shim else f'"{python.with_name("long-haul.exe")}" provider'
    return {"installed": str(layout.root), "state": "off", "models": [entry.id for entry in config.models],
            "default_model": config.default_model, "t3_backup_created": backed_up, "legacy": legacy,
            "commands": {action: f"{command} {action}" for action in ("on", "off", "status", "uninstall")}}


def turn_on(*, layout: Layout, settings: Path, scheduler: TaskScheduler, wait_seconds: float = 30) -> dict[str, Any]:
    manifest = read_manifest(layout)
    config = _config(layout)
    if not gateway_up(config.port):
        if _port_taken(config.port):
            raise ProviderError(f"127.0.0.1:{config.port} is used by another program; set a free \"port\" in the "
                                "configuration and re-run install")
        scheduler.enable(TASK_NAME)
        scheduler.run(TASK_NAME)
        if not _wait(lambda: gateway_up(config.port), wait_seconds):
            raise ProviderError(f"the gateway did not start; see {layout.logs / 'gateway.log'}")
    else:
        scheduler.enable(TASK_NAME)
    if not t3_settings.set_enabled(settings, manifest["instance_id"], True):
        t3_settings.put_instance(settings, manifest["instance_id"],
                                 t3_settings.instance(config, layout.agent, Path(manifest["pi"]["binary"]), enabled=True))
    return status(layout=layout, settings=settings, scheduler=scheduler)


def turn_off(*, layout: Layout, settings: Path, scheduler: TaskScheduler, wait_seconds: float = 30) -> dict[str, Any]:
    manifest = read_manifest(layout)
    config = _config(layout)
    scheduler.disable(TASK_NAME)  # first, so nothing restarts the gateway behind us
    if gateway_up(config.port):
        key = layout.gateway_key.read_text(encoding="ascii").strip()
        _request(config.port, "POST", "/admin/shutdown", key)
        if not _wait(lambda: not gateway_up(config.port), wait_seconds):
            scheduler.end(TASK_NAME)
            _wait(lambda: not gateway_up(config.port), 10)
    if gateway_up(config.port):
        raise ProviderError(f"the gateway on 127.0.0.1:{config.port} did not stop")
    t3_settings.set_enabled(settings, manifest["instance_id"], False)
    return status(layout=layout, settings=settings, scheduler=scheduler)


def unload(*, layout: Layout) -> bool:
    config = _config(layout)
    answer = _request(config.port, "POST", "/admin/unload", layout.gateway_key.read_text(encoding="ascii").strip(),
                      timeout=30)
    if answer is None:
        raise ProviderError("gateway did not answer. Check provider status before assuming the model stopped.")
    if answer[0] != 200:
        raise ProviderError("model stop unconfirmed. Check provider status and retry unload.")
    return bool(isinstance(answer[1], dict) and answer[1].get("unloaded"))


def status(*, layout: Layout, settings: Path, scheduler: TaskScheduler) -> dict[str, Any]:
    if not layout.manifest.exists():
        return {"installed": False, "root": str(layout.root)}
    manifest = read_manifest(layout)
    config = _config(layout)
    xml = scheduler.export(TASK_NAME)
    gateway = None
    if gateway_up(config.port):
        answer = _request(config.port, "GET", "/admin/status", layout.gateway_key.read_text(encoding="ascii").strip())
        gateway = answer[1] if answer and answer[0] == 200 else {"reachable": True}
    instance = t3_settings.get_instance(settings, manifest["instance_id"])
    admission = gateway.get("admission") if isinstance(gateway, dict) else None
    if admission is None and config.admission is not None:
        decision = evaluate(config.admission)
        admission = {"admitted": decision.admitted, "reason": decision.reason}
    return {
        "installed": True,
        "root": str(layout.root),
        "on": bool(xml and task_enabled(xml)),
        "task": {"name": TASK_NAME, "exists": xml is not None, "enabled": bool(xml and task_enabled(xml))},
        "gateway": gateway,
        "port": config.port,
        "t3": {"instance": manifest["instance_id"], "registered": instance is not None,
               "enabled": bool(instance and instance.get("enabled"))},
        "admission": admission,
        "default_model": config.default_model,
        "models": [{"id": entry.id, "label": entry.label, "context": entry.context,
                    "backend": f"variant of {entry.variant_of}" if entry.variant_of else entry.backend.kind}
                   for entry in config.models],
    }


def uninstall(*, layout: Layout, settings: Path, scheduler: TaskScheduler,
              restore_legacy: bool = False) -> dict[str, Any]:
    if not layout.manifest.exists():
        raise ProviderError(f"nothing to uninstall in {layout.root}")
    manifest = read_manifest(layout)
    removed = []
    if gateway_up(_config(layout).port):
        turn_off(layout=layout, settings=settings, scheduler=scheduler)
    scheduler.delete(TASK_NAME)
    removed.append(f"scheduled task {TASK_NAME!r}")
    if t3_settings.remove_instance(settings, manifest["instance_id"]) is not None:
        removed.append(f"T3 provider {manifest['instance_id']!r}")
    restored = _restore_legacy(scheduler, settings, manifest["legacy"]) if restore_legacy and manifest.get("legacy") else []
    shim = Path(manifest["shim"]) if manifest.get("shim") else None
    if _inside(Path(sys.executable), layout.root):
        _delete_after_exit(layout.root, shim)
        removed.append(f"{layout.root} (removed when this command exits)")
        if shim is not None:
            removed.append(str(shim))
        return {"removed": removed, "restored": restored}
    if shim is not None and shim.is_file():
        shim.unlink()
        removed.append(str(shim))
    for attempt in range(10):
        try:
            shutil.rmtree(layout.root)
            break
        except FileNotFoundError:
            break
        except OSError:
            if attempt == 9:
                raise
            time.sleep(0.5)  # a just-stopped process can hold a file handle briefly
    removed.append(str(layout.root))
    return {"removed": removed, "restored": restored}
