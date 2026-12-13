"""Loopback OpenAI-compatible gateway in front of the provider's model servers.

Pi sends every request here with the model id the user picked in T3. The gateway starts that
model's server on first use (when the admission policy allows it), switches servers when another
model is requested, unloads after `idle_seconds` or when the policy defers local inference, and
records a size and timing line per request. Only one model server runs at a time: the GPUs hold one
model, and the slot lock is shared with `long-haul local`.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import os
import secrets
import socket
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from typing import Any
from urllib.parse import urlsplit

from . import backends
from .admission import AdmissionCache, Decision
from .config import ModelEntry, ProviderConfig
from .harness import SYSTEM_ROLES, shape
from .layout import Layout

SERVICE = "long-haul-provider"
MAX_BODY = 32 * 1024 * 1024
_log = logging.getLogger("long_haul.provider")


def _iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, UTC).isoformat(timespec="seconds")


class ProviderUnavailable(Exception):
    def __init__(self, status: int, message: str, kind: str):
        super().__init__(message)
        self.status, self.message, self.kind = status, message, kind


class Telemetry:
    """One JSON line per request and lifecycle event, for status and for benchmarking the T3 form."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=True, default=str) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > 64 * 1024 * 1024:
                self.path.replace(self.path.with_suffix(self.path.suffix + ".1"))
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(line)


@dataclass
class _Startup:
    model_id: str
    generation: int
    cancelled: threading.Event = field(default_factory=threading.Event)
    backend: backends.BackendProcess | None = None

    def check(self) -> None:
        if self.cancelled.is_set():
            raise ProviderUnavailable(503, f"{self.model_id} startup cancelled", "startup_cancelled")


class Manager:
    """Owns the single running model server."""

    def __init__(self, config: ProviderConfig, layout: Layout, *, telemetry: Telemetry,
                 slot: backends.SlotLock | None = None, idle_seconds: float | None = None,
                 wait_seconds: float = 900):
        self.config = config
        self.layout = layout
        self.telemetry = telemetry
        self.idle_seconds = config.idle_seconds if idle_seconds is None else idle_seconds
        self.wait_seconds = wait_seconds
        self.admission = AdmissionCache(config.admission)
        self._unanswered_since: float | None = None
        self._slot = slot or backends.SlotLock()
        self._cond = threading.Condition()
        self._active: backends.BackendProcess | None = None
        self._generation = 0
        self._starting: _Startup | None = None
        self._waiting: deque[object] = deque()
        self._checking = False
        self._draining: tuple[str, float] | None = None
        self._stopping: backends.BackendProcess | None = None
        self._unconfirmed: backends.BackendProcess | None = None
        self._in_flight = 0
        self._last_used = time.monotonic()
        self._closed = False
        self._events: deque[dict[str, Any]] = deque(maxlen=50)
        self._job = None
        if os.name == "nt":
            from ..windows_bounded_process import _create_job

            self._job = _create_job()  # closing it (or the gateway dying) ends every model server

    # -- events -------------------------------------------------------------------------------
    def _event(self, kind: str, **fields: Any) -> None:
        record = {"ts": _iso(), "event": kind, **fields}
        self._events.append(record)
        self.telemetry.write(record)
        _log.info("%s %s", kind, fields)

    # -- request path -------------------------------------------------------------------------
    def acquire(self, model_id: str, *, timings: dict | None = None) -> backends.BackendProcess:
        """Return the running server for `model_id`, starting or switching to it first.

        A variant is answered by its base model's server, so moving between them never restarts it.
        """
        entry = self.config.serving(model_id)
        if entry is None:
            raise ProviderUnavailable(404, f"unknown model {model_id!r}", "model_not_found")
        model_id = entry.id
        ready, previous, startup = self._claim(model_id, timings)
        if ready is not None:
            return ready
        try:
            return self._start_claimed(entry, previous, startup)
        except ProviderUnavailable:
            raise
        except BaseException as error:
            raise ProviderUnavailable(502, f"{model_id} could not start: {error}", "backend_failed") from error
        finally:
            with self._cond:
                if self._starting is startup:
                    self._starting = None
                    self._cond.notify_all()

    def _claim(self, model_id: str, timings: dict | None):
        """FIFO start admission keeps a waiting switch ahead of later warm arrivals."""
        started = time.monotonic()
        ticket = object()
        with self._cond:
            self._waiting.append(ticket)
            try:
                while True:
                    if self._closed:
                        raise ProviderUnavailable(503, "the Long Haul provider is shutting down", "shutting_down")
                    if self._unconfirmed is not None:
                        raise ProviderUnavailable(503, "previous server still owns the model slot. Retry unload.",
                                                  "slot_busy")
                    if self._draining is not None:
                        raise self._deferred(self._draining[0])
                    if self._waiting[0] is ticket and not (self._starting or self._checking or self._stopping):
                        active = self._active
                        if active is not None and active.alive() and active.model_id == model_id:
                            self._checking = True
                            break
                        if not self._in_flight:
                            self._active = None
                            self._generation += 1
                            self._starting = _Startup(model_id, self._generation)
                            return None, active, self._starting
                    self._wait_turn(started + self.wait_seconds)
            finally:
                self._waiting.remove(ticket)
                if timings is not None:
                    timings["queue_s"] = round(time.monotonic() - started, 3)
                self._cond.notify_all()
        self._check_loaded(active, claim=True)
        return active, None, None

    @staticmethod
    def _deferred(reason: str) -> ProviderUnavailable:
        return ProviderUnavailable(503, f"local inference is deferred: {reason}", "admission_deferred")

    def _check_loaded(self, active: backends.BackendProcess, *, claim: bool) -> None:
        """One caller reserved the refresh. Never wait for the hook under the request lock."""
        try:
            decision = self.admission.get()
            with self._cond:
                if self._closed or self._active is not active or not active.alive():
                    if claim:
                        raise ProviderUnavailable(503, "model server no longer active", "backend_unavailable")
                    return
                reason = self._admission_reason(decision)
                if reason:
                    self._draining = (reason, time.monotonic())
                if claim:
                    if not decision.admitted:
                        raise self._deferred(decision.reason)
                    self._in_flight += 1
                    self._last_used = time.monotonic()
        finally:
            with self._cond:
                self._checking = False
                self._cond.notify_all()
            self._drain_if_unused()

    def _wait_turn(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            owner = self._starting or self._active or self._stopping
            busy = owner.model_id if owner else "another request"
            raise ProviderUnavailable(503, f"{busy} is busy; retry when it finishes", "busy")
        self._cond.wait(timeout=min(remaining, 1.0))

    def _start_claimed(self, entry: ModelEntry, previous: backends.BackendProcess | None,
                       startup: _Startup) -> backends.BackendProcess:
        if previous is not None:
            self._stop(previous, "switch")
        startup.check()
        decision = self.admission.get(max_age=15)
        startup.check()
        if not decision.admitted:
            raise self._deferred(decision.reason)
        # SlotLock.try_acquire is reentrant. An unconfirmed stop can leave our
        # own handle locked while the previous process still occupies the GPU.
        if self._slot.held:
            raise ProviderUnavailable(503, "previous server has not released the model slot", "slot_busy")
        if not self._slot.try_acquire():
            raise ProviderUnavailable(503, "another Long Haul local model session owns this workstation's model slot",
                                      "slot_busy")
        try:
            backend = self._launch(entry, startup)
            startup.check()
            # Loading can outlast a positive answer, especially on a cold host.
            if self.config.admission is not None:
                decision = self.admission.get()
                if not decision.admitted:
                    raise self._deferred(decision.reason)
            return self._complete_claim(startup, backend)
        except BaseException as error:
            # No other start can run until this claim finishes. Once we have a
            # process only a confirmed stop can release the workstation slot.
            if startup.backend is None:
                self._slot.release()
            else:
                reason = "startup cancelled" if startup.cancelled.is_set() else "startup failed"
                self._stop(startup.backend, reason)
                self._event("backend_failed", model=entry.id, generation=startup.generation,
                            code=startup.backend.process.returncode, reason=reason)
            if startup.cancelled.is_set():
                raise ProviderUnavailable(503, f"{entry.id} startup cancelled", "startup_cancelled") from error
            raise

    def _complete_claim(self, startup: _Startup, backend: backends.BackendProcess) -> backends.BackendProcess:
        with self._cond:
            startup.check()
            if self._closed:
                raise ProviderUnavailable(503, "the Long Haul provider is shutting down", "shutting_down")
            if self._starting is not startup or not backend.alive():
                raise ProviderUnavailable(503, "model server no longer active", "backend_unavailable")
            self._event("backend_ready", model=backend.model_id, generation=startup.generation,
                        pid=backend.process.pid, ready_seconds=backend.ready_seconds,
                        checked_fields=backend.checked_fields)
            self._starting = None
            self._active = backend
            self._unanswered_since = None
            self._in_flight += 1
            self._last_used = time.monotonic()
            self._cond.notify_all()
            return backend

    def release(self) -> None:
        with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._last_used = time.monotonic()
            self._cond.notify_all()
        self._drain_if_unused()

    def _launch(self, entry: ModelEntry, startup: _Startup) -> backends.BackendProcess:
        port = backends.free_port()
        api_key = secrets.token_urlsafe(32)
        key_file = self.layout.state / "backend.key"
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(api_key + "\n", encoding="ascii")
        launch = backends.launch_spec(entry, port, key_file, api_key)
        devices = backends.require_cuda(entry, launch)  # never let a CUDA profile run on the CPU
        with self._cond:
            startup.check()
            backend = backends.start(entry.id, launch, port, api_key, self.layout.logs / f"backend-{entry.id}.log")
            startup.backend = backend
            backend.generation = startup.generation
            backends.attach_job(backend, self._job)
        self._event("backend_starting", model=entry.id, generation=backend.generation, pid=backend.process.pid,
                    port=port, cuda_devices=devices)
        backends.wait_ready(backend, entry, startup.cancelled)
        return backend

    def _stop(self, backend: backends.BackendProcess, reason: str, *, drain_s: float = 0) -> None:
        try:
            backends.stop(backend)
            if backend.alive():
                raise backends.BackendFailed("model server stop unconfirmed")
        except BaseException:
            with self._cond:
                self._unconfirmed = backend
            self._event("backend_stop_unconfirmed", model=backend.model_id, generation=backend.generation,
                        pid=backend.process.pid, reason=reason)
            raise
        with self._cond:
            if self._unconfirmed is backend:
                self._unconfirmed = None
        self._slot.release()
        self._event("backend_stopped", model=backend.model_id, generation=backend.generation,
                    reason=reason, drain_s=round(drain_s, 3),
                    uptime_seconds=round(time.monotonic() - backend.started, 1))

    # -- housekeeping -------------------------------------------------------------------------
    def _drain_if_unused(self) -> None:
        with self._cond:
            if self._draining is None or self._in_flight or self._checking or self._active is None:
                return
            reason, since = self._draining
            self._draining = None
            self._stopping = self._active
            active, self._active = self._active, None
        self._finish_stop(active, reason, drain_s=time.monotonic() - since)

    def _finish_stop(self, active: backends.BackendProcess, reason: str, *, drain_s: float = 0) -> None:
        """Hold off replacement until this server has released the shared model slot."""
        try:
            self._stop(active, reason, drain_s=drain_s)
        finally:
            with self._cond:
                self._stopping = None
                self._cond.notify_all()

    def maintain(self) -> None:
        """Refresh admission even under overlapping requests. Never interrupt active generation."""
        with self._cond:
            active = self._active
            if active is None or self._checking or self._draining is not None:
                return
            idle = time.monotonic() - self._last_used
            if not active.alive():
                self._draining = ("backend exited", time.monotonic())
            elif not self._in_flight and idle >= self.idle_seconds:
                self._draining = (f"idle for {idle:.0f} s", time.monotonic())
            elif self.config.admission is not None:
                self._checking = True
            else:
                return
            check = self._checking
        if check:
            self._check_loaded(active, claim=False)
        else:
            self._drain_if_unused()

    def _admission_reason(self, decision: Decision) -> str | None:
        """Why the policy wants the loaded model gone, or None to keep it.

        An answered no unloads at once. A policy that fails to answer keeps the model for the hook's
        `unanswered_grace_seconds`, so one slow check on a busy host does not cost a reload.
        """
        if decision.admitted or decision.answered:
            self._unanswered_since = None
            return None if decision.admitted else f"admission: {decision.reason}"
        now = time.monotonic()
        if self._unanswered_since is None:
            self._unanswered_since = now
            self._event("admission_unanswered", reason=decision.reason)
        waited = now - self._unanswered_since
        if waited >= self.config.admission.unanswered_grace_seconds:
            return f"admission: no answer for {waited:.0f} s: {decision.reason}"
        return None

    def unload(self, reason: str) -> bool:
        """Cancel a pending start, stop a running model, or retry unconfirmed cleanup."""
        with self._cond:
            startup = self._starting
            if startup is not None:
                if startup.cancelled.is_set():
                    return False
                startup.cancelled.set()
                # The startup owner performs cleanup, even if it has yet to
                # publish a process. A late health response cannot undo this.
                if not self._cond.wait_for(lambda: self._starting is not startup, timeout=28):
                    raise backends.BackendFailed("startup cancellation pending. Check provider status.")
                if self._unconfirmed is not None:
                    raise backends.BackendFailed("model server stop unconfirmed. Retry unload.")
                return True
            if self._stopping is not None:
                return False
            active = self._unconfirmed or self._active
            if active is None:
                return False
            self._active = None
            self._draining = None
            self._stopping = active
        self._finish_stop(active, reason)
        return True

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        try:
            self.unload("gateway shutdown")
        except (backends.BackendFailed, OSError, subprocess.SubprocessError):
            _log.exception("shutdown could not confirm server exit")
        finally:
            with self._cond:
                if self._job is not None:
                    kernel, handle = self._job
                    kernel.CloseHandle(handle)
                    self._job = None

    def status(self) -> dict[str, Any]:
        with self._cond:
            active, starting, in_flight, last_used = self._active, self._starting, self._in_flight, self._last_used
            draining = self._draining is not None
            stopping, unconfirmed = self._stopping, self._unconfirmed
        backend = None
        retiring = stopping or unconfirmed
        if retiring is not None:
            backend = {"model": retiring.model_id, "generation": retiring.generation, "pid": retiring.process.pid,
                       "state": "stopping" if stopping else "stop_unconfirmed"}
        elif starting is not None:
            backend = {"model": starting.model_id, "generation": starting.generation,
                       "state": "cancelling" if starting.cancelled.is_set() else "starting"}
            if starting.backend:
                backend["pid"] = starting.backend.process.pid
        elif active is not None:
            state = "draining" if draining else ("ready" if active.alive() else "exited")
            backend = {"model": active.model_id, "state": state, "generation": active.generation,
                       "checked_fields": list(active.checked_fields),
                       "pid": active.process.pid, "port": active.port, "since": _iso(active.started_wall),
                       "ready_seconds": active.ready_seconds, "in_flight": in_flight,
                       "idle_seconds": round(time.monotonic() - last_used, 1)}
        decision = self.admission.last
        return {
            "backend": backend,
            "slot_held": self._slot.held,
            "admission": None if decision is None else {"admitted": decision.admitted, "reason": decision.reason,
                                                        "checked": _iso(decision.checked)},
            "events": list(self._events)[-20:],
        }


def _system_texts(payload: dict[str, Any]) -> list[Any]:
    """The contents of a request's system and developer messages."""
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    return [m.get("content") for m in messages if isinstance(m, dict) and m.get("role") in SYSTEM_ROLES]


def summarize(payload: dict[str, Any]) -> dict[str, Any]:
    """Sizes of what a request carries, without its content."""
    chars: dict[str, int] = {}
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    for message in messages:
        if isinstance(message, dict):
            role = str(message.get("role", "?"))
            chars[role] = chars.get(role, 0) + len(json.dumps(message.get("content"), ensure_ascii=False))
    tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
    names = [str((tool.get("function") or {}).get("name", "?")) for tool in tools if isinstance(tool, dict)]
    return {
        "stream": bool(payload.get("stream")),
        "messages": len(messages),
        "chars": chars,
        "tools": len(tools),
        "tools_chars": len(json.dumps(tools, ensure_ascii=False)) if tools else 0,
        "tool_names": names[:200],
        "max_tokens": payload.get("max_tokens") or payload.get("max_completion_tokens"),
    }


def usage_from(tail: bytes, stream: bool) -> dict[str, Any]:
    """Pull `usage` and llama.cpp `timings` from the end of a response, when present."""
    text = tail.decode("utf-8", errors="replace")
    candidates = []
    if stream:
        candidates = [line[5:].strip() for line in reversed(text.splitlines()) if line.startswith("data:")]
    else:
        candidates = [text]
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict) and ("usage" in value or "timings" in value):
            found: dict[str, Any] = {}
            if isinstance(value.get("usage"), dict):
                found["usage"] = value["usage"]
            if isinstance(value.get("timings"), dict):
                found["timings"] = {key: value["timings"][key] for key in
                                    ("prompt_n", "prompt_ms", "predicted_n", "predicted_ms", "prompt_per_second",
                                     "predicted_per_second", "cache_n") if key in value["timings"]}
            return found
    return {}


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # never share the port with a second gateway

    def __init__(self, config: ProviderConfig, manager: Manager, api_key: str):
        self.config = config
        self.manager = manager
        self.api_key = api_key
        self.started = time.time()
        super().__init__(("127.0.0.1", config.port), _Handler)

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def status(self) -> dict[str, Any]:
        return {"service": SERVICE, "pid": os.getpid(), "port": self.config.port, "started": _iso(self.started),
                "default_model": self.config.default_model, "models": [entry.id for entry in self.config.models],
                **self.manager.status()}

    def stop(self) -> None:
        self.manager.close()
        self.shutdown()


class _Handler(BaseHTTPRequestHandler):
    server: Gateway
    protocol_version = "HTTP/1.0"
    server_version = "LongHaulProvider/1"

    def log_message(self, format, *args):
        _log.debug("%s %s", self.address_string(), format % args)

    def _json(self, status: int, value: Any) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str, kind: str) -> None:
        self._json(status, {"error": {"message": message, "type": kind, "code": kind}})

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header.startswith("Bearer ") else self.headers.get("x-api-key", "")
        return hmac.compare_digest(token.encode(), self.server.api_key.encode())

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._json(200, {"ok": True, "service": SERVICE, "pid": os.getpid()})
        if not self._authorized():
            return self._error(401, "missing or invalid API key", "unauthorized")
        if path in ("/v1/models", "/models"):
            data = [{"id": entry.id, "object": "model", "owned_by": "long-haul", "name": entry.label,
                     "context_length": entry.context} for entry in self.server.config.models]
            return self._json(200, {"object": "list", "data": data})
        if path == "/admin/status":
            return self._json(200, self.server.status())
        return self._error(404, "not found", "not_found")

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self._authorized():
            return self._error(401, "missing or invalid API key", "unauthorized")
        if path == "/admin/shutdown":
            self._json(202, {"stopping": True})
            threading.Thread(target=self.server.stop, name="provider-shutdown", daemon=True).start()
            return None
        if path == "/admin/unload":
            try:
                unloaded = self.server.manager.unload("operator request")
            except (backends.BackendFailed, OSError, subprocess.SubprocessError):
                _log.exception("operator unload could not confirm server exit")
                return self._error(503, "stop unconfirmed. Check provider status and retry unload.", "stop_unconfirmed")
            return self._json(200, {"unloaded": unloaded})
        if path in ("/v1/chat/completions", "/v1/completions"):
            return self._proxy(path)
        return self._error(404, "not found", "not_found")

    def _read_payload(self) -> tuple[bytes, dict[str, Any]] | None:
        """The request body and its JSON object, or None after answering with the error."""
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            self._error(411, "a Content-Length is required", "length_required")
            return None
        if int(length) > MAX_BODY:
            self._error(413, "request body too large", "too_large")
            return None
        body = self.rfile.read(int(length))
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            self._error(400, "request body is not a JSON object", "invalid_json")
            return None
        return body, payload

    def _shape(self, model_id: str, payload: dict[str, Any], body: bytes, record: dict[str, Any]) -> bytes:
        """Apply the model's harness profile; returns the body to forward and notes the change in `record`."""
        entry = self.server.config.model(model_id)
        if entry is None:
            return body
        shaped, report = shape(payload, entry.harness, context=entry.context, max_output=entry.max_output)
        self._capture(model_id, payload, shaped)
        if not report:
            return body
        record["harness"] = report
        return json.dumps(shaped, ensure_ascii=False).encode()

    def _capture(self, model_id: str, payload: dict[str, Any], shaped: dict[str, Any]) -> None:
        """With `state/capture-prompts` present, keep each distinct system prompt and tool catalog once.

        Only system text and tool schemas are written, never user, assistant or tool messages.
        """
        layout = self.server.manager.layout
        if not (layout.state / "capture-prompts").exists():
            return
        capture = {"model": model_id, "system": _system_texts(payload), "system_forwarded": _system_texts(shaped),
                   "tools": payload.get("tools"), "tools_forwarded": shaped.get("tools")}
        key = hashlib.sha256(json.dumps(capture, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        path = layout.logs / "captures" / f"{model_id}-{key}.json"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"ts": _iso(), **capture}, indent=1, ensure_ascii=False), encoding="utf-8")

    def _proxy(self, path: str) -> None:
        read = self._read_payload()
        if read is None:
            return None
        body, payload = read
        manager = self.server.manager
        model_id = str(payload.get("model") or self.server.config.default_model)
        record: dict[str, Any] = {"ts": _iso(), "event": "request", "path": path, "model": model_id,
                                  **summarize(payload)}
        body = self._shape(model_id, payload, body, record)
        started = time.monotonic()
        try:
            backend = manager.acquire(model_id, timings=record)
        except ProviderUnavailable as unavailable:
            record.update(status=unavailable.status, error=unavailable.kind, message=unavailable.message,
                          duration_s=round(time.monotonic() - started, 3))
            manager.telemetry.write(record)
            return self._error(unavailable.status, unavailable.message, unavailable.kind)
        acquired = time.monotonic()
        record["acquire_s"] = round(acquired - started, 3)
        record["cold_start"] = backend.started >= started
        record["generation"] = backend.generation
        if backend.model_id != model_id:
            record["served_by"] = backend.model_id
        try:
            record.update(self._forward(backend, path, body, started, record["stream"]))
        finally:
            record["backend_s"] = round(time.monotonic() - acquired, 3)
            manager.release()
            record["duration_s"] = round(time.monotonic() - started, 3)
            manager.telemetry.write(record)
        return None

    def _forward(self, backend: backends.BackendProcess, path: str, body: bytes, started: float,
                 stream: bool) -> dict[str, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", backend.port, timeout=3600)
        relayed = False
        try:
            connection.request("POST", path, body=body, headers={
                "Content-Type": "application/json", "Accept": self.headers.get("Accept", "*/*"),
                "Authorization": f"Bearer {backend.api_key}"})
            response = connection.getresponse()
            self._relay_headers(response)
            relayed = True
            first, total, tail = self._relay_body(response, started)
            return {"status": response.status, "ttfb_s": first, "response_bytes": total, **usage_from(tail, stream)}
        except (OSError, http.client.HTTPException) as error:
            if not relayed:
                self._error(502, f"{backend.model_id} connection failed: {error}", "backend_connection")
            return {"status": 502, "error": "backend_connection", "message": str(error)}
        finally:
            connection.close()

    def _relay_headers(self, response: http.client.HTTPResponse) -> None:
        self.send_response(response.status)
        content_type = response.getheader("Content-Type")
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def _relay_body(self, response: http.client.HTTPResponse, started: float) -> tuple[float | None, int, bytes]:
        """Stream the body through as it arrives; keep its end for usage and timing fields."""
        tail, first, total = bytearray(), None, 0
        while chunk := response.read1(65536):
            if first is None:
                first = round(time.monotonic() - started, 3)
            self.wfile.write(chunk)
            self.wfile.flush()
            total += len(chunk)
            tail += chunk
            if len(tail) > 262_144:
                del tail[:-262_144]
        return first, total, bytes(tail)


def _configure_logging(layout: Layout) -> None:
    layout.logs.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(layout.logs / "gateway.log", maxBytes=8 * 1024 * 1024, backupCount=2,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger("long_haul.provider")
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


def serve(layout: Layout) -> int:
    """Run the gateway until `/admin/shutdown` (used by `long-haul provider off`)."""
    from .config import ProviderConfig

    _configure_logging(layout)
    config = ProviderConfig.model_validate_json(layout.config.read_text(encoding="utf-8"))
    api_key = layout.gateway_key.read_text(encoding="ascii").strip()
    telemetry = Telemetry(layout.logs / "requests.jsonl")
    manager = Manager(config, layout, telemetry=telemetry)
    try:
        server = Gateway(config, manager, api_key)
    except OSError as error:
        _log.error("cannot listen on 127.0.0.1:%s: %s", config.port, error)
        manager.close()
        return 3
    layout.gateway_state.write_text(json.dumps({"pid": os.getpid(), "port": config.port, "started": _iso()}) + "\n",
                                    encoding="utf-8")
    stop = threading.Event()

    def housekeeping():
        while not stop.wait(5):
            try:
                manager.maintain()
            except Exception:  # noqa: BLE001 - housekeeping must keep running; the error is logged
                _log.exception("housekeeping failed")

    threading.Thread(target=housekeeping, name="provider-housekeeping", daemon=True).start()
    _log.info("listening on 127.0.0.1:%s with models %s", config.port, [entry.id for entry in config.models])
    telemetry.write({"ts": _iso(), "event": "gateway_started", "pid": os.getpid(), "port": config.port})
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop.set()
        manager.close()
        server.server_close()
        layout.gateway_state.unlink(missing_ok=True)
        telemetry.write({"ts": _iso(), "event": "gateway_stopped", "pid": os.getpid()})
    return 0
