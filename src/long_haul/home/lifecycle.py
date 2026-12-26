"""Home's own lifecycle: data root, engine control, pause, slot, trust checks and uninstall.

Home never uses ``provider/lifecycle.py`` (which prepares Pi, registers T3 and schedules tasks).
Everything Home owns lives under one root, ``%LOCALAPPDATA%\\LongHaul\\Home``, listed in
``manifest.json``. Uninstall reads that manifest and deletes only what it names, and only inside
the root: it never touches ``~/.long-haul``, T3 settings, Fleet files, or the person's documents.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NotRequired, Protocol, TypedDict, Unpack

log = logging.getLogger("long_haul.home")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PAUSE_REASON = "paused by you"


class EngineError(Exception):
    """A failure the person can act on. ``code`` maps to plain copy in the UI (never shown raw)."""

    def __init__(self, code: str, message: str = "", action: str = "retry"):
        super().__init__(message or code)
        self.code, self.message, self.action = code, message or code, action


# ---------------------------------------------------------------- layout and manifest

@dataclass(frozen=True)
class HomeLayout:
    root: Path

    @classmethod
    def default(cls) -> HomeLayout:
        base = os.environ.get("LOCALAPPDATA")
        return cls(Path(base) / "LongHaul" / "Home" if base else Path.home() / ".local" / "share" / "long-haul" / "home")

    models = property(lambda s: s.root / "models")
    staging = property(lambda s: s.root / "staging")
    state = property(lambda s: s.root / "state")
    logs = property(lambda s: s.root / "logs")
    chats = property(lambda s: s.root / "chats")
    files = property(lambda s: s.root / "files")
    engine = property(lambda s: s.root / "engine")
    api = property(lambda s: s.state / "api-keys.json")
    manifest = property(lambda s: s.root / "manifest.json")
    paused_flag = property(lambda s: s.state / "paused")
    settings = property(lambda s: s.state / "settings.json")
    slot_path = property(lambda s: s.state / "model-slot.lock")

    def ensure(self) -> None:
        for folder in (self.models, self.staging, self.state, self.logs):
            folder.mkdir(parents=True, exist_ok=True)


def _tree_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if not path.is_dir():
        return 0
    return sum(p.stat().st_size for p in path.glob("**/*") if p.is_file())


@dataclass(frozen=True)
class ManifestItem:
    label: str
    kind: str  # program | task | model | shortcut | chats | data
    path: str
    optional: bool = False  # user may keep it (the model and saved chats)


def write_manifest(layout: HomeLayout, items: Iterable[ManifestItem]) -> None:
    layout.root.mkdir(parents=True, exist_ok=True)
    tmp = layout.manifest.with_suffix(".tmp")
    tmp.write_text(json.dumps({"schema": 1, "items": [vars(i) for i in items]}, indent=1), encoding="utf-8")
    os.replace(tmp, layout.manifest)


def read_manifest(layout: HomeLayout) -> list[ManifestItem]:
    try:
        raw = json.loads(layout.manifest.read_text(encoding="utf-8"))
        return [ManifestItem(**i) for i in raw["items"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def uninstall_plan(layout: HomeLayout, extra_roots: tuple[Path, ...] = ()) -> dict[str, Any]:
    """What removal would delete, with live sizes. Items outside the allowed roots are listed as refused."""
    allowed = (layout.root, *extra_roots)
    items = []
    for item in read_manifest(layout):
        path = Path(item.path)
        ok = any(_inside(path, root) for root in allowed)
        size = _tree_bytes(path) if ok else 0
        items.append({"label": item.label, "kind": item.kind, "path": item.path, "optional": item.optional,
                      "size_bytes": size, "size_gb": round(size / 1024 ** 3, 2), "refused": not ok})
    return {"items": items, "note": "Your own documents are never touched."}


def export_chats(layout: HomeLayout, destination: Path) -> int:
    destination.mkdir(parents=True, exist_ok=True)
    count = 0
    if layout.chats.is_dir():
        for chat in layout.chats.glob("*.json"):
            shutil.copy2(chat, destination / chat.name)
            count += 1
    return count


def execute_uninstall(layout: HomeLayout, *, delete_model: bool = True, save_chats_to: Path | None = None,
                      extra_roots: tuple[Path, ...] = (), on_item: Callable[[str], None] = lambda _l: None) -> dict[str, Any]:
    """Delete exactly the manifest's items. Anything outside the allowed roots is refused, not deleted."""
    saved = export_chats(layout, save_chats_to) if save_chats_to else 0
    allowed = (layout.root, *extra_roots)
    removed, refused, kept = [], [], []
    for item in read_manifest(layout):
        path = Path(item.path)
        if not any(_inside(path, root) for root in allowed):
            refused.append(item.label)
            continue
        if item.kind == "model" and not delete_model:
            kept.append(item.label)
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        removed.append(item.label)
        on_item(item.label)
    # Whatever Home created under its own root goes too, unless the model was kept.
    for name in ("staging", "state", "logs", "chats", "files", "engine"):
        shutil.rmtree(layout.root / name, ignore_errors=True)
    layout.manifest.unlink(missing_ok=True)
    if delete_model:
        shutil.rmtree(layout.models, ignore_errors=True)
    try:
        layout.root.rmdir()  # only succeeds if empty (e.g. kept model keeps the folder)
    except OSError:
        pass
    return {"removed": removed, "kept": kept, "refused": refused, "chats_saved": saved}


# ---------------------------------------------------------------- engine abstraction

@dataclass
class EngineStatus:
    state: str = "asleep"  # asleep | waking | ready | paused | error
    model: str | None = None
    since: str | None = None
    in_flight: int = 0
    idle_seconds: float | None = None
    detail: str | None = None


class Engine(Protocol):
    """The local assistant. ``FixtureEngine`` and ``GatewayEngine`` both satisfy it."""

    def status(self) -> EngineStatus: ...
    def wake(self) -> None: ...
    def stream_chat(self, messages: list[dict[str, str]], *, max_tokens: int,
                    cancel: threading.Event) -> Iterator[tuple[str, dict[str, Any]]]: ...
    def unload(self) -> bool: ...
    def shutdown(self) -> None: ...
    def listeners(self) -> list[str]: ...


def parse_sse(lines: Iterable[bytes]) -> Iterator[tuple[str, dict[str, Any] | str]]:
    """OpenAI-style server-sent events -> ('data', obj) | ('done', '')."""
    for raw in lines:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if body == "[DONE]":
            yield "done", ""
            return
        try:
            yield "data", json.loads(body)
        except ValueError:
            continue


GATEWAY_ERRORS = {"admission_deferred": "wake", "slot_busy": "retry", "busy": "retry", "backend_failed": "retry",
                  "stop_unconfirmed": "fix", "startup_cancelled": "retry", "too_large": "none",
                  "backend_connection": "retry", "unauthorized": "none"}


class GatewayClient:
    """Talks to a loopback gateway with the administrator key, which never leaves this process."""

    def __init__(self, port: int, key: str, model: str, timeout: float = 600.0):
        self.port, self._key, self.model, self.timeout = port, key, model, timeout

    def _request(self, method: str, path: str, body: bytes | None = None) -> http.client.HTTPResponse:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
        except (OSError, http.client.HTTPException) as error:
            conn.close()
            raise EngineError("backend_connection", str(error)) from error
        response._home_conn = conn  # type: ignore[attr-defined]  # keep the connection alive with the response
        return response

    def admin_status(self) -> dict[str, Any]:
        response = self._request("GET", "/admin/status")
        try:
            return json.loads(response.read() or b"{}")
        finally:
            response._home_conn.close()  # type: ignore[attr-defined]

    def unload(self) -> bool:
        response = self._request("POST", "/admin/unload", b"{}")
        try:
            data = json.loads(response.read() or b"{}")
            if response.status != 200:
                code = (data.get("error") or {}).get("type", "stop_unconfirmed")
                raise EngineError(code, "couldn't confirm the assistant stopped", "fix")
            return bool(data.get("unloaded"))
        finally:
            response._home_conn.close()  # type: ignore[attr-defined]

    @staticmethod
    def _raise_for_status(response: Any) -> None:
        if response.status == 200:
            return
        try:
            error = json.loads(response.read() or b"{}").get("error", {})
        except ValueError:
            error = {}
        code = error.get("type") or "backend_connection"
        raise EngineError(code, error.get("message", ""), GATEWAY_ERRORS.get(code, "retry"))

    @staticmethod
    def _pump_tokens(response: Any, cancel: threading.Event) -> Generator[tuple[str, dict[str, Any]], None, dict[str, Any] | None]:
        """Yield token events; return the final usage, or ``None`` when the person cancelled."""
        usage: dict[str, Any] = {}
        for kind, item in parse_sse(response):
            if cancel.is_set():
                return None
            if kind == "done" or not isinstance(item, dict):
                break
            for choice in item.get("choices") or []:
                text = (choice.get("delta") or {}).get("content")
                if text:
                    yield "token", {"text": text}
            if item.get("usage"):
                usage = item["usage"]
                if item.get("timings"):
                    usage = {**usage, "timings": item["timings"]}
        return usage

    def stream_chat(self, messages: list[dict[str, str]], *, max_tokens: int,
                    cancel: threading.Event) -> Iterator[tuple[str, dict[str, Any]]]:
        payload = json.dumps({"model": self.model, "messages": messages, "stream": True, "max_tokens": max_tokens,
                              "stream_options": {"include_usage": True}}).encode()
        started = time.monotonic()
        response = self._request("POST", "/v1/chat/completions", payload)
        try:
            self._raise_for_status(response)
            yield "status", {"phase": "thinking"}
            usage = yield from self._pump_tokens(response, cancel)
            if usage is None:
                return
            yield "usage", {"prompt_tokens": usage.get("prompt_tokens"),
                            "completion_tokens": usage.get("completion_tokens"),
                            "seconds": round(time.monotonic() - started, 2)}
        finally:
            response._home_conn.close()  # type: ignore[attr-defined]


class GatewayEngine:
    """Real engine: runs the existing provider Gateway/Manager in this process on a private loopback port.

    The gateway reads its configuration from Home's own folder, so nothing in the shared
    ``~/.long-haul`` or T3 settings is read or written. The administrator key is generated per run.
    """

    def __init__(self, layout: HomeLayout, provider_config: dict[str, Any], model_id: str, *, slot: Any = None):
        self.layout, self.model_id = layout, model_id
        self._raw, self._slot = provider_config, slot
        self._gateway: Any = None
        self._manager: Any = None
        self._client: GatewayClient | None = None
        self._lock = threading.Lock()
        self._waking = False

    def _start(self) -> GatewayClient:
        with self._lock:
            if self._client is not None:
                return self._client
            import secrets

            from ..provider.config import ProviderConfig
            from ..provider.gateway import Gateway, Manager, Telemetry
            from ..provider.layout import Layout

            self.layout.engine.mkdir(parents=True, exist_ok=True)
            config = ProviderConfig.model_validate(self._raw)
            layout = Layout(self.layout.engine)
            layout.ensure()
            self._manager = Manager(config, layout, telemetry=Telemetry(layout.logs / "requests.jsonl"),
                                    slot=self._slot)
            key = secrets.token_urlsafe(32)
            self._gateway = Gateway(config, self._manager, key)
            threading.Thread(target=self._gateway.serve_forever, name="home-gateway", daemon=True).start()
            threading.Thread(target=self._housekeeping, name="home-housekeeping", daemon=True).start()
            self._client = GatewayClient(config.port, key, self.model_id)
            return self._client

    def _housekeeping(self) -> None:
        while self._manager is not None and not self._manager._closed:
            time.sleep(5)
            try:
                self._manager.maintain()
            except Exception:  # housekeeping must keep running
                log.debug("housekeeping pass failed", exc_info=True)

    def status(self) -> EngineStatus:
        if self._client is None:
            return EngineStatus("asleep", self.model_id)
        backend = (self._manager.status() or {}).get("backend")
        if backend is None:
            return EngineStatus("waking" if self._waking else "asleep", self.model_id)
        state = {"ready": "ready", "starting": "waking", "cancelling": "waking", "draining": "ready",
                 "stopping": "asleep"}.get(backend.get("state"), "error")
        return EngineStatus(state, self.model_id, backend.get("since"), backend.get("in_flight", 0),
                            backend.get("idle_seconds"), backend.get("state") if state == "error" else None)

    def wake(self) -> None:
        client = self._start()
        self._waking = True

        def warm() -> None:
            try:
                for _ in client.stream_chat([{"role": "user", "content": "Hi"}], max_tokens=1, cancel=threading.Event()):
                    pass
            except EngineError:
                pass
            finally:
                self._waking = False

        threading.Thread(target=warm, name="home-wake", daemon=True).start()

    def stream_chat(self, messages: list[dict[str, str]], *, max_tokens: int,
                    cancel: threading.Event) -> Iterator[tuple[str, dict[str, Any]]]:
        yield from self._start().stream_chat(messages, max_tokens=max_tokens, cancel=cancel)

    def unload(self) -> bool:
        if self._manager is None:
            return False
        from ..provider.backends import BackendFailed

        try:
            return bool(self._manager.unload("paused by you"))
        except (BackendFailed, OSError, subprocess.SubprocessError) as error:
            raise EngineError("stop_unconfirmed", str(error), "fix") from error

    def shutdown(self) -> None:
        if self._gateway is not None:
            self._gateway.stop()
            self._gateway.server_close()
            self._gateway = self._manager = self._client = None

    def listeners(self) -> list[str]:
        return ["127.0.0.1"] if self._gateway is not None else []


class ProviderOptions(TypedDict):
    """Placement and gateway settings for :func:`build_provider_config`."""

    profile: str
    context: int
    port: int
    devices: NotRequired[str | None]
    idle_seconds: NotRequired[int]
    startup_seconds: NotRequired[float]


def build_provider_config(layout: HomeLayout, *, model_id: str, label: str, server: Path, model: Path,
                          **options: Unpack[ProviderOptions]) -> dict[str, Any]:
    """Provider configuration for Home's single model: loopback port, 5-minute idle unload, admission by pause flag."""
    import sys

    profile, context, port = options["profile"], options["context"], options["port"]
    devices = options.get("devices")
    idle_seconds = options.get("idle_seconds", 300)
    startup_seconds = options.get("startup_seconds", 120.0)
    return {
        "schema_version": 1, "instance_id": "long_haul_home", "provider_id": "long-haul-home",
        "display_name": "Long Haul Home", "port": port, "idle_seconds": idle_seconds, "default_model": model_id,
        "models": [{"id": model_id, "label": label, "context": context, "max_output": min(2048, context // 2),
                    "startup_seconds": startup_seconds,
                    "backend": {"kind": "llama-server", "server": str(server), "model": str(model),
                                "profile": profile, **({"devices": devices} if devices else {})}}],
        "admission": {"command": [sys.executable, "-m", "long_haul.home", "admit", "--root", str(layout.root)],
                      "recheck_seconds": 5, "timeout_seconds": 20},
    }


def admission_exit_code(layout: HomeLayout) -> tuple[int, dict[str, Any]]:
    """The admission hook the gateway asks before (re)loading: exit 3 while the person has paused."""
    if layout.paused_flag.exists():
        return 3, {"admitted": False, "reason": PAUSE_REASON}
    return 0, {"admitted": True, "reason": "admitted"}


# ---------------------------------------------------------------- pause / wake / slot

class HomeLifecycle:
    """Pause, resume and wake, plus exclusive use of the shared model slot while the assistant is loaded."""

    def __init__(self, layout: HomeLayout, engine: Engine, *, slot: Any = None,
                 gpu_memory_gb: Callable[[], float | None] = lambda: None):
        self.layout, self.engine, self.slot, self._memory = layout, engine, slot, gpu_memory_gb
        self._lock = threading.Lock()

    @property
    def paused(self) -> bool:
        return self.layout.paused_flag.exists()

    def _claim_slot(self) -> None:
        if self.slot is not None and not self.slot.try_acquire():
            raise EngineError("slot_busy", "another Long Haul task holds the graphics card", "retry")

    def _release_slot(self) -> None:
        if self.slot is not None:
            self.slot.release()

    def ready_to_chat(self) -> None:
        """Gate before any chat or wake. Local refusal while paused: cached 'admitted' answers cannot reload."""
        if self.paused:
            raise EngineError("admission_deferred", PAUSE_REASON, "wake")
        self._claim_slot()

    def wake(self) -> None:
        if self.paused:
            raise EngineError("admission_deferred", PAUSE_REASON, "wake")
        self._claim_slot()
        try:
            self.engine.wake()
        except EngineError:
            self._release_slot()
            raise
        except Exception as error:
            self._release_slot()
            raise EngineError("backend_failed", type(error).__name__, "retry") from error

    def resume(self) -> dict[str, Any]:
        self.layout.paused_flag.unlink(missing_ok=True)
        return {"paused": False}

    def pause(self) -> dict[str, Any]:
        """Stop admitting, unload the model, and prove the memory came back."""
        with self._lock:
            before = self._memory()
            self.layout.state.mkdir(parents=True, exist_ok=True)
            self.layout.paused_flag.write_text(datetime.now(UTC).isoformat(), encoding="utf-8")
            try:
                self.engine.unload()
            except EngineError:
                raise
            except Exception as error:
                raise EngineError("stop_unconfirmed", type(error).__name__, "fix") from error
            self._release_slot()
            return {"paused": True, "vram_before_gb": before, "vram_after_gb": self._memory()}

    def quit(self) -> None:
        try:
            self.engine.unload()
        finally:
            self.engine.shutdown()
            self._release_slot()


# ---------------------------------------------------------------- trust: listeners, connections, offline probe

LOOPBACK = ("127.", "::1", "localhost")


def is_loopback(address: str) -> bool:
    return address.startswith(LOOPBACK) or address.strip("[]").startswith("::1")


class EgressLedger:
    """Code-level count of bytes Long Haul sent out. Only the downloader may open external sockets."""

    def __init__(self) -> None:
        self.bytes_sent_external = 0
        self.bytes_received_download = 0

    def record_download(self, received: int) -> None:
        self.bytes_received_download += received


def netstat_connections(pids: set[int]) -> list[dict[str, Any]]:
    """Point-in-time TCP connections owned by `pids` (Windows `netstat -ano`)."""
    try:
        out = subprocess.check_output(["netstat", "-ano", "-p", "tcp"], text=True, timeout=10,
                                      stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "TCP" and parts[-1].isdigit() and int(parts[-1]) in pids \
                and parts[3] in ("ESTABLISHED", "SYN_SENT"):
            found.append({"pid": int(parts[-1]), "local": parts[1], "remote": parts[2]})
    return found


class TrustMonitor:
    """Builds the live 'works offline' badge from checks, never from a constant."""

    def __init__(self, *, connections: Callable[[], list[dict[str, Any]]], listeners: Callable[[], list[str]],
                 download_active: Callable[[], bool], ledger: EgressLedger | None = None):
        self._connections, self._listeners, self._download_active = connections, listeners, download_active
        self.ledger = ledger or EgressLedger()

    def snapshot(self) -> dict[str, Any]:
        connections = self._connections()
        external = [c for c in connections if not is_loopback(str(c.get("remote", "")).rsplit(":", 1)[0])]
        listening = self._listeners()
        exposed = [a for a in listening if not is_loopback(a)]
        downloading = self._download_active()
        if external or exposed:
            verdict = "attention"
        elif downloading:
            verdict = "setup"
        else:
            verdict = "private"
        return {"listening": "127.0.0.1" if not exposed else exposed[0], "engine_connections": connections,
                "external_connections": len(external), "bytes_sent_external": self.ledger.bytes_sent_external,
                "download_active": downloading, "verdict": verdict,
                "checked_at": datetime.now(UTC).isoformat(timespec="seconds")}


def probe_online(timeout: float = 1.5, targets: tuple[tuple[str, int], ...] = (("1.1.1.1", 443), ("8.8.8.8", 53)),
                 dns_name: str = "example.com") -> dict[str, Any]:
    """True internet reachability by connecting, not `navigator.onLine`. Connect-only: no payload is sent."""
    checked, online = [], False
    for host, port in targets:
        checked.append(f"{host}:{port}")
        try:
            with socket.create_connection((host, port), timeout=timeout):
                online = True
        except OSError:
            pass
    checked.append("dns")
    result: list[bool] = []

    def lookup() -> None:
        try:
            socket.getaddrinfo(dns_name, 443)
            result.append(True)
        except OSError:
            pass

    worker = threading.Thread(target=lookup, name="home-dns-probe", daemon=True)
    worker.start()
    worker.join(timeout)  # getaddrinfo ignores socket timeouts, so bound it with the thread join
    online = online or bool(result)
    return {"online": online, "checked": checked}
