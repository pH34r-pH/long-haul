"""Optional, scoped OpenAI-compatible access for developer tools.

The gateway's own key also authorises administrator calls (unload, shutdown), so Home never hands it
out. Instead it runs a second loopback listener that accepts a separate *chat-only* key and relays
``/v1/models`` and ``/v1/chat/completions`` to the assistant. Nothing else is reachable with it.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .lifecycle import Engine, EngineError

MAX_BODY = 1024 * 1024
KEY_PREFIX = "lh-chat-"


class ScopedKeys:
    """One chat-only key, stored in Home's own state folder. Rotation invalidates the old key at once."""

    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> str | None:
        try:
            key = json.loads(self.path.read_text(encoding="utf-8")).get("key")
            return key if isinstance(key, str) and key.startswith(KEY_PREFIX) else None
        except (OSError, ValueError):
            return None

    def get_or_create(self) -> str:
        return self._read() or self.rotate()

    def rotate(self) -> str:
        key = KEY_PREFIX + secrets.token_urlsafe(24)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"key": key, "scope": "chat"}), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        return key

    def revoke(self) -> None:
        self.path.unlink(missing_ok=True)

    def authorize(self, token: str) -> bool:
        key = self._read()
        return bool(key) and hmac.compare_digest(token.encode(), key.encode())  # type: ignore[union-attr]

    @staticmethod
    def mask(key: str) -> str:
        return KEY_PREFIX + "•" * 12 + key[-4:]


def _chunk(model: str, delta: dict[str, Any], finish: str | None, created: int) -> bytes:
    body = {"id": "chatcmpl-home", "object": "chat.completion.chunk", "created": created, "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return b"data: " + json.dumps(body).encode() + b"\n\n"


_Gate = Callable[[], None]


class ApiProxy(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, engine: Engine, keys: ScopedKeys, model_id: str, label: str,
                 gate: _Gate | None = None, port: int = 0):
        self.engine, self.keys, self.model_id, self.label = engine, keys, model_id, label
        self.gate = gate or (lambda: None)
        super().__init__(("127.0.0.1", port), _ProxyHandler)

    @property
    def hosts(self) -> frozenset[str]:
        port = self.server_address[1]
        return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})

    def start(self) -> None:
        threading.Thread(target=self.serve_forever, name="home-api", daemon=True).start()


class _ProxyHandler(BaseHTTPRequestHandler):
    server: ApiProxy
    server_version = "LongHaulHomeAPI"

    def log_message(self, *_: object) -> None:  # content-free: no request lines at all
        return

    def _json(self, status: int, value: Any) -> None:
        body = json.dumps(value).encode()
        headers = {"Content-Type": "application/json", "Content-Length": str(len(body)), "Cache-Control": "no-store"}
        self.send_response(status)
        for name, content in headers.items():
            self.send_header(name, content)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, detail: str, code: str) -> None:
        self._json(status, {"error": {"message": detail, "type": code, "code": code}})

    def _authorized(self) -> bool:
        if self.headers.get("Host") not in self.server.hosts:
            self._error(421, "unexpected Host header", "bad_host")
            return False
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        if not token or not self.server.keys.authorize(token):
            self._error(401, "missing or invalid API key", "unauthorized")
            return False
        return True

    def do_GET(self) -> None:
        if not self._authorized():
            return
        if self.path.split("?")[0] in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": [{"id": self.server.model_id, "object": "model",
                                                         "owned_by": "long-haul-home", "name": self.server.label}]})
        else:
            self._error(404, "not found", "not_found")  # no admin surface exists on this listener

    def do_POST(self) -> None:
        if not self._authorized():
            return
        if self.path.split("?")[0] not in ("/v1/chat/completions", "/chat/completions"):
            return self._error(404, "not found", "not_found")
        try:
            length = int(self.headers.get("Content-Length", ""))
            payload = json.loads(self.rfile.read(length)) if 0 < length <= MAX_BODY else None
            messages = [{"role": str(m["role"]), "content": str(m["content"])} for m in payload["messages"]]
        except (ValueError, KeyError, TypeError):
            return self._error(400, "malformed request", "invalid_request")
        stream = bool(payload.get("stream"))
        max_tokens = int(payload.get("max_tokens") or 1024)
        try:
            self.server.gate()
            events = self.server.engine.stream_chat(messages, max_tokens=max_tokens, cancel=threading.Event())
            self._relay(events, stream)
        except EngineError as error:
            status = {"admission_deferred": 503, "slot_busy": 503, "busy": 429, "too_large": 413}.get(error.code, 502)
            self._error(status, error.message, error.code)

    def _relay(self, events: Any, stream: bool) -> None:
        model, created = self.server.model_id, int(time.time())
        if not stream:
            text, usage = [], {}
            for kind, data in events:
                if kind == "token":
                    text.append(data["text"])
                elif kind == "usage":
                    usage = data
            self._json(200, {"id": "chatcmpl-home", "object": "chat.completion", "created": created, "model": model,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(text)},
                                          "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": usage.get("prompt_tokens") or 0,
                                       "completion_tokens": usage.get("completion_tokens") or 0,
                                       "total_tokens": (usage.get("prompt_tokens") or 0)
                                       + (usage.get("completion_tokens") or 0)}})
            return
        self.send_response(200)
        for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store")):
            self.send_header(k, v)
        self.end_headers()
        try:
            for kind, data in events:
                if kind == "token":
                    self.wfile.write(_chunk(model, {"content": data["text"]}, None, created))
                    self.wfile.flush()
            self.wfile.write(_chunk(model, {}, "stop", created) + b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return
