"""Single-instance launcher: builds services, opens the browser window, owns the processes, shuts down cleanly.

Real mode runs on this PC (``%LOCALAPPDATA%\\LongHaul\\Home``). Fixture mode uses a throwaway folder and
scripted hardware, engine, download and offline probe, and never touches the machine.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from pathlib import Path
from typing import Any

from .catalog import CatalogModel, bundled_catalog
from .discovery import SystemProbe
from .download import HttpTransport
from .energy import NvidiaSmiSampler
from .lifecycle import GatewayEngine, HomeLayout, build_provider_config, netstat_connections, probe_online
from .recommend import Candidate
from .server import HomeApp, HomeServer, Services, create_server

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class InstanceLock:
    """One Home per user: an exclusive lock on a file in Home's own state folder."""

    def __init__(self, path: Path):
        self.path, self._file = path, None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._file = handle
        return True

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        handle.close()


def safe_extract(archive: Path, destination: Path) -> list[str]:
    """Unpack the engine bundle, refusing any member that would land outside `destination`."""
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    names = []
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.infolist():
            target = (destination / member.filename).resolve()
            if root != target and root not in target.parents:
                raise ValueError(f"unsafe path in engine bundle: {member.filename!r}")
        bundle.extractall(destination)
        names = bundle.namelist()
    return names


def _gpu_memory_gb() -> float | None:
    try:
        out = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                      text=True, timeout=5, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        return round(sum(float(x) for x in out.split()) / 1024, 1)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def real_services(layout: HomeLayout) -> Services:
    """Services for this PC. The slot is the workstation's shared model slot, so Home and other Long Haul work never overlap."""
    from ..provider.backends import SlotLock

    slot = SlotLock()
    catalog = bundled_catalog()

    def _sha256_file(path: Path) -> str:
        import hashlib
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest()

    def engine_factory(model: CatalogModel, candidate: Candidate) -> GatewayEngine:
        if model.release_pending or not all(f.pinned for f in model.files):
            raise RuntimeError(f"Refusing to activate unpinned model {model.id}")
        for f in model.files:
            artifact = layout.models / model.id / f.name
            if not artifact.is_file() or artifact.stat().st_size != f.size_bytes or _sha256_file(artifact) != f.sha256:
                raise RuntimeError(f"Artifact integrity verification failed for {model.id}/{f.name}")
        runtime = layout.root / "runtime" / model.id
        bundle = next((f for f in model.files if f.kind == "runtime"), None)
        server_exe = runtime / "llama-server.exe"
        stamp_path = runtime / "runtime-verified.json"
        if bundle:
            needs_extract = True
            if server_exe.is_file() and stamp_path.is_file():
                try:
                    stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
                    if (
                        stamp.get("bundle_sha256") == bundle.sha256
                        and stamp.get("server_sha256") == _sha256_file(server_exe)
                    ):
                        needs_extract = False
                except (OSError, ValueError):
                    needs_extract = True
            if needs_extract:
                if runtime.exists():
                    import shutil
                    shutil.rmtree(runtime)
                safe_extract(layout.models / model.id / bundle.name, runtime)
                if not server_exe.is_file():
                    raise RuntimeError(f"Verified runtime archive missing llama-server.exe for {model.id}")
                stamp_path.write_text(
                    json.dumps({"bundle_sha256": bundle.sha256, "server_sha256": _sha256_file(server_exe)}),
                    encoding="utf-8",
                )
        weights = next(f for f in model.files if f.kind == "weights")
        config = build_provider_config(
            layout, model_id=model.id, label=model.name, server=server_exe,
            model=layout.models / model.id / weights.name, profile=candidate.placement, context=model.context_tokens,
            port=_free_port(), devices=",".join(str(i) for i in candidate.devices) or None)
        return GatewayEngine(layout, config, model.id, slot=slot)

    return Services(layout=layout, catalog=catalog, hardware=SystemProbe().probe, transport=HttpTransport(),
                    engine_factory=engine_factory, sampler=NvidiaSmiSampler(), connections=lambda: netstat_connections({os.getpid()}),
                    probe_online=probe_online, memory_gb=_gpu_memory_gb, slot=slot)


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fixture_services(root: Path, hardware: str, download_delay: float = 0.0) -> tuple[Services, Any]:
    from .fixtures import build_world

    world = build_world(root, hardware=hardware, download_delay=download_delay)
    services = Services(layout=world.layout, catalog=world.catalog, hardware=world.probe, transport=world.transport,
                        engine_factory=lambda _m, _c: world.engine, sampler=world.sampler,
                        connections=world.connections, probe_online=world.probe_online,
                        memory_gb=world.engine.memory_gb, fixture=world.control, download_interval=0.05)
    return services, world


# ---------------------------------------------------------------- browser window

def _edge_path() -> str | None:
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            candidate = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if candidate.exists():
                return str(candidate)
    return None


def open_window(url: str) -> None:
    """An app-style Edge window when available (nothing extra to install); the default browser otherwise."""
    edge = _edge_path()
    if edge:
        subprocess.Popen([edge, f"--app={url}"], creationflags=_NO_WINDOW)
    else:
        webbrowser.open(url)


# ---------------------------------------------------------------- run

def _instance_file(layout: HomeLayout) -> Path:
    return layout.state / "instance.json"


def _existing_instance(layout: HomeLayout) -> str | None:
    """If Home is already running, ask it for a fresh one-use launch link."""
    try:
        info = json.loads(_instance_file(layout).read_text(encoding="utf-8"))
        request = urllib.request.Request(f"http://127.0.0.1:{info['port']}/internal/ticket", method="POST",
                                         headers={"X-LH-Instance": info["token"]})
        with urllib.request.urlopen(request, timeout=3) as response:  # noqa: S310 - loopback http
            secret = json.loads(response.read())["secret"]
        return f"http://127.0.0.1:{info['port']}/launch?secret={secret}"
    except (OSError, ValueError, KeyError, urllib.error.URLError):
        return None


def run(*, fixture: bool = False, fixture_hardware: str = "dual_1070", root: str | None = None, port: int = 0,
        browser: bool = True, print_url: bool = False, download_delay: float = 0.0) -> int:
    if fixture:
        work = Path(root) if root else Path(tempfile.mkdtemp(prefix="long-haul-home-fixture-"))
        services, _world = fixture_services(work, fixture_hardware, download_delay)
        layout = services.layout
    else:
        layout = HomeLayout(Path(root)) if root else HomeLayout.default()
        layout.ensure()
    lock = InstanceLock(layout.state / "home.lock")
    if not lock.acquire():
        url = _existing_instance(layout)
        if url and browser:
            open_window(url)
        if print_url and url:
            print(f"LONG_HAUL_HOME_URL={url}", flush=True)
        return 0 if url else 1
    if not fixture:
        services = real_services(layout)
    app = HomeApp(services)
    server: HomeServer = create_server(app, port=port)
    secret = next(iter(server.launch_secrets))
    server.start()
    _instance_file(layout).write_text(json.dumps({"pid": os.getpid(), "port": server.port, "token": server.instance_token}),
                                      encoding="utf-8")
    url = server.launch_url(secret)
    if print_url:
        print(f"LONG_HAUL_HOME_URL={url}", flush=True)
    if browser:
        open_window(url)
    try:
        while not server.exit_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        server.close_all()
        _instance_file(layout).unlink(missing_ok=True)
        lock.release()
        if app.uninstalled:  # the lock file was the last thing in the folder: now it can really go
            shutil.rmtree(layout.state, ignore_errors=True)
            try:
                layout.root.rmdir()  # stays if the person chose to keep the downloaded assistant
            except OSError:
                pass
        if fixture and not root:
            shutil.rmtree(layout.root, ignore_errors=True)
        time.sleep(0)
    return 0
