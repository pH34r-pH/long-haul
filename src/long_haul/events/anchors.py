"""Anchor sinks: where an event log's trusted head checkpoint is kept.

A hash chain proves only that a log is self-consistent.  Rewriting history and re-chaining every record, or truncating the
tail, yields another self-consistent log.  Detecting either needs a *checkpoint stored where the log's writer cannot
silently rewrite it*.  ``EventStore(path, anchor_sink=...)`` records the head after every committed append and verifies
every full replay against the latest recorded head.

Trust boundary (read this before relying on it): a sink protects exactly as far as its medium is out of an attacker's reach.
``FileAnchorSink`` next to the log protects against accidental truncation, restoring an old copy of the log, and tools that
edit the log but not the anchor; it does *not* stop someone who can write both files.  For that, implement ``AnchorSink``
over a medium with its own access control (a remote append-only service, a separate host, a signing service), or give
``FileAnchorSink`` a ``key`` held outside the log directory so the anchor cannot be forged by someone who lacks it.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import tempfile
from pathlib import Path
from typing import Protocol, runtime_checkable

from .integrity import ChainCheckpoint, ReplayDiagnostic, ReplayError


@runtime_checkable
class AnchorSink(Protocol):
    """Durable storage for the latest trusted checkpoint of one log."""

    def latest(self) -> ChainCheckpoint | None:
        """The most recently recorded checkpoint, or ``None`` when nothing was recorded."""

    def record(self, checkpoint: ChainCheckpoint) -> None:
        """Durably record ``checkpoint`` (a head that is at or ahead of everything recorded before)."""


class AnchorError(ReplayError):
    """The anchor could not be read, trusted, or updated."""


def _canonical(fields: dict[str, object]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


class FileAnchorSink:
    """A checkpoint kept in one small JSON file, replaced atomically and never moved backwards.

    With ``key`` the file carries an HMAC-SHA256 tag, so changing it without the key is detected.
    """

    def __init__(self, path: str | Path, *, key: bytes | None = None) -> None:
        self.path = Path(path)
        self.key = key

    def _fail(self, reason: str) -> AnchorError:
        return AnchorError(ReplayDiagnostic(str(self.path), 0, 0, reason))

    def _tag(self, fields: dict[str, object]) -> str:
        assert self.key is not None
        return hmac.new(self.key, _canonical(fields), hashlib.sha256).hexdigest()

    def latest(self) -> ChainCheckpoint | None:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            doc = json.loads(raw)
            fields = {k: doc[k] for k in ("log_id", "seq", "head_hash", "event_count")}
            tag = doc.get("mac")
            if not (
                isinstance(fields["log_id"], str)
                and isinstance(fields["head_hash"], str)
                and type(fields["seq"]) is int
                and type(fields["event_count"]) is int
                and fields["seq"] >= 0
            ):
                raise ValueError("wrong field types")
        except (ValueError, KeyError, TypeError) as exc:
            raise self._fail(f"anchor file is unreadable: {exc}") from exc
        if self.key is not None and not (isinstance(tag, str) and hmac.compare_digest(tag, self._tag(fields))):
            raise self._fail("anchor authentication failed: the anchor file was changed or is not keyed")
        return ChainCheckpoint(**fields)  # type: ignore[arg-type]

    def record(self, checkpoint: ChainCheckpoint) -> None:
        current = self.latest()
        if current is not None and current.log_id == checkpoint.log_id and current.seq > checkpoint.seq:
            raise self._fail(f"refusing to move the anchor backwards: recorded seq {current.seq} > {checkpoint.seq}")
        fields: dict[str, object] = {
            "log_id": checkpoint.log_id,
            "seq": checkpoint.seq,
            "head_hash": checkpoint.head_hash,
            "event_count": checkpoint.event_count,
        }
        doc = dict(fields)
        if self.key is not None:
            doc["mac"] = self._tag(fields)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(json.dumps(doc, sort_keys=True).encode("ascii") + b"\n")
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_name, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
            raise
        _fsync_directory(self.path.parent)


def _fsync_directory(directory: Path) -> None:
    """Make the rename durable on POSIX; Windows has no directory fsync and the replace is already atomic there."""
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
