"""Deterministic, hardware-free fixtures for ``--fixture`` mode and the test-suite.

Nothing here touches a GPU, the network, ``~/.long-haul`` or T3. A scripted fake engine streams
replies, a scripted transport serves small deterministic files (with failure, resume and corruption
injection), fake ``nvidia-smi`` profiles stand in for hardware, and one ``FixtureControl`` lets the
browser tests flip states (go offline, inject an outside connection, fail a download, ...).
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .catalog import ArtifactFile, Catalog, CatalogModel, bundled_catalog
from .discovery import GpuInfo, HardwareProfile
from .download import RemoteIdentity, TransportError
from .lifecycle import (
    EngineError,
    EngineStatus,
    HomeLayout,
    ManifestItem,
    write_manifest,
)

_GIB = 1024 ** 3
_MIB = 1024 ** 2
FIXTURE_CHAT_CONTEXT = 32768

HARDWARE_PROFILES: dict[str, HardwareProfile] = {
    # Anchorage-like: two GTX 1070s. Qualifies for the measured two-card placements.
    "dual_1070": HardwareProfile(
        gpus=tuple(GpuInfo(i, "NVIDIA GeForce GTX 1070", 8192, 7900, "551.23", 151.0) for i in range(2)),
        ram_total_bytes=32 * _GIB, ram_available_bytes=24 * _GIB, disk_free_bytes=400 * _GIB, disk_is_ssd=True,
        cpu_name="Fixture CPU", cpu_threads=16, source="fixture"),
    # One modern card; the Qwen 4 placement for it is experimental until measured.
    "single_gpu": HardwareProfile(
        gpus=(GpuInfo(0, "NVIDIA GeForce RTX 3080", 10240, 9800, "560.94", 320.0),),
        ram_total_bytes=32 * _GIB, ram_available_bytes=26 * _GIB, disk_free_bytes=400 * _GIB, disk_is_ssd=True,
        cpu_name="Fixture CPU", cpu_threads=16, source="fixture"),
    # No graphics card, plenty of everything else: still "not yet" (the CPU fallback is not qualified).
    "cpu_only": HardwareProfile(
        gpus=(), ram_total_bytes=16 * _GIB, ram_available_bytes=11 * _GIB, disk_free_bytes=200 * _GIB,
        disk_is_ssd=True, cpu_name="Fixture CPU", cpu_threads=8, source="fixture"),
    # Nothing usable: no card, little memory, almost no disk.
    "none": HardwareProfile(
        gpus=(), ram_total_bytes=4 * _GIB, ram_available_bytes=2 * _GIB, disk_free_bytes=8 * _GIB,
        disk_is_ssd=False, cpu_name="Fixture CPU", cpu_threads=2, source="fixture"),
}


def pseudo_bytes(seed: str, size: int) -> bytes:
    """Deterministic incompressible-looking bytes."""
    out, counter = bytearray(), 0
    while len(out) < size:
        out += hashlib.sha256(f"{seed}:{counter}".encode()).digest()
        counter += 1
    return bytes(out[:size])


FIXTURE_FILES = {"qwen4-35b-a3b": (6 * _MIB, 1 * _MIB), "qwen3.5-9b": (2 * _MIB, 1 * _MIB)}


def fixture_blobs() -> dict[str, bytes]:
    blobs = {}
    for model_id, (weights, runtime) in FIXTURE_FILES.items():
        blobs[f"https://fixture.invalid/{model_id}/weights.gguf"] = pseudo_bytes(model_id + "-w", weights)
        blobs[f"https://fixture.invalid/{model_id}/engine.zip"] = pseudo_bytes(model_id + "-r", runtime)
    return blobs


def fixture_catalog() -> Catalog:
    """The real placements and evidence, with tiny pinned files so downloads finish in a second."""
    blobs, base = fixture_blobs(), bundled_catalog()
    models: list[CatalogModel] = []
    for model in base.models:
        if model.id not in FIXTURE_FILES:
            models.append(replace(model, context_tokens=FIXTURE_CHAT_CONTEXT) if model.qualified else model)
            continue
        files = []
        for file in model.files:
            leaf = "weights.gguf" if file.kind == "weights" else "engine.zip"
            url = f"https://fixture.invalid/{model.id}/{leaf}"
            data = blobs[url]
            files.append(ArtifactFile(file.name, len(data), url, hashlib.sha256(data).hexdigest(), file.kind))
        models.append(replace(model, files=tuple(files), context_tokens=FIXTURE_CHAT_CONTEXT))
    return Catalog(version="fixture-1", issued_at=base.issued_at, models=tuple(models))


class ScriptedTransport:
    """Serves in-memory files with scripted failures. Satisfies ``download.Transport``."""

    def __init__(self, blobs: dict[str, bytes] | None = None, *, chunk: int = 64 * 1024, delay: float = 0.0):
        self.blobs = dict(blobs if blobs is not None else fixture_blobs())
        self.chunk, self.delay = chunk, delay
        self.etags: dict[str, str] = {u: f'"{hashlib.sha256(b).hexdigest()[:12]}"' for u, b in self.blobs.items()}
        self.fail_after: dict[str, int] = {}  # url -> bytes to serve before one scripted drop
        self.corrupt: set[str] = set()
        self.size_override: dict[str, int] = {}
        self.gate = threading.Event()
        self.gate.set()
        self.requests: list[tuple[str, int]] = []  # (url, offset) for resume assertions

    def identity(self, url: str) -> RemoteIdentity:
        if url not in self.blobs:
            raise TransportError("not found")
        return RemoteIdentity(self.size_override.get(url, len(self.blobs[url])), self.etags[url])

    def fetch(self, url: str, offset: int, etag: str | None) -> Iterator[bytes]:
        self.requests.append((url, offset))
        data = bytearray(self.blobs[url])
        if url in self.corrupt and len(data) > 10:
            data[len(data) // 2] ^= 0xFF
        served = 0
        limit = self.fail_after.get(url)
        for start in range(offset, len(data), self.chunk):
            while not self.gate.wait(0.05):
                pass
            if self.delay:
                time.sleep(self.delay)
            piece = bytes(data[start:start + self.chunk])
            if limit is not None and served + len(piece) > limit:
                piece = piece[: max(limit - served, 0)]
                if piece:
                    yield piece
                self.fail_after.pop(url, None)  # one scripted drop, then the network recovers
                raise TransportError("scripted connection drop")
            served += len(piece)
            yield piece


class FixtureSampler:
    """Idle draw until the engine is working, then idle + `watts` (so incremental power is exactly `watts`)."""

    def __init__(self, control: FixtureControl | None = None, idle: float = 20.0):
        self.control, self.idle = control, idle
        self.engine: FixtureEngine | None = None

    def gpu_watts(self) -> list[float]:
        extra = self.control.watts if self.control else 200.0
        busy = self.engine is not None and self.engine.in_flight > 0
        return [self.idle + (extra if busy else 0.0)]


def _set_download_hold(transport: ScriptedTransport, value: Any) -> None:
    transport.gate.clear() if value else transport.gate.set()


def _set_download_fail_after(transport: ScriptedTransport, value: Any) -> None:
    for url in transport.blobs:
        transport.fail_after[url] = int(value)


def _set_download_delay(transport: ScriptedTransport, value: Any) -> None:
    transport.delay = float(value)


def _set_download_corrupt(transport: ScriptedTransport, value: Any) -> None:
    (transport.corrupt.update if value else transport.corrupt.clear)(*([transport.blobs] if value else []))


_TRANSPORT_CHANGES: dict[str, Callable[[ScriptedTransport, Any], None]] = {
    "download_hold": _set_download_hold,
    "download_fail_after": _set_download_fail_after,
    "download_delay": _set_download_delay,
    "download_corrupt": _set_download_corrupt,
}


@dataclass
class FixtureControl:
    """Mutable switches for tests. Applied through ``POST /api/fixture/control`` in fixture mode only."""

    hardware: str = "dual_1070"
    online: bool = True
    external_connections: list[dict[str, Any]] = field(default_factory=list)
    fault: str | None = None
    token_delay: float = 0.01
    wake_seconds: float = 0.3
    reply_seconds: float = 11.2
    watts: float = 200.0
    memory_loaded_gb: float = 9.2
    memory_idle_gb: float = 0.4
    unload_fails: bool = False
    reply: str | None = None

    def apply(self, changes: dict[str, Any], transport: ScriptedTransport | None = None) -> None:
        for key, value in changes.items():
            if transport is not None and key in _TRANSPORT_CHANGES:
                _TRANSPORT_CHANGES[key](transport, value)
            elif hasattr(self, key) and not key.startswith("_"):
                setattr(self, key, value)


class FixtureEngine:
    """Scripted assistant: wakes, streams a deterministic reply word by word, frees memory when unloaded."""

    def __init__(self, control: FixtureControl, model: str = "qwen4-35b-a3b"):
        self.control, self.model = control, model
        self._state = "asleep"
        self._since: str | None = None
        self._lock = threading.Lock()
        self.in_flight = 0

    # -- state
    def status(self) -> EngineStatus:
        return EngineStatus(self._state, self.model, self._since, self.in_flight, 0.0)

    def memory_gb(self) -> float:
        return self.control.memory_loaded_gb if self._state in ("ready", "waking") else self.control.memory_idle_gb

    def wake(self) -> None:
        if self._state in ("ready", "waking"):
            return
        self._state = "waking"

        def finish() -> None:
            time.sleep(self.control.wake_seconds)
            if self._state == "waking":
                self._state, self._since = "ready", time.strftime("%Y-%m-%dT%H:%M:%S")

        threading.Thread(target=finish, name="fixture-wake", daemon=True).start()

    def unload(self) -> bool:
        if self.control.unload_fails:
            raise EngineError("stop_unconfirmed", "scripted: could not confirm the engine stopped", "fix")
        was = self._state != "asleep"
        self._state = "asleep"
        return was

    def shutdown(self) -> None:
        self._state = "asleep"

    def listeners(self) -> list[str]:
        return ["127.0.0.1"]

    # -- chat
    def scripted_reply(self, messages: list[dict[str, str]]) -> str:
        if self.control.reply:
            return self.control.reply
        last = messages[-1]["content"].lower() if messages else ""
        if "poem" in last:
            return "Soft paws by the door,\nA wag that says you're home,\nMy heart is never alone."
        if "[file:" in last:
            return "Here is a short summary of your file. It stays on this PC."
        return "Hello! I'm running on this PC. I can help with writing, explaining documents, and brainstorming."

    def stream_chat(self, messages: list[dict[str, str]], *, max_tokens: int,
                    cancel: threading.Event) -> Iterator[tuple[str, dict[str, Any]]]:
        if self.control.fault:
            raise EngineError(self.control.fault, f"scripted fault: {self.control.fault}",
                              {"admission_deferred": "wake", "stop_unconfirmed": "fix", "too_large": "none"}.get(
                                  self.control.fault, "retry"))
        if self._state != "ready":
            yield "status", {"phase": "waking", "eta_s": 18}
            self.wake()
            while self._state != "ready":
                if cancel.is_set():
                    return
                time.sleep(0.02)
        yield "status", {"phase": "writing"}
        self.in_flight += 1
        try:
            words = self.scripted_reply(messages).split(" ")
            produced = 0
            for index, word in enumerate(words):
                if cancel.is_set():
                    return
                time.sleep(self.control.token_delay)
                produced += 1
                yield "token", {"text": word + (" " if index < len(words) - 1 else "")}
            yield "usage", {"prompt_tokens": sum(len(m["content"]) for m in messages) // 4 + 1,
                            "completion_tokens": produced, "seconds": self.control.reply_seconds}
        finally:
            self.in_flight -= 1


@dataclass
class FixtureWorld:
    """Everything fixture mode swaps in for the real machine."""

    layout: HomeLayout
    control: FixtureControl
    catalog: Catalog
    transport: ScriptedTransport
    engine: FixtureEngine
    sampler: FixtureSampler

    def hardware(self, _target: Path | None = None) -> HardwareProfile:
        return HARDWARE_PROFILES[self.control.hardware]

    def probe(self, target_dir: Path) -> HardwareProfile:
        return self.hardware(target_dir)

    def connections(self) -> list[dict[str, Any]]:
        return list(self.control.external_connections)

    def probe_online(self) -> dict[str, Any]:
        return {"online": bool(self.control.online), "checked": ["1.1.1.1:443", "8.8.8.8:53", "dns"]}


def build_world(root: Path, *, hardware: str = "dual_1070", download_delay: float = 0.0) -> FixtureWorld:
    layout = HomeLayout(Path(root))
    layout.ensure()
    control = FixtureControl(hardware=hardware)
    transport = ScriptedTransport(delay=download_delay)
    write_fixture_manifest(layout)
    engine, sampler = FixtureEngine(control), FixtureSampler(control)
    sampler.engine = engine
    return FixtureWorld(layout, control, fixture_catalog(), transport, engine, sampler)


def write_fixture_manifest(layout: HomeLayout) -> None:
    """A stand-in for what the installer records: program, background helper, model, shortcut, chats."""
    program, helper, shortcut = layout.root / "app", layout.root / "helper", layout.root / "shortcuts"
    for folder, name, size in ((program, "LongHaulHome.exe", 4096), (helper, "helper.cfg", 256),
                               (shortcut, "Long Haul Home.lnk", 512)):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b"\0" * size)
    write_manifest(layout, [
        ManifestItem("The Long Haul program", "program", str(program)),
        ManifestItem("The background helper", "task", str(helper)),
        ManifestItem("Your downloaded assistant", "model", str(layout.models), optional=True),
        ManifestItem("Shortcuts", "shortcut", str(shortcut)),
    ])
