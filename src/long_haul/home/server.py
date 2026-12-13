"""Loopback-only application server for Long Haul Home.

Security model (see tests/test_home_server.py):
  * listens on 127.0.0.1 only; the Host header must name that listener (defeats DNS rebinding);
  * a one-use launcher secret is exchanged for an HttpOnly, SameSite=Strict session cookie;
  * every /api call needs that cookie *and* a CSRF header, and any Origin must be this listener;
  * strict CSP, no remote fonts/scripts/analytics; the gateway administrator key stays in process;
  * logs record method, route template and status only: never ids, queries or content.
"""
from __future__ import annotations

import hmac
import io
import json
import logging
import math
import re
import secrets
import shutil
import threading
import time
import uuid
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.parser import BytesParser
from email.policy import HTTP
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import energy
from . import recommend as rec
from .api_access import ApiProxy, ScopedKeys
from .calibration import load_calibration, run_calibration, save_calibration
from .catalog import Catalog, CatalogModel
from .discovery import HardwareProfile
from .download import (
    CancelToken,
    DownloadCancelled,
    DownloadError,
    DownloadManager,
    Transport,
)
from .energy import PowerSampler
from .lifecycle import (
    EgressLedger,
    Engine,
    EngineError,
    EngineStatus,
    HomeLayout,
    HomeLifecycle,
    TrustMonitor,
    execute_uninstall,
    uninstall_plan,
)

log = logging.getLogger("long_haul.home")
SERVICE = "long-haul-home"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
       "font-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_JSON = 256 * 1024
MAX_MESSAGE_CHARS = 60_000
TYPICAL_REPLY_SECONDS = 15.0
PARTS_FACTOR = 40  # a file up to this many contexts long can be read in parts
SYSTEM_PROMPT = ("You are a friendly, careful assistant running privately on the user's own PC. Be concise and "
                 "plain-spoken. When a file is attached, quote the exact line you are basing each point on. "
                 "Say so when you are unsure; you can make mistakes.")

ERROR_COPY = {
    "admission_deferred": "Paused so your graphics card is free. Wake it up when you're ready.",
    "slot_busy": "Another Long Haul task is using your graphics card. Try again in a minute.",
    "busy": "Still working on your last message.",
    "backend_failed": "Your assistant couldn't start.",
    "stop_unconfirmed": "Couldn't free your graphics card.",
    "startup_cancelled": "The assistant was stopped before it finished starting.",
    "too_large": "That's too long for one message. Try a shorter section.",
    "backend_connection": "Lost the connection to your assistant. Try again.",
    "not_installed": "Your assistant isn't set up yet.",
}
ERROR_ACTION = {"admission_deferred": "wake", "stop_unconfirmed": "fix", "too_large": "none", "not_installed": "none"}
DOWNLOAD_COPY = {
    "disk_low": ("There isn't enough free disk space to download your assistant.", "none"),
    "size_mismatch": ("The file on the server isn't the one we expected, so it wasn't saved.", "retry"),
    "corrupt": ("A downloaded file didn't pass its safety check and was removed. Trying again usually fixes this.", "retry"),
    "interrupted": ("The connection dropped. Your progress is saved, so you can pick up where you left off.", "retry"),
    "unpinned": ("This build doesn't have a verified download yet.", "none"),
    "refused_url": ("Downloads must use a secure connection.", "none"),
}


# ---------------------------------------------------------------- persisted settings

DEFAULT_SETTINGS: dict[str, Any] = {"kwh_rate": energy.DEFAULT_RATE, "currency": "$", "theme": "system",
                                    "idle_minutes": 5, "start_at_signin": False, "save_chats": False,
                                    "subscription": energy.DEFAULT_SUBSCRIPTION, "model_id": None}


def _multipart_fields(content_type: str, raw: bytes) -> dict[str, Any]:
    """Form fields of a multipart upload; the file part becomes ``filename`` and ``data``."""
    message = BytesParser(policy=HTTP).parsebytes(
        b"MIME-Version: 1.0\r\nContent-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + raw)
    fields: dict[str, Any] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name == "file":
            fields["filename"] = part.get_filename() or "file"
            fields["data"] = part.get_payload(decode=True) or b""
        elif name:
            fields[name] = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    return fields


def _rejected_file_reply(name: str, info: dict[str, Any], chat_id: str) -> dict[str, Any]:
    return {"id": None, "name": name, "type": info["type"], "pages": info["pages"],
            "words": info["words"], "fits": info["fits"], "scanned": info["scanned"],
            "unreadable": info["unreadable"], "message": info["message"], "accepted": False,
            "chat_id": chat_id}


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


_NUMERIC_SETTING_RANGES = {"kwh_rate": (0, 10), "subscription": (0, 1000)}
_SETTING_CHECKS: dict[str, Callable[[Any], bool]] = {
    "currency": lambda v: isinstance(v, str) and 1 <= len(v) <= 3,
    "theme": lambda v: v in ("system", "light", "dark"),
    "idle_minutes": lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 120,
    "start_at_signin": lambda v: isinstance(v, bool),
    "save_chats": lambda v: isinstance(v, bool),
}


def _validate_settings(patch: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in patch.items():
        if key in _NUMERIC_SETTING_RANGES and _is_number(value) and _NUMERIC_SETTING_RANGES[key][0] <= value <= _NUMERIC_SETTING_RANGES[key][1]:
            out[key] = float(value)
        elif key in _SETTING_CHECKS and _SETTING_CHECKS[key](value):
            out[key] = value
        else:
            raise ValueError(f"invalid setting: {key}")
    return out


class SettingsStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def get(self) -> dict[str, Any]:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        return {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}

    def update(self, patch: dict[str, Any], *, trusted: bool = False) -> dict[str, Any]:
        with self._lock:
            clean = patch if trusted else _validate_settings(patch)
            merged = {**self.get(), **clean}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(merged, indent=1), encoding="utf-8")
            tmp.replace(self.path)
            return merged


# ---------------------------------------------------------------- local file reading

SUPPORTED = {"pdf", "docx", "txt", "md", "csv"}
_STRING = rb"\((?:\\.|[^\\)])*\)"
_TEXT_OP = re.compile(rb"(" + _STRING + rb")\s*(?:Tj|'|\")|\[((?:" + _STRING + rb"|[^\]\(])*)\]\s*TJ")


def _unescape_pdf(raw: bytes) -> str:
    out, i, raw = bytearray(), 0, raw[1:-1]
    table = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
    while i < len(raw):
        c = raw[i]
        if c == 92 and i + 1 < len(raw):
            n = raw[i + 1]
            if 48 <= n <= 55:
                j = i + 1
                while j < len(raw) and j < i + 4 and 48 <= raw[j] <= 55:
                    j += 1
                out.append(int(raw[i + 1:j], 8) & 255)
                i = j
                continue
            out.append(table.get(n, n))
            i += 2
            continue
        out.append(c)
        i += 1
    return out.decode("cp1252", "replace")


def _inflate(data: bytes, limit: int = 20 * 1024 * 1024) -> bytes:
    try:
        return zlib.decompressobj().decompress(data, limit)
    except zlib.error:
        return data


def extract_pdf(data: bytes) -> dict[str, Any]:
    """Zero-dependency text pull. `scanned` when pages are pictures; `unreadable` when text can't be decoded."""
    pages = len(re.findall(rb"/Type\s*/Page(?![A-Za-z])", data))
    has_images = bool(re.search(rb"/Subtype\s*/Image", data))
    chunks: list[str] = []
    for stream in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", data, re.DOTALL):
        content = _inflate(stream)
        for block in re.findall(rb"BT(.*?)ET", content, re.DOTALL):
            line = []
            for match in _TEXT_OP.finditer(block):
                if match.group(1):
                    line.append(_unescape_pdf(match.group(1)))
                else:
                    line.append("".join(_unescape_pdf(s) for s in re.findall(_STRING, match.group(2))))
            if line:
                chunks.append(" ".join(line))
    text = "\n".join(chunks).strip()
    if len(re.sub(r"\s", "", text)) >= 20:
        return {"text": text, "pages": pages or None, "scanned": False, "unreadable": False}
    return {"text": "", "pages": pages or None, "scanned": has_images, "unreadable": not has_images}


def extract_docx(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if archive.getinfo("word/document.xml").file_size > 100 * 1024 * 1024:
            raise ValueError("document is too large")
        xml = archive.read("word/document.xml").decode("utf-8", "replace")
    out = [("\n" if end else piece) for piece, end in re.findall(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>|(</w:p>)", xml)]
    text = "".join(out)
    for old, new in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
        text = text.replace(old, new)
    return text.strip()


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 3.5)


def read_document(name: str, data: bytes, context_tokens: int) -> dict[str, Any]:
    """Local extraction and the 'fits' verdict: whole / parts / too_big, or a plain refusal."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in SUPPORTED:
        raise ValueError("unsupported_type")
    pages, scanned, unreadable, text = None, False, False, ""
    try:
        if ext == "pdf":
            if not data.startswith(b"%PDF"):
                raise ValueError("unsupported_type")
            result = extract_pdf(data)
            text, pages, scanned, unreadable = result["text"], result["pages"], result["scanned"], result["unreadable"]
        elif ext == "docx":
            text = extract_docx(data)
        else:
            text = data.decode("utf-8", "replace")
    except (zipfile.BadZipFile, KeyError) as error:
        unreadable = True
        log.info("document could not be opened: %s", type(error).__name__)
    words = len(text.split())
    if text and not pages:
        pages = max(1, round(words / 500))
    tokens = estimate_tokens(text)
    budget = int(context_tokens * 0.6)
    if scanned:
        fits, message = "scanned", "This looks like a scan. I can't read pictures yet."
    elif unreadable or not text.strip():
        fits, message = "unreadable", "I couldn't read any text in this file."
    elif tokens <= budget:
        fits, message = "whole", "This fits. I'll read all of it."
    elif tokens <= context_tokens * PARTS_FACTOR:
        fits, message = "parts", f"This is long (~{pages} pages). I'll read it in parts and tell you what I skipped."
    else:
        fits, message = "too_big", "This is too long for me to read, even in parts. Try a shorter section."
    return {"text": text, "pages": pages, "words": words, "tokens": tokens, "fits": fits, "scanned": scanned,
            "unreadable": unreadable, "message": message, "type": ext}


def select_passages(text: str, question: str, budget_tokens: int) -> tuple[str, int, int]:
    """Opening passage plus the passages that best match the question, in document order."""
    size = 2400
    chunks = [text[i:i + size] for i in range(0, len(text), size)] or [""]
    wanted = set(re.findall(r"[a-z0-9]{4,}", question.lower()))
    ranked = sorted(range(1, len(chunks)), key=lambda i: -len(wanted & set(re.findall(r"[a-z0-9]{4,}", chunks[i].lower()))))
    chosen, used = [0], estimate_tokens(chunks[0])
    for index in ranked:
        cost = estimate_tokens(chunks[index])
        if used + cost <= budget_tokens:
            chosen.append(index)
            used += cost
    chosen.sort()
    return "\n…\n".join(chunks[i] for i in chosen), len(chosen), len(chunks)


def build_messages(history: list[dict[str, str]], user_content: str, context_tokens: int,
                   max_output: int = 1024) -> tuple[list[dict[str, str]], bool]:
    """System prompt + as much recent history as fits. Older turns collapse into a short digest."""
    budget = context_tokens - max_output - estimate_tokens(SYSTEM_PROMPT) - estimate_tokens(user_content) - 64
    if budget <= 0:
        raise EngineError("too_large", ERROR_COPY["too_large"], "none")
    kept: list[dict[str, str]] = []
    used = 0
    for message in reversed(history):
        cost = estimate_tokens(message["content"])
        if used + cost > budget * 0.8:
            break
        kept.append(message)
        used += cost
    kept.reverse()
    dropped = history[: len(history) - len(kept)]
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    if dropped:
        digest = " ".join(f"{m['role']}: {m['content'][:100]}" for m in dropped)[:600]
        messages.append({"role": "system", "content": "Earlier in this chat (summarized): " + digest})
    return messages + kept + [{"role": "user", "content": user_content}], bool(dropped)


# ---------------------------------------------------------------- chats

class ChatStore:
    """In memory by default. With 'save chats' on, each chat is also written to Home's own folder."""

    def __init__(self, layout: HomeLayout, persist: Callable[[], bool]):
        self.layout, self._persist = layout, persist
        self.chats: dict[str, dict[str, Any]] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def create(self) -> dict[str, Any]:
        chat = {"id": "c_" + uuid.uuid4().hex[:12], "title": "New chat", "messages": [], "files": [],
                "created": datetime.now(UTC).isoformat(timespec="seconds")}
        with self._lock:
            self.chats[chat["id"]] = chat
        return chat

    def get(self, chat_id: str) -> dict[str, Any] | None:
        return self.chats.get(chat_id)

    def add_message(self, chat: dict[str, Any], role: str, content: str, **extra: Any) -> dict[str, Any]:
        message = {"id": "m_" + uuid.uuid4().hex[:10], "role": role, "content": content, **extra}
        with self._lock:
            chat["messages"].append(message)
            if role == "user" and chat["title"] == "New chat":
                chat["title"] = content[:40]
        self.save(chat)
        return message

    def save(self, chat: dict[str, Any], force: bool = False) -> None:
        if force or self._persist():
            self.layout.chats.mkdir(parents=True, exist_ok=True)
            (self.layout.chats / f"{chat['id']}.json").write_text(json.dumps(chat), encoding="utf-8")

    def flush_all(self) -> None:
        for chat in self.chats.values():
            self.save(chat, force=True)

    def add_file(self, chat: dict[str, Any], name: str, data: bytes, info: dict[str, Any]) -> dict[str, Any]:
        file_id = "f_" + uuid.uuid4().hex[:10]
        folder = self.layout.files / chat["id"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{file_id}.bin").write_bytes(data)  # a private copy, deleted with the chat
        record = {"id": file_id, "chat_id": chat["id"], "name": name, "type": info["type"], "pages": info["pages"],
                  "words": info["words"], "fits": info["fits"], "scanned": info["scanned"],
                  "unreadable": info["unreadable"], "message": info["message"], "tokens": info["tokens"]}
        self.files[file_id] = {**record, "text": info["text"]}
        chat["files"].append(file_id)
        return record

    def delete_file(self, file_id: str) -> bool:
        record = self.files.pop(file_id, None)
        if not record:
            return False
        (self.layout.files / record["chat_id"] / f"{file_id}.bin").unlink(missing_ok=True)
        chat = self.chats.get(record["chat_id"])
        if chat and file_id in chat["files"]:
            chat["files"].remove(file_id)
        return True

    def delete(self, chat_id: str) -> bool:
        chat = self.chats.pop(chat_id, None)
        if chat is None:
            return False
        for file_id in list(chat["files"]):
            self.files.pop(file_id, None)
        shutil.rmtree(self.layout.files / chat_id, ignore_errors=True)
        (self.layout.chats / f"{chat_id}.json").unlink(missing_ok=True)
        return True

    def delete_all(self) -> None:
        for chat_id in list(self.chats):
            self.delete(chat_id)


# ---------------------------------------------------------------- the application (no HTTP in here)

class DeferredEngine:
    """Stands in until a model is installed, then delegates to the real (or fixture) engine."""

    def __init__(self) -> None:
        self.target: Engine | None = None
        self.model: str | None = None

    def activate(self, engine: Engine, model: str) -> None:
        self.target, self.model = engine, model

    def status(self) -> EngineStatus:
        return self.target.status() if self.target else EngineStatus("asleep", None)

    def _need(self) -> Engine:
        if self.target is None:
            raise EngineError("not_installed", ERROR_COPY["not_installed"], "none")
        return self.target

    def wake(self) -> None:
        self._need().wake()

    def stream_chat(self, messages: list[dict[str, str]], *, max_tokens: int, cancel: threading.Event):
        yield from self._need().stream_chat(messages, max_tokens=max_tokens, cancel=cancel)

    def unload(self) -> bool:
        return self.target.unload() if self.target else False

    def shutdown(self) -> None:
        if self.target:
            self.target.shutdown()

    def listeners(self) -> list[str]:
        return self.target.listeners() if self.target else []


@dataclass
class Services:
    layout: HomeLayout
    catalog: Catalog
    hardware: Callable[[Path], HardwareProfile]
    transport: Transport
    engine_factory: Callable[[CatalogModel, rec.Candidate], Engine]
    sampler: PowerSampler | None
    connections: Callable[[], list[dict[str, Any]]]
    probe_online: Callable[[], dict[str, Any]]
    memory_gb: Callable[[], float | None] = lambda: None
    slot: Any = None
    fixture: Any = None  # FixtureControl in fixture mode
    extra_roots: tuple[Path, ...] = ()
    free_bytes: Callable[[], int] | None = None
    download_interval: float = 0.25
    on_exit: Callable[[], None] = lambda: None


class SetupJob:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.cond = threading.Condition()
        self.cancel = CancelToken()
        self.state = "running"  # running | done | error | cancelled
        self.id = "j_" + uuid.uuid4().hex[:8]
        self.last_progress: dict[str, Any] = {}

    def emit(self, event: dict[str, Any]) -> None:
        with self.cond:
            if event.get("type") == "progress":
                self.last_progress = event
            self.events.append(event)
            if event.get("type") in ("done", "error", "cancelled"):
                self.state = event["type"]
            self.cond.notify_all()


class HomeApp:
    def __init__(self, services: Services):
        self.s = services
        self.layout = services.layout
        self.layout.ensure()
        self.settings = SettingsStore(self.layout.settings)
        self.chats = ChatStore(self.layout, lambda: bool(self.settings.get()["save_chats"]))
        self.engine = DeferredEngine()
        self.lifecycle = HomeLifecycle(self.layout, self.engine, slot=services.slot, gpu_memory_gb=services.memory_gb)
        self.downloads = DownloadManager(self.layout.models, self.layout.staging, services.transport,
                                         free_bytes=services.free_bytes, progress_interval=services.download_interval)
        self.keys = ScopedKeys(self.layout.api)
        self.api_proxy: ApiProxy | None = None
        self.job: SetupJob | None = None
        self.offline_test = False
        self.active_chats: dict[str, threading.Event] = {}
        self._power_file = self.layout.state / "power.json"
        self.listen_host = "127.0.0.1"
        self.release_logs: Callable[[], None] = lambda: None  # the HTTP server closes its log file before uninstall
        self.uninstalled = False
        self.trust = TrustMonitor(connections=services.connections, listeners=self._listeners,
                                  download_active=lambda: bool(self.job and self.job.state == "running"),
                                  ledger=EgressLedger())
        self._reactivate()

    # -- helpers
    def _listeners(self) -> list[str]:
        out = [self.listen_host, *self.engine.listeners()]
        if self.api_proxy:
            out.append(self.api_proxy.server_address[0])
        return out

    def model_for(self, model_id: str | None) -> CatalogModel | None:
        return self.s.catalog.model(model_id) if model_id else None

    def _reactivate(self) -> None:
        model = self.model_for(self.settings.get()["model_id"])
        if model and not model.release_pending and self.downloads.is_installed(model):
            candidate = self.recommendation().primary
            if candidate and candidate.model_id == model.id:
                self.engine.activate(self.s.engine_factory(model, candidate), model.id)

    def calibration(self) -> dict[str, Any] | None:
        return load_calibration(self.layout.state / "calibration.json")

    def _cached(self) -> dict[str, int]:
        cached: dict[str, int] = {}
        for model in self.s.catalog.models:
            for name, size in self.downloads.verified_bytes(model).items():
                cached[f"{model.id}/{name}"] = size
        return cached

    def hardware(self) -> HardwareProfile:
        return self.s.hardware(self.layout.root)

    def recommendation(self) -> rec.Recommendation:
        return rec.recommend(self.hardware(), self.s.catalog, cached_bytes=self._cached(),
                             calibration=self.calibration(), today=datetime.now().astimezone().date())

    # -- power / cost
    def _power(self) -> dict[str, Any]:
        try:
            return json.loads(self._power_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def cost(self, candidate: rec.Candidate | None) -> dict[str, Any]:
        settings = self.settings.get()
        saved = self._power()
        if saved.get("watts"):
            watts, basis, scope = float(saved["watts"]), "measured", saved.get("scope", energy.SCOPE_GPU_ONLY)
        elif candidate and candidate.watts:
            watts = round(sum(candidate.watts) / 2, 1)
            basis = candidate.watts_basis or "estimated"
            scope = energy.SCOPE_ESTIMATE if basis == "estimated" else energy.SCOPE_GPU_ONLY
        else:
            watts, basis, scope = None, "unavailable", energy.SCOPE_UNKNOWN
        seconds = float(saved.get("avg_reply_seconds") or TYPICAL_REPLY_SECONDS)
        rate = float(settings["kwh_rate"])
        data = energy.comparison(watts, rate, 1.0, float(settings["subscription"]))
        data.update(extra_watts=watts, basis=basis, scope=scope, example=basis != "measured",
                    seconds_per_reply=seconds, currency=settings["currency"], rate=rate,
                    scope_note="graphics card only; the rest of your PC adds a little more"
                    if scope != energy.SCOPE_SYSTEM else "whole PC")
        if watts is not None:
            per_reply = energy.cost_cents(watts, seconds, rate)
            data.update(cents_per_reply=per_reply, cents_per_100=per_reply * 100,
                        per_hour_cents=energy.per_hour_cents(watts, rate))
        else:
            data.update(cents_per_reply=None, cents_per_100=None, per_hour_cents=None)
        return data

    def record_reply_power(self, active: list[float], idle: list[float], seconds: float) -> float | None:
        obs = energy.observation_from_samples(active, idle)
        if obs.watts is None:
            return None
        saved = self._power()
        count = int(saved.get("replies", 0)) + 1
        avg_seconds = (float(saved.get("avg_reply_seconds", seconds)) * (count - 1) + seconds) / count
        self._power_file.parent.mkdir(parents=True, exist_ok=True)
        self._power_file.write_text(json.dumps({"watts": obs.watts, "scope": obs.scope, "replies": count,
                                                "avg_reply_seconds": round(avg_seconds, 2)}), encoding="utf-8")
        return obs.watts

    # -- snapshots
    def phase(self) -> str:
        if self.job and self.job.state == "running":
            return "setting_up"
        model = self.model_for(self.settings.get()["model_id"])
        return "ready" if model and self.downloads.is_installed(model) and self.engine.target else "welcome"

    def state(self) -> dict[str, Any]:
        status = self.engine.status()
        phase = self.phase()
        model = self.model_for(self.settings.get()["model_id"])
        return {"phase": phase, "installed": phase == "ready",
                "engine": {"state": "paused" if self.lifecycle.paused else status.state, "model": status.model,
                           "since": status.since, "in_flight": status.in_flight, "idle_seconds": status.idle_seconds},
                "paused": self.lifecycle.paused, "trust": {"verdict": self.trust.snapshot()["verdict"]},
                "settings": self.settings.get(), "offline_test": self.offline_test,
                "download": self.job.last_progress if self.job else {},
                "job": {"id": self.job.id, "state": self.job.state} if self.job else None,
                "model": {"id": model.id, "name": model.name, "size_label": model.size_label} if model else None,
                "fixture": self.s.fixture is not None}

    def hardware_card(self) -> dict[str, Any]:
        hw, r = self.hardware(), self.recommendation()
        primary = r.primary
        return {"tier": r.tier, "headline": r.headline, "lines": rec.describe_hardware(hw),
                "reasons": [{"code": x.code, "message": x.message, "detail": x.detail} for x in r.reasons],
                "primary": primary.__dict__ if primary else None,
                "alternative": r.alternative.__dict__ if r.alternative else None,
                "gpus": [g.__dict__ for g in hw.gpus],
                "ram_gb": round(hw.ram_total_bytes / 1024 ** 3) if hw.ram_total_bytes else None,
                "disk_free_gb": round(hw.disk_free_bytes / 1024 ** 3) if hw.disk_free_bytes else None,
                "cost": self.cost(primary),
                "under_the_hood": {**r.under_the_hood, "driver": hw.gpus[0].driver if hw.gpus else None,
                                   "engine_build": "llama.cpp (bundled with this app)",
                                   "context_tokens": primary.context_tokens if primary else None,
                                   "placement": primary.placement if primary else None,
                                   "evidence": primary.evidence_status if primary else None}}

    # -- setup
    def start_setup(self, model_id: str | None = None) -> tuple[int, dict[str, Any]]:
        if self.offline_test:
            return 409, {"error": "offline_test", "message": "Downloads are off while the offline test is running."}
        if self.job and self.job.state == "running":
            return 200, {"job_id": self.job.id}
        r = self.recommendation()
        candidate = r.primary
        if model_id and r.alternative and r.alternative.model_id == model_id:
            candidate = r.alternative
        if r.tier == "none" or candidate is None:
            return 409, {"error": "not_a_match", "message": "Your PC isn't a match yet. Nothing was installed."}
        model = self.model_for(candidate.model_id)
        assert model is not None
        if model.release_pending:
            return 409, {"error": "release_pending",
                         "message": "This build doesn't include a verified download yet. Nothing was installed."}
        self.settings.update({"model_id": model.id}, trusted=True)
        job = self.job = SetupJob()
        threading.Thread(target=self._setup, args=(job, model, candidate), name="home-setup", daemon=True).start()
        return 202, {"job_id": job.id}

    def _setup(self, job: SetupJob, model: CatalogModel, candidate: rec.Candidate) -> None:
        try:
            if not self.downloads.is_installed(model):
                # The downloader's own "done" is not the end of setup: the assistant still has to start.
                self.downloads.run(model, job.cancel, lambda e: job.emit(e) if e.get("type") != "done" else None)
            job.emit({"type": "progress", "bytes_done": 1, "bytes_total": 1, "speed_bps": 0, "eta_s": 0})
        except DownloadCancelled:
            job.emit({"type": "cancelled"})
            return
        except DownloadError as error:
            message, action = DOWNLOAD_COPY.get(error.code, (str(error), "retry"))
            job.emit({"type": "error", "code": error.code, "message": message, "action": action, "detail": str(error)})
            return
        except Exception as error:  # noqa: BLE001 - never leave the page waiting
            job.emit({"type": "error", "code": "setup_failed", "message": "Setup couldn't finish.",
                      "action": "retry", "detail": type(error).__name__})
            return
        job.emit({"type": "step", "step": "Getting your assistant ready"})
        self.engine.activate(self.s.engine_factory(model, candidate), model.id)
        calibrated = False
        if not self.lifecycle.paused:
            try:
                self.lifecycle.ready_to_chat()
                result = run_calibration(self.engine, model_id=model.id, placement=candidate.placement,
                                         sampler=self.s.sampler, gpu_memory_gb=self.s.memory_gb)
                save_calibration(self.layout.state / "calibration.json", result)
                calibrated = result.completed
            except EngineError:
                calibrated = False
        job.emit({"type": "done", "calibrated": calibrated, "model_id": model.id})

    def cancel_setup(self) -> None:
        if self.job:
            self.job.cancel.cancel()

    # -- chat
    def context_tokens(self) -> int:
        model = self.model_for(self.settings.get()["model_id"]) or self.s.catalog.models[0]
        return model.context_tokens

    def _error(self, code: str) -> dict[str, Any]:
        return {"code": code, "message": ERROR_COPY.get(code, "Something went wrong."),
                "action": ERROR_ACTION.get(code, "retry"), "under_the_hood": code}

    def _compose(self, text: str, file_ids: list[str]) -> tuple[str, dict[str, Any] | None]:
        if not file_ids:
            return text, None
        parts, read, total, note = [], 0, 0, None
        share = max(int(self.context_tokens() * 0.6) // max(len(file_ids), 1), 200)
        for file_id in file_ids:
            record = self.chats.files.get(file_id)
            if not record or record["fits"] not in ("whole", "parts"):
                raise EngineError("too_large", ERROR_COPY["too_large"], "none")
            if record["fits"] == "whole" and record["tokens"] <= share:
                body, r, t = record["text"], 1, 1
            else:
                body, r, t = select_passages(record["text"], text, share)
            read, total = read + r, total + t
            parts.append(f"[FILE: {record['name']}]\n{body}\n[END FILE]")
        if read < total:
            note = {"kind": "parts", "read": read, "total": total}
        return "\n\n".join(parts) + "\n\n" + text, note

    def _prepare_messages(self, chat: dict[str, Any], text: str,
                          file_ids: list[str]) -> tuple[list[dict[str, str]], dict[str, Any] | None, bool]:
        self.lifecycle.ready_to_chat()
        content, note = self._compose(text, file_ids)
        history = [{"role": m["role"], "content": m["content"]} for m in chat["messages"]
                   if m["role"] in ("user", "assistant") and m["content"]]
        messages, summarized = build_messages(history, content, self.context_tokens())
        return messages, note, summarized

    def _start_power_poll(self) -> tuple[list[float], list[float], threading.Event]:
        """Sample the card while a reply streams; returns the idle reading, the live samples and a stop flag."""
        sampler = self.s.sampler
        idle = sampler.gpu_watts() if sampler else []
        active_samples: list[float] = []
        stop = threading.Event()

        def poll() -> None:
            while sampler and not stop.wait(0.2):
                active_samples.extend(sampler.gpu_watts())

        threading.Thread(target=poll, name="home-power", daemon=True).start()
        return idle, active_samples, stop

    def _usage_event(self, usage: dict[str, Any], active_samples: list[float], idle: list[float],
                     started: float) -> dict[str, Any]:
        seconds = float(usage.get("seconds") or round(time.monotonic() - started, 2))
        watts = self.record_reply_power(active_samples, idle, seconds)
        rate = self.settings.get()["kwh_rate"]
        return {"prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                "seconds": seconds, "watts_avg": watts,
                "wh": energy.kwh(watts, seconds / 3600) * 1000 if watts is not None else None,
                "cost_cents": energy.cost_cents(watts, seconds, rate) if watts is not None else None}

    def chat_events(self, chat: dict[str, Any], text: str, file_ids: list[str],
                    cancel: threading.Event) -> Iterator[tuple[str, dict[str, Any]]]:
        """SSE-ready events for one message. Failures become an `error` event, never a half-open page."""
        if chat["id"] in self.active_chats:
            yield "error", self._error("busy")
            return
        self.active_chats[chat["id"]] = cancel
        reply: list[str] = []
        try:
            try:
                messages, note, summarized = self._prepare_messages(chat, text, file_ids)
            except EngineError as error:
                yield "error", self._error(error.code)
                return
            if file_ids:
                yield "status", {"phase": "reading"}
            if note:
                yield "note", note
            if summarized:
                yield "note", {"kind": "summarized"}
            self.chats.add_message(chat, "user", text, files=file_ids)
            sampler = self.s.sampler
            idle, active_samples, stop = self._start_power_poll()
            usage: dict[str, Any] = {}
            started = time.monotonic()
            try:
                for kind, data in self.engine.stream_chat(messages, max_tokens=1024, cancel=cancel):
                    if kind == "usage":
                        usage = data
                        continue
                    if kind == "token":
                        reply.append(data["text"])
                    yield kind, data
                if sampler and not active_samples:
                    active_samples.extend(sampler.gpu_watts())
            except EngineError as error:
                yield "error", self._error(error.code)
                return
            finally:
                stop.set()
            yield "usage", self._usage_event(usage, active_samples, idle, started)
            finish = "cancelled" if cancel.is_set() else "stop"
            message = self.chats.add_message(chat, "assistant", "".join(reply), finish_reason=finish)
            yield "done", {"message_id": message["id"], "finish_reason": finish}
        finally:
            self.active_chats.pop(chat["id"], None)

    def pause(self) -> dict[str, Any]:
        return self.lifecycle.pause()

    def uninstall_plan(self) -> dict[str, Any]:
        return uninstall_plan(self.layout, self.s.extra_roots)

    def uninstall(self, delete_model: bool, save_chats_to: str | None) -> None:
        def run() -> None:
            time.sleep(0.2)  # let the 202 reach the browser first
            try:
                self.close()
            finally:
                destination = Path(save_chats_to) if save_chats_to else None
                if destination:
                    self.chats.flush_all()
                self.release_logs()  # Windows cannot delete a folder while its log file is open
                execute_uninstall(self.layout, delete_model=delete_model, save_chats_to=destination,
                                  extra_roots=self.s.extra_roots)
                self.uninstalled = True
                self.s.on_exit()

        threading.Thread(target=run, name="home-uninstall", daemon=False).start()

    def dev_info(self) -> dict[str, Any]:
        model = self.model_for(self.settings.get()["model_id"])
        if self.api_proxy is None:
            self.api_proxy = ApiProxy(self.engine, self.keys, model.id if model else "home",
                                      model.name if model else "Home", self.lifecycle.ready_to_chat)
            self.api_proxy.start()
        key = self.keys.get_or_create()
        port = self.api_proxy.server_address[1]
        return {"base_url": f"http://127.0.0.1:{port}/v1", "models": [model.id if model else "home"],
                "key_masked": ScopedKeys.mask(key), "scope": "chat only"}

    def stop_dev(self) -> None:
        if self.api_proxy:
            self.api_proxy.shutdown()
            self.api_proxy.server_close()
            self.api_proxy = None
        self.keys.revoke()

    def close(self) -> None:
        if self.api_proxy:
            self.api_proxy.shutdown()
            self.api_proxy.server_close()
            self.api_proxy = None
        self.cancel_setup()
        for cancel in list(self.active_chats.values()):
            cancel.set()
        try:
            self.lifecycle.quit()
        except Exception:  # closing must always finish
            log.debug("lifecycle.quit failed during close", exc_info=True)


# ---------------------------------------------------------------- HTTP

STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/styles.css": ("styles.css", "text/css; charset=utf-8")}
NO_SESSION_PAGE = (b"<!doctype html><meta charset=utf-8><title>Long Haul</title><body style='font-family:system-ui;"
                   b"max-width:32rem;margin:4rem auto;padding:0 1rem'><h1>Open Long Haul from its shortcut</h1>"
                   b"<p>This page opens from the Long Haul Home app so that only you can use it.</p></body>")
COOKIE = "lh_session"
CSRF_HEADER = "X-LH-CSRF"


def _asset(name: str) -> bytes:
    return resources.files("long_haul.home").joinpath("assets", name).read_bytes()


class _Reject(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


class _ClientGone(Exception):
    pass


class HomeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # never share the port with another listener

    def __init__(self, app: HomeApp, *, port: int = 0, launch_secret: str | None = None,
                 instance_token: str | None = None):
        self.app = app
        self.launch_secrets: set[str] = {launch_secret} if launch_secret else set()
        self.sessions: dict[str, str] = {}
        self.instance_token = instance_token or secrets.token_urlsafe(24)
        self.exit_event = threading.Event()
        super().__init__(("127.0.0.1", port), Handler)  # loopback only, by construction
        self.port = self.server_address[1]
        self.hosts = frozenset({f"127.0.0.1:{self.port}", f"localhost:{self.port}"})
        self.origins = frozenset({f"http://{h}" for h in self.hosts})
        self._access_log = self._open_log(app.layout)
        app.release_logs = self._close_log
        app.s.on_exit = self._chain_exit(app.s.on_exit)

    def server_bind(self) -> None:
        import os
        import socket

        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def _chain_exit(self, previous: Callable[[], None]) -> Callable[[], None]:
        def done() -> None:
            previous()
            self.request_stop()

        return done

    @staticmethod
    def _open_log(layout: HomeLayout) -> logging.Logger:
        logger = logging.getLogger(f"long_haul.home.access.{id(layout)}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        layout.logs.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(layout.logs / "home.log", maxBytes=2 * 1024 * 1024, backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.handlers[:] = [handler]
        return logger

    def _close_log(self) -> None:
        for handler in list(self._access_log.handlers):
            handler.close()
            self._access_log.removeHandler(handler)

    def log_access(self, method: str, template: str, status: int) -> None:
        self._access_log.info("%s %s %s", method, template, status)  # templates, never real ids or content

    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys

        self._access_log.info("handler error %s", getattr(sys.exc_info()[0], "__name__", "?"))

    # -- sessions
    def new_launch_secret(self) -> str:
        secret = secrets.token_urlsafe(24)
        self.launch_secrets.add(secret)
        return secret

    def launch_url(self, secret: str) -> str:
        return f"http://127.0.0.1:{self.port}/launch?secret={secret}"

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.2}, name="home-http", daemon=True)
        thread.start()
        return thread

    def request_stop(self) -> None:
        self.exit_event.set()
        threading.Thread(target=self.shutdown, name="home-stop", daemon=True).start()

    def close_all(self) -> None:
        self.app.close()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    server: HomeServer
    server_version = "LongHaulHome"
    protocol_version = "HTTP/1.0"  # one request per connection keeps SSE streams simple

    def log_message(self, *_: object) -> None:
        return

    # -- responses
    def _headers(self, status: int, kind: str, length: int | None, extra: dict[str, str] | None = None) -> None:
        self._status = status
        self.send_response(status)
        pairs = {"Content-Type": kind, "Cache-Control": "no-store", "Content-Security-Policy": CSP,
                 "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
                 "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
                 "Permissions-Policy": "camera=(), microphone=(), geolocation=()", **(extra or {})}
        if length is not None:
            pairs["Content-Length"] = str(length)
        for key, value in pairs.items():
            self.send_header(key, value)
        self.end_headers()

    def _send(self, status: int, body: bytes, kind: str = "application/json", extra: dict[str, str] | None = None) -> None:
        self._headers(status, kind, len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, value: Any, extra: dict[str, str] | None = None) -> None:
        self._send(status, json.dumps(value, separators=(",", ":")).encode(), extra=extra)

    def _sse_begin(self) -> None:
        self._headers(200, "text/event-stream", None, {"X-Accel-Buffering": "no"})

    def _sse(self, event: str, data: Any) -> None:
        try:
            self.wfile.write(f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError) as error:
            raise _ClientGone from error

    # -- request plumbing
    def _body_json(self) -> dict[str, Any]:
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            raise _Reject(415, "json_required")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_JSON:
                raise _Reject(413, "too_large")
            value = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, TypeError) as error:
            raise _Reject(400, "malformed") from error
        if not isinstance(value, dict):
            raise _Reject(400, "malformed")
        return value

    def _session(self) -> str | None:
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get(COOKIE)
        return morsel.value if morsel and morsel.value in self.server.sessions else None

    def _check_host(self) -> None:
        if self.headers.get("Host") not in self.server.hosts:
            raise _Reject(421, "bad_host", "open Long Haul at http://127.0.0.1")

    def _check_api(self) -> None:
        session = self._session()
        if session is None:
            raise _Reject(401, "no_session", "open Long Haul from its shortcut")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.origins:
            raise _Reject(403, "bad_origin")
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            raise _Reject(403, "bad_origin")
        if not hmac.compare_digest(self.headers.get(CSRF_HEADER, ""), self.server.sessions[session]):
            raise _Reject(403, "bad_csrf", "reload the page")

    def _dispatch(self, method: str) -> str:
        url = urlsplit(self.path)
        path = url.path
        self._check_host()
        if path in STATIC and method == "GET":
            return self._static(path)
        for verb, template, pattern, name, mode in ROUTES:
            if verb != method:
                continue
            match = pattern.fullmatch(path)
            if match:
                if mode == "api":
                    self._check_api()
                getattr(self, name)(*match.groups(), query=parse_qs(url.query))
                return template
        raise _Reject(404, "not_found")

    def _handle(self, method: str) -> None:
        self._status = 0
        template = "?"
        try:
            template = self._dispatch(method)
        except _Reject as reject:
            self._json(reject.status, {"error": reject.code, "message": reject.message})
            template = "rejected"
        except _ClientGone:
            template = "client-gone"
        except (BrokenPipeError, ConnectionResetError):
            template = "client-gone"
        except Exception as error:  # noqa: BLE001 - report the type only: messages could carry content
            self.server._access_log.info("error %s", type(error).__name__)
            if not self._status:
                self._json(500, {"error": "internal"})
        finally:
            self.server.log_access(method, template, self._status)

    def do_GET(self) -> None: self._handle("GET")  # noqa: E704
    def do_POST(self) -> None: self._handle("POST")  # noqa: E704
    def do_PUT(self) -> None: self._handle("PUT")  # noqa: E704
    def do_DELETE(self) -> None: self._handle("DELETE")  # noqa: E704

    # -- public routes
    def _static(self, path: str) -> str:
        name, kind = STATIC[path]
        body = _asset(name)
        if path == "/":
            session = self._session()
            if session is None:
                self._send(401, NO_SESSION_PAGE, "text/html; charset=utf-8")
                return "/"
            body = body.replace(b"{{CSRF}}", self.server.sessions[session].encode()).replace(
                b"{{FIXTURE}}", b"1" if self.server.app.s.fixture is not None else b"0")
        self._send(200, body, kind)
        return path

    def healthz(self, query: dict) -> None:
        self._json(200, {"ok": True, "service": SERVICE})

    def favicon(self, query: dict) -> None:
        self._send(204, b"", "image/x-icon")

    def launch(self, query: dict) -> None:
        secret = (query.get("secret") or [""])[0]
        known = next((s for s in self.server.launch_secrets if hmac.compare_digest(s, secret)), None)
        if not secret or known is None:
            raise _Reject(403, "bad_launch", "this launch link was already used")
        self.server.launch_secrets.discard(known)  # one use only
        session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.server.sessions[session] = csrf
        cookie = f"{COOKIE}={session}; HttpOnly; SameSite=Strict; Path=/"
        self._headers(303, "text/plain", 0, {"Location": "/", "Set-Cookie": cookie})

    def ticket(self, query: dict) -> None:
        if not hmac.compare_digest(self.headers.get("X-LH-Instance", ""), self.server.instance_token):
            raise _Reject(403, "bad_instance")
        self._json(200, {"secret": self.server.new_launch_secret()})

    # -- api: state, hardware, settings
    @property
    def app(self) -> HomeApp:
        return self.server.app

    def api_state(self, query: dict) -> None:
        self._json(200, self.app.state())

    def api_hardware(self, query: dict) -> None:
        self._json(200, self.app.hardware_card())

    def api_settings_get(self, query: dict) -> None:
        self._json(200, {"settings": self.app.settings.get(), "cost": self.app.cost(self.app.recommendation().primary)})

    def api_settings_put(self, query: dict) -> None:
        try:
            settings = self.app.settings.update(self._body_json())
        except ValueError as error:
            raise _Reject(400, "invalid_setting", str(error)) from error
        self._json(200, {"settings": settings, "cost": self.app.cost(self.app.recommendation().primary)})

    # -- api: setup
    def setup_start(self, query: dict) -> None:
        body = self._body_json() if int(self.headers.get("Content-Length", "0") or 0) else {}
        status, payload = self.app.start_setup(body.get("model_id"))
        self._json(status, payload)

    def setup_cancel(self, query: dict) -> None:
        self.app.cancel_setup()
        self._json(200, {"ok": True})

    def setup_events(self, query: dict) -> None:
        job = self.app.job
        if job is None:
            raise _Reject(404, "no_job")
        self._sse_begin()
        index = 0
        while True:
            with job.cond:
                if index >= len(job.events):
                    job.cond.wait(timeout=10)
                pending = job.events[index:]
                index += len(pending)
            if not pending:
                try:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                except OSError as error:
                    raise _ClientGone from error
                continue
            for event in pending:
                self._sse(event["type"], event)
                if event["type"] in ("done", "error", "cancelled"):
                    return

    # -- api: trust
    def api_trust(self, query: dict) -> None:
        self._json(200, self.app.trust.snapshot())

    def trust_probe(self, query: dict) -> None:
        result = self.app.s.probe_online()
        self._json(200, {**result, "listeners_loopback_only": all(
            a.startswith("127.") for a in self.app._listeners())})

    def trust_offline_test(self, query: dict) -> None:
        active = self._body_json().get("active")
        if not isinstance(active, bool):
            raise _Reject(400, "malformed")
        self.app.offline_test = active
        if active:
            self.app.cancel_setup()
        self._json(200, {"offline_test": active})

    # -- api: engine
    def engine_pause(self, query: dict) -> None:
        try:
            self._json(200, self.app.pause())
        except EngineError as error:
            self._json(503, {"error": error.code, **self.app._error(error.code)})

    def engine_resume(self, query: dict) -> None:
        self._json(200, self.app.lifecycle.resume())

    def engine_wake(self, query: dict) -> None:
        try:
            self.app.lifecycle.wake()
        except EngineError as error:
            self._json(503, {"error": error.code, **self.app._error(error.code)})
            return
        self._json(202, {"state": "waking"})

    def engine_fix(self, query: dict) -> None:
        try:
            self.app.engine.unload()
        except EngineError as error:
            self._json(503, {"error": error.code, **self.app._error(error.code)})
            return
        self._json(200, {"ok": True})

    # -- api: files and chats
    def files_add(self, query: dict) -> None:
        ctype = self.headers.get("Content-Type", "")
        if not ctype.lower().startswith("multipart/form-data"):
            raise _Reject(415, "multipart_required")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as error:
            raise _Reject(411, "length_required") from error
        if length > MAX_FILE_BYTES + 1024 * 1024:
            raise _Reject(413, "too_large", "That file is over 50 MB.")
        fields = _multipart_fields(ctype, self.rfile.read(length))
        if "data" not in fields:
            raise _Reject(400, "no_file")
        if len(fields["data"]) > MAX_FILE_BYTES:
            raise _Reject(413, "too_large", "That file is over 50 MB.")
        chat = self.app.chats.get(fields.get("chat_id", "")) or self.app.chats.create()
        name = Path(str(fields["filename"]).replace("\\", "/")).name[:120] or "file"
        try:
            info = read_document(name, fields["data"], self.app.context_tokens())
        except ValueError as error:
            raise _Reject(415, "unsupported_type", "I can read PDF, Word, text, Markdown and CSV files.") from error
        if info["fits"] in ("whole", "parts"):
            record = self.app.chats.add_file(chat, name, fields["data"], info)
            self._json(200, {**record, "accepted": True, "chat_id": chat["id"]})
        else:
            self._json(200, _rejected_file_reply(name, info, chat["id"]))

    def files_delete(self, file_id: str, query: dict) -> None:
        if not self.app.chats.delete_file(file_id):
            raise _Reject(404, "not_found")
        self._json(200, {"ok": True})

    def chats_list(self, query: dict) -> None:
        self._json(200, {"chats": [{"id": c["id"], "title": c["title"], "messages": len(c["messages"])}
                                   for c in self.app.chats.chats.values()]})

    def chats_create(self, query: dict) -> None:
        chat = self.app.chats.create()
        self._json(201, {"id": chat["id"], "title": chat["title"]})

    def chats_get(self, chat_id: str, query: dict) -> None:
        chat = self.app.chats.get(chat_id)
        if not chat:
            raise _Reject(404, "not_found")
        files = [{k: v for k, v in self.app.chats.files[f].items() if k != "text"}
                 for f in chat["files"] if f in self.app.chats.files]
        self._json(200, {**chat, "files": files})

    def chats_delete(self, chat_id: str, query: dict) -> None:
        if not self.app.chats.delete(chat_id):
            raise _Reject(404, "not_found")
        self._json(200, {"ok": True})

    def chats_stop(self, chat_id: str, query: dict) -> None:
        cancel = self.app.active_chats.get(chat_id)
        if cancel is not None:
            cancel.set()
        self._json(200, {"ok": True})

    def chats_message(self, chat_id: str, query: dict) -> None:
        chat = self.app.chats.get(chat_id)
        if not chat:
            raise _Reject(404, "not_found")
        body = self._body_json()
        text, file_ids = body.get("text"), body.get("file_ids", [])
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_CHARS \
                or not isinstance(file_ids, list) or not all(isinstance(f, str) and f in chat["files"] for f in file_ids):
            raise _Reject(400, "malformed")
        cancel = threading.Event()
        events = self.app.chat_events(chat, text.strip(), file_ids, cancel)
        self._sse_begin()
        try:
            for kind, data in events:
                self._sse(kind, data)
        except _ClientGone:
            cancel.set()  # the person closed the page: stop generating
            raise
        finally:
            events.close()

    # -- api: developer drawer
    def dev_get(self, query: dict) -> None:
        self._json(200, self.app.dev_info())

    def dev_reveal(self, query: dict) -> None:
        self.app.dev_info()
        self._json(200, {"key": self.app.keys.get_or_create()})

    def dev_rotate(self, query: dict) -> None:
        self.app.dev_info()
        self.app.keys.rotate()
        self._json(200, self.app.dev_info())

    def dev_connect(self, query: dict) -> None:
        self._json(409, {"error": "manual", "message": "Copy the address and key into your tool. "
                                                       "Long Haul doesn't change other programs' settings."})

    def dev_disconnect(self, query: dict) -> None:
        self.app.stop_dev()
        self._json(200, {"ok": True})

    # -- api: uninstall / quit / fixture
    def uninstall_plan_get(self, query: dict) -> None:
        plan = self.app.uninstall_plan()
        plan["documents_dir"] = str(Path.home() / "Documents" / "Long Haul chats")
        self._json(200, plan)

    def uninstall_post(self, query: dict) -> None:
        body = self._body_json()
        delete_model, save_to = body.get("delete_model", True), body.get("save_chats_to")
        if not isinstance(delete_model, bool) or (save_to is not None and not (
                isinstance(save_to, str) and Path(save_to).is_absolute()
                and not str(Path(save_to).resolve()).startswith(str(self.app.layout.root.resolve())))):
            raise _Reject(400, "malformed")
        self._json(202, {"ok": True, "message": "Long Haul has been removed. Nothing is left running."})
        self.app.uninstall(delete_model, save_to)

    def quit_post(self, query: dict) -> None:
        self._json(202, {"ok": True})
        self.server.request_stop()

    def fixture_control(self, query: dict) -> None:
        control = self.app.s.fixture
        if control is None:
            raise _Reject(404, "not_found")
        control.apply(self._body_json(), self.app.s.transport)
        self._json(200, {"ok": True})


def _route(method: str, template: str, name: str, mode: str = "api") -> tuple:
    regex = re.compile(re.sub(r"\{id\}", r"([A-Za-z0-9_]{1,40})", template))
    return method, template, regex, name, mode


ROUTES = [
    _route("GET", "/healthz", "healthz", "public"),
    _route("GET", "/favicon.ico", "favicon", "public"),
    _route("GET", "/launch", "launch", "public"),
    _route("POST", "/internal/ticket", "ticket", "public"),
    _route("GET", "/api/state", "api_state"),
    _route("GET", "/api/hardware", "api_hardware"),
    _route("POST", "/api/hardware/recheck", "api_hardware"),
    _route("GET", "/api/settings", "api_settings_get"),
    _route("PUT", "/api/settings", "api_settings_put"),
    _route("POST", "/api/setup/start", "setup_start"),
    _route("GET", "/api/setup/events", "setup_events"),
    _route("POST", "/api/setup/cancel", "setup_cancel"),
    _route("GET", "/api/trust", "api_trust"),
    _route("POST", "/api/trust/probe", "trust_probe"),
    _route("POST", "/api/trust/offline-test", "trust_offline_test"),
    _route("POST", "/api/engine/pause", "engine_pause"),
    _route("POST", "/api/engine/resume", "engine_resume"),
    _route("POST", "/api/engine/wake", "engine_wake"),
    _route("POST", "/api/engine/fix", "engine_fix"),
    _route("POST", "/api/files", "files_add"),
    _route("DELETE", "/api/files/{id}", "files_delete"),
    _route("GET", "/api/chats", "chats_list"),
    _route("POST", "/api/chats", "chats_create"),
    _route("GET", "/api/chats/{id}", "chats_get"),
    _route("DELETE", "/api/chats/{id}", "chats_delete"),
    _route("POST", "/api/chats/{id}/messages", "chats_message"),
    _route("POST", "/api/chats/{id}/stop", "chats_stop"),
    _route("GET", "/api/dev", "dev_get"),
    _route("POST", "/api/dev/reveal-key", "dev_reveal"),
    _route("POST", "/api/dev/rotate-key", "dev_rotate"),
    _route("POST", "/api/dev/connect-t3", "dev_connect"),
    _route("POST", "/api/dev/disconnect", "dev_disconnect"),
    _route("GET", "/api/uninstall/plan", "uninstall_plan_get"),
    _route("POST", "/api/uninstall", "uninstall_post"),
    _route("POST", "/api/quit", "quit_post"),
    _route("POST", "/api/fixture/control", "fixture_control"),
]


def create_server(app: HomeApp, *, port: int = 0, launch_secret: str | None = None,
                  instance_token: str | None = None) -> HomeServer:
    return HomeServer(app, port=port, launch_secret=launch_secret or secrets.token_urlsafe(24),
                      instance_token=instance_token)
