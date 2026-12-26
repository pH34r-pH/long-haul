"""Resumable, verified model downloads with atomic activation.

Guarantees:
  * bytes land in ``staging/<name>.part`` and only move to their final name after the whole file
    matches the catalog SHA-256 (``os.replace``), so a half file is never mistaken for a model;
  * an interrupted or cancelled download resumes from the bytes already on disk;
  * a remote file whose size or identity differs from what the catalog promised is refused or
    restarted, never silently mixed with old bytes;
  * remaining bytes exclude files that are already verified;
  * a model counts as installed only once ``install.json`` is written, last, atomically.
Only this module (and an explicit user-requested update) may open external sockets.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypedDict, Unpack

from .catalog import ArtifactFile, CatalogModel

CHUNK = 1024 * 1024
HEADROOM_BYTES = 2 * 1024 ** 3


class DownloadError(Exception):
    """``code``: disk_low | size_mismatch | corrupt | interrupted | unpinned | refused_url | identity_changed"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class DownloadCancelled(Exception):
    pass


class TransportError(Exception):
    """The network (or the scripted fixture) dropped the connection."""


@dataclass(frozen=True)
class RemoteIdentity:
    size: int
    etag: str | None = None


class Transport(Protocol):
    def identity(self, url: str) -> RemoteIdentity: ...
    def fetch(self, url: str, offset: int, etag: str | None) -> Iterator[bytes]: ...


class HttpTransport:
    """Plain HTTPS with Range/If-Range. Refuses anything that is not https."""

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    @staticmethod
    def _check(url: str) -> None:
        if not url.lower().startswith("https://"):
            raise DownloadError("refused_url", "downloads must use https")

    def identity(self, url: str) -> RemoteIdentity:
        self._check(url)
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return RemoteIdentity(int(response.headers.get("Content-Length", "-1")), response.headers.get("ETag"))
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise TransportError(str(error)) from error

    def fetch(self, url: str, offset: int, etag: str | None) -> Iterator[bytes]:
        self._check(url)
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        if offset and etag:
            headers["If-Range"] = etag
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                if offset and response.status != 206:
                    raise TransportError("server ignored the resume request")
                while chunk := response.read(CHUNK):
                    yield chunk
        except (urllib.error.URLError, OSError) as error:
            raise TransportError(str(error)) from error


class CancelToken:
    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


def sha256_file(path: Path, on_bytes: Callable[[int], None] | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            if on_bytes:
                on_bytes(len(chunk))
    return digest.hexdigest()


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


class DownloadOptions(TypedDict, total=False):
    """Optional ``DownloadManager`` tuning; every key has a default."""

    free_bytes: Callable[[], int] | None
    headroom: int
    max_retries: int
    clock: Callable[[], float]
    progress_interval: float


class DownloadManager:
    def __init__(self, models_dir: Path, staging_dir: Path, transport: Transport,
                 **options: Unpack[DownloadOptions]):
        self.models_dir, self.staging_dir = Path(models_dir), Path(staging_dir)
        self.transport = transport
        self._free = options.pop("free_bytes", None)
        self.headroom = options.pop("headroom", HEADROOM_BYTES)
        self.max_retries = options.pop("max_retries", 2)
        self.clock = options.pop("clock", time.monotonic)
        self.progress_interval = options.pop("progress_interval", 0.25)
        if options:
            raise TypeError(f"unexpected DownloadManager options: {sorted(options)}")

    # ------------------------------------------------------------ inventory

    def model_dir(self, model: CatalogModel) -> Path:
        return self.models_dir / model.id

    def _ledger_path(self, model: CatalogModel) -> Path:
        return self.model_dir(model) / "verified.json"

    def _ledger(self, model: CatalogModel) -> dict[str, Any]:
        try:
            return json.loads(self._ledger_path(model).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
        return digest.hexdigest()

    def verified_bytes(self, model: CatalogModel) -> dict[str, int]:
        """Bytes per file that are already verified on disk (full size, or 0)."""
        if model.release_pending:
            return {}
        ledger, out = self._ledger(model), {}
        for file in model.files:
            if not file.pinned:
                continue
            path = self.model_dir(model) / file.name
            entry = ledger.get(file.name)
            if entry and path.is_file():
                stat = path.stat()
                if entry["size"] == stat.st_size == file.size_bytes and entry["mtime_ns"] == stat.st_mtime_ns \
                        and entry["sha256"] == file.sha256:
                    out[file.name] = file.size_bytes
        return out

    def remaining_bytes(self, model: CatalogModel) -> int:
        have = self.verified_bytes(model)
        return sum(f.size_bytes for f in model.files if f.name not in have)

    def is_installed(self, model: CatalogModel) -> bool:
        if model.release_pending or not model.files:
            return False
        try:
            record = json.loads((self.model_dir(model) / "install.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        recorded_files = record.get("files")
        if not isinstance(recorded_files, dict):
            return False
        for f in model.files:
            if not f.pinned:
                return False
            path = self.model_dir(model) / f.name
            if not path.is_file() or path.stat().st_size != f.size_bytes:
                return False
            if recorded_files.get(f.name) != f.sha256:
                return False
            try:
                if self._sha256_file(path) != f.sha256:
                    return False
            except OSError:
                return False
        return True

    def disk_used(self, model: CatalogModel) -> int:
        total = 0
        for folder in (self.model_dir(model), self.staging_dir):
            if folder.is_dir():
                total += sum(p.stat().st_size for p in folder.glob("**/*") if p.is_file()
                             and (folder == self.model_dir(model) or p.name.startswith(model.id + "--")))
        return total

    def purge_staging(self, model: CatalogModel) -> None:
        for path in self.staging_dir.glob(f"{model.id}--*"):
            path.unlink(missing_ok=True)

    # ------------------------------------------------------------ download

    def _part(self, model: CatalogModel, file: ArtifactFile) -> tuple[Path, Path]:
        base = self.staging_dir / f"{model.id}--{file.name}"
        return base.with_name(base.name + ".part"), base.with_name(base.name + ".part.json")

    def _free_space(self) -> int:
        if self._free is not None:
            return self._free()
        probe = self.models_dir
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return shutil.disk_usage(probe).free

    def run(self, model: CatalogModel, cancel: CancelToken | None = None,
            emit: Callable[[dict[str, Any]], None] = lambda _e: None) -> dict[str, Any]:
        cancel = cancel or CancelToken()
        unpinned = [f.name for f in model.files if not f.pinned]
        if unpinned:
            raise DownloadError("unpinned", "this release has no verified download for: " + ", ".join(unpinned))
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.model_dir(model).mkdir(parents=True, exist_ok=True)
        have = self.verified_bytes(model)
        todo = [f for f in model.files if f.name not in have]
        total = sum(f.size_bytes for f in todo)
        already = sum(self._part(model, f)[0].stat().st_size for f in todo if self._part(model, f)[0].is_file())
        if total + self.headroom - already > self._free_space():
            raise DownloadError("disk_low", f"need about {(total - already + self.headroom) / 1024 ** 3:.1f} GB free")
        progress = _Progress(self, model, total, emit)
        for file in todo:
            progress.step(f"Downloading {file.name}")
            self._one(model, file, cancel, progress)
        _atomic_write(self.model_dir(model) / "install.json",
                      {"model": model.id, "files": {f.name: f.sha256 for f in model.files}})
        emit({"type": "done", "model_id": model.id, "bytes_total": total})
        return {"model_id": model.id, "bytes": total}

    def _one(self, model: CatalogModel, file: ArtifactFile, cancel: CancelToken, progress: _Progress) -> None:
        part, meta = self._part(model, file)
        for attempt in range(self.max_retries + 1):
            try:
                self._attempt(model, file, part, meta, cancel, progress)
                break
            except TransportError as error:
                progress.event(type="retrying" if attempt < self.max_retries else "interrupted", attempt=attempt + 1)
                if attempt >= self.max_retries:
                    raise DownloadError("interrupted", f"connection lost while downloading {file.name}") from error
        self._verify_and_activate(model, file, part, meta, progress)
        progress.finish_file(file.size_bytes)

    @staticmethod
    def _resume_offset(file: ArtifactFile, part: Path, meta: Path, identity: Any, progress: _Progress) -> int:
        """Bytes of a partial download that may be kept; a changed server identity discards them."""
        offset = part.stat().st_size if part.is_file() else 0
        if not offset:
            return 0
        try:
            old = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = None
        if old is None or old.get("url") != file.url or old.get("size") != file.size_bytes \
                or (identity.etag and old.get("etag") != identity.etag) or offset > file.size_bytes:
            progress.event(type="identity_changed", file=file.name)
            part.unlink(missing_ok=True)
            return 0
        return offset

    def _attempt(self, model: CatalogModel, file: ArtifactFile, part: Path, meta: Path, cancel: CancelToken,
                 progress: _Progress) -> None:
        identity = self.transport.identity(file.url)  # type: ignore[arg-type]
        if identity.size != file.size_bytes:
            raise DownloadError("size_mismatch", f"{file.name} on the server is {identity.size} bytes; "
                                                 f"the release says {file.size_bytes}")
        offset = self._resume_offset(file, part, meta, identity, progress)
        _atomic_write(meta, {"url": file.url, "size": file.size_bytes, "etag": identity.etag})
        progress.begin_file(offset)
        if offset == file.size_bytes:
            return
        with part.open("ab" if offset else "wb") as out:
            for chunk in self.transport.fetch(file.url, offset, identity.etag):  # type: ignore[arg-type]
                if cancel.cancelled:
                    raise DownloadCancelled()
                out.write(chunk)
                progress.add(len(chunk))
            out.flush()
            os.fsync(out.fileno())
        if cancel.cancelled:
            raise DownloadCancelled()

    def _verify_and_activate(self, model: CatalogModel, file: ArtifactFile, part: Path, meta: Path,
                             progress: _Progress) -> None:
        progress.step(f"Checking {file.name}")
        size = part.stat().st_size if part.is_file() else -1
        digest = sha256_file(part) if size == file.size_bytes else None
        if digest != file.sha256:
            part.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
            raise DownloadError("corrupt", f"{file.name} did not match its checksum and was removed")
        final = self.model_dir(model) / file.name
        os.replace(part, final)  # atomic activation of this file
        meta.unlink(missing_ok=True)
        ledger = self._ledger(model)
        stat = final.stat()
        ledger[file.name] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": file.sha256}
        _atomic_write(self._ledger_path(model), ledger)


class _Progress:
    """Turns byte counts into honest events: done/total, measured speed, remaining time."""

    def __init__(self, manager: DownloadManager, model: CatalogModel, total: int, emit: Callable[[dict], None]):
        self.m, self.model, self.total, self._emit = manager, model, total, emit
        self.done = 0  # bytes of this run's files on disk, including a resumed prefix
        self.finished = 0  # bytes of files already completed in this run
        self._started = manager.clock()
        self._session_bytes = 0
        self._last = -1e9

    def event(self, **fields: Any) -> None:
        self._emit(fields)

    def step(self, label: str) -> None:
        self._emit({"type": "step", "step": label})

    def begin_file(self, offset: int) -> None:
        self.done = min(self.finished + offset, self.total)
        self._publish(force=True)

    def finish_file(self, size: int) -> None:
        self.finished += size
        self.done = min(self.finished, self.total)
        self._publish(force=True)

    def add(self, count: int) -> None:
        self.done += count
        self._session_bytes += count
        self._publish()

    def _publish(self, force: bool = False) -> None:
        now = self.m.clock()
        if not force and now - self._last < self.m.progress_interval:
            return
        self._last = now
        elapsed = max(now - self._started, 1e-6)
        speed = self._session_bytes / elapsed if self._session_bytes else 0.0
        left = max(self.total - self.done, 0)
        self._emit({"type": "progress", "bytes_done": self.done, "bytes_total": self.total,
                    "speed_bps": int(speed), "eta_s": round(left / speed) if speed else None})
