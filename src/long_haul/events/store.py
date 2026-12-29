"""Small append-only JSONL event store with streaming replay, locking, and hash-chain integrity."""
from __future__ import annotations

import json
import math
import os
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

from ..ephemeral import (
    AttemptStatus,
    AttemptTermination,
    MissionRun,
    MissionRunStatus,
    ResourceLease,
    WorkAttempt,
)
from ..jsonl import append_utf8_jsonl_line
from ..models import Competence, CrewMember, Embodiment, Vessel
from .anchors import AnchorError, AnchorSink, _fsync_directory
from .integrity import (
    SUPPORTED_SCHEMA_VERSION,
    ChainCheckpoint,
    ConcurrencyConflict,
    MalformedPayload,
    QuarantinedRecord,
    ReplayDiagnostic,
    ReplayError,
    ReplayResult,
    StaleCheckpoint,
    compute_event_hash,
    exclusive_file_lock,
    genesis_hash,
    iter_jsonl_spans,
    verify_chain_records,
    verify_chain_suffix,
)
from .rust_scanner import (
    active_backend,
    scan_log_rust,
    verify_head_rust,
)

EventType = Literal[
    "observation", "self_report", "inference", "unknown", "request", "decision", "decision_lifecycle", "objection_lifecycle",
    "embodiment_change", "competence_update", "rupture", "repair",
    "resource_admitted", "resource_lease_renewed", "resource_disappeared",
    "work_contract_created", "work_attempt_started", "work_attempt_completed",
    "work_attempt_interrupted", "work_attempt_timed_out", "work_evidence",
    "work_disposition", "work_fact", "work_constraint", "work_subgoal",
    "work_failure", "work_failure_resolved", "work_artifact_verified", "work_repository_context",
    "evaluation_started", "evaluation_evidence", "evaluation_regression",
    "work_progress_intervention", "work_attempt_handed_back",
    "work_supervisor_decision",
]
KNOWN_EVENT_TYPES: frozenset[str] = frozenset(get_args(EventType))


class Event(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    event_type: EventType
    actor: str | None = None
    source: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    schema_version: int = SUPPORTED_SCHEMA_VERSION
    log_id: str | None = None
    seq: int | None = None
    prev_hash: str | None = None
    event_hash: str | None = None


def _classify_parsed_record(
    path: Path,
    line_no: int,
    offset: int,
    text: str,
    parsed: dict[str, Any],
) -> tuple[Event | None, QuarantinedRecord | None]:
    raw_type = parsed.get("event_type")
    schema_version = parsed.get("schema_version", SUPPORTED_SCHEMA_VERSION)
    event_id = str(parsed.get("id")) if parsed.get("id") is not None else None
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        raise ReplayError(ReplayDiagnostic(str(path), line_no, offset, "invalid schema_version type", event_id))
    if schema_version != SUPPORTED_SCHEMA_VERSION:
        reason = f"unsupported schema_version {schema_version} (supported: {SUPPORTED_SCHEMA_VERSION})"
        return None, QuarantinedRecord(line_no, offset, text, parsed, reason)
    if not isinstance(raw_type, str) or raw_type not in KNOWN_EVENT_TYPES:
        reason = f"unknown event_type: {raw_type!r}"
        return None, QuarantinedRecord(line_no, offset, text, parsed, reason)
    try:
        event = Event.model_validate(parsed)
    except ValidationError as exc:
        raise ReplayError(
            ReplayDiagnostic(str(path), line_no, offset, f"invalid event record: {exc.errors()[0]['msg']}", event_id, raw_type, schema_version)
        ) from exc
    # A record the fold can never apply would make every later replay fail and cannot be rewritten (the log is
    # append-only), so it is preserved under the chain but given no authority, like an unknown event type.
    reason = unapplicable_reason(event)
    if reason is not None:
        return None, QuarantinedRecord(line_no, offset, text, parsed, f"unapplicable payload for {event.event_type}: {reason}")
    return event, None


def _lossy_reason(value: Any, where: str = "payload") -> str | None:
    """Why JSON would silently change ``value`` (NaN/Infinity become null, non-string keys become strings)."""
    if isinstance(value, float) and not math.isfinite(value):
        return f"{where} holds a non-finite float, which JSON cannot represent"
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                return f"{where} has the non-string key {key!r}, which JSON would rewrite as text"
            reason = _lossy_reason(item, f"{where}.{key}")
            if reason is not None:
                return reason
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            reason = _lossy_reason(item, f"{where}[{index}]")
            if reason is not None:
                return reason
    return None


@dataclass(frozen=True)
class _Head:
    """What a verified prefix of a hash-chained log reduces to: all an appender needs to know about the past."""

    size: int  # bytes of the log covered by the verification
    seq: int
    head_hash: str
    log_id: str

    def checkpoint(self) -> ChainCheckpoint:
        return ChainCheckpoint(self.log_id, self.seq, self.head_hash, self.seq, self.size)


class _Unconditional:
    """Marks ``append`` as unconditional (as opposed to compare-and-append with ``expected=None`` meaning "empty")."""

    def __repr__(self) -> str:
        return "ANY_HEAD"


ANY_HEAD = _Unconditional()


class EventStore:
    def __init__(
        self,
        path: str | Path,
        *,
        lock_timeout_s: float = 5.0,
        chain_integrity: bool = True,
        anchor_sink: AnchorSink | None = None,
    ) -> None:
        self.path = Path(path)
        self.lock_timeout_s = lock_timeout_s
        self.chain_integrity = chain_integrity
        self.anchor_sink = anchor_sink
        # The verified head carried between appends.  It is read and written only while holding the file lock, and it
        # is an optimisation, never an authority: anything that does not match it falls back to a full verification.
        self._head: _Head | None = None
        #: Where the most recent ``recover_torn_tail`` preserved the original bytes.
        self.last_recovery_backup: Path | None = None

    # ------------------------------------------------------------------ scanning
    def _consume(
        self, lines: Iterable[tuple[int, int, int, str, bool, bool]], result: ReplayResult
    ) -> tuple[list[tuple[int, int, dict[str, Any]]], int | None]:
        """Parse and classify records into ``result``.

        Returns the parsed records and the byte offset just past the last line consumed (``None`` when there was none).
        An unterminated final line that is not JSON is recorded as ``result.incomplete_tail`` and is not consumed.
        """
        parsed_records: list[tuple[int, int, dict[str, Any]]] = []
        end_offset: int | None = None
        for line_no, offset, end, text, ended_with_nl, is_last in lines:
            if not text.strip():
                end_offset = end
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                diag = ReplayDiagnostic(str(self.path), line_no, offset, f"malformed JSON: {exc.msg}")
                if is_last and not ended_with_nl:
                    result.incomplete_tail = diag
                    break
                raise ReplayError(diag) from exc
            if not isinstance(parsed, dict):
                raise ReplayError(ReplayDiagnostic(str(self.path), line_no, offset, "event record must be a JSON object"))
            parsed_records.append((line_no, offset, parsed))
            event, quarantined = _classify_parsed_record(self.path, line_no, offset, text, parsed)
            if quarantined is not None:
                result.quarantined.append(quarantined)
                result.diagnostics.append(
                    ReplayDiagnostic(
                        str(self.path), line_no, offset, quarantined.reason,
                        event_id=str(parsed.get("id")) if parsed.get("id") is not None else None,
                        raw_type=str(parsed.get("event_type")) if parsed.get("event_type") is not None else None,
                        schema_version=parsed.get("schema_version") if isinstance(parsed.get("schema_version"), int) else None,
                    )
                )
            elif event is not None:
                result.events.append(event)
            end_offset = end
        return parsed_records, end_offset

    def _scan_unlocked_python(
        self, *, anchor: ChainCheckpoint | None = None
    ) -> tuple[ReplayResult, list[tuple[int, int, dict[str, Any]]]]:
        result = ReplayResult()
        parsed_records, end_offset = self._consume(iter_jsonl_spans(self.path), result)
        if anchor is None and self.anchor_sink is not None:
            anchor = self.anchor_sink.latest()
        status, checkpoint = verify_chain_records(self.path, parsed_records, anchor=anchor)
        result.integrity_status = status
        if checkpoint is not None and parsed_records and end_offset is not None:
            checkpoint = replace(checkpoint, offset=end_offset)
        result.checkpoint = checkpoint
        return result, parsed_records

    def _scan_unlocked_rust(
        self,
        *,
        anchor: ChainCheckpoint | None = None,
        since: ChainCheckpoint | None = None,
        out_raw_lines: list[str] | None = None,
    ) -> tuple[ReplayResult, list[tuple[int, int, dict[str, Any]]]] | None:
        pending_anchor_error: Exception | None = None
        resolved_anchor = anchor
        if resolved_anchor is None and self.anchor_sink is not None:
            try:
                resolved_anchor = self.anchor_sink.latest()
            except Exception as exc:  # noqa: BLE001 — preserve record-error-before-anchor precedence
                pending_anchor_error = exc
        resp = scan_log_rust(
            self.path,
            include_records=True,
            anchor=resolved_anchor,
            since=since,
        )
        if resp.status == "unsupported_edge_case":
            return None
        result = ReplayResult()
        parsed_records, _consumed_end = self._consume(resp.records, result)
        end_offset = resp.end_offset
        if resp.incomplete_tail is not None:
            result.incomplete_tail = resp.incomplete_tail
        if resp.parse_error is not None:
            raise ReplayError(resp.parse_error)
        if pending_anchor_error is not None:
            raise pending_anchor_error
        if resp.chain_error is not None:
            if resp.chain_error_kind == "stale_checkpoint":
                raise StaleCheckpoint(resp.chain_error)
            raise ReplayError(resp.chain_error)
        result.integrity_status = resp.integrity_status
        checkpoint = resp.checkpoint
        if checkpoint is not None and parsed_records and end_offset is not None:
            checkpoint = replace(checkpoint, offset=end_offset)
        result.checkpoint = checkpoint
        if out_raw_lines is not None:
            out_raw_lines.extend(text + "\n" for _line_no, _offset, _end, text, _ended_with_nl, _is_last in resp.records)
        return result, parsed_records

    def _scan_unlocked(self, *, anchor: ChainCheckpoint | None = None) -> tuple[ReplayResult, list[tuple[int, int, dict[str, Any]]]]:
        if active_backend(self.path) == "rust":
            rust_result = self._scan_unlocked_rust(anchor=anchor)
            if rust_result is not None:
                return rust_result
        return self._scan_unlocked_python(anchor=anchor)

    def _read_record_ending_at(self, end: int) -> dict[str, Any] | None:
        """Parse the record whose line ends at byte ``end`` (its terminator is optional), or None if it cannot be read."""
        if end <= 0:
            return None
        try:
            with self.path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                position = min(end, handle.tell())
                buffer = b""
                body = b""
                while position > 0:
                    step = min(65536, position)
                    position -= step
                    handle.seek(position)
                    buffer = handle.read(step) + buffer
                    body = buffer.rstrip(b"\r\n")
                    newline = body.rfind(b"\n")
                    if newline >= 0:
                        body = body[newline + 1:]
                        break
            record = json.loads(body.decode("utf-8"))
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    def _is_head_record(self, rec_end: int, seq: int, head_hash: str, log_id: str) -> bool:
        if active_backend(self.path, head_only=True) == "rust":
            matched = verify_head_rust(self.path, offset=rec_end, seq=seq, head_hash=head_hash, log_id=log_id)
            if matched is not None:
                return matched
        record = self._read_record_ending_at(rec_end)
        return (
            record is not None
            and record.get("seq") == seq
            and record.get("log_id") == log_id
            and record.get("event_hash") == head_hash
            and compute_event_hash(record) == head_hash
        )

    def _warm_head(self, head: _Head) -> _Head | None:
        """Re-establish ``head`` in time proportional to what was appended since, or None if that is not safe.

        Safe means: the file did not shrink, the head record is byte-for-byte what was verified, and every record after
        it extends the chain.  The prefix before the head record is *assumed* unchanged since it was verified (see
        ``verify_chain`` for a full check).  Any doubt returns None and the caller does the full scan, which raises
        the authoritative, correctly numbered diagnostic.
        """
        try:
            size = self.path.stat().st_size
            if size < head.size or not self._is_head_record(head.size, head.seq, head.head_hash, head.log_id):
                return None
            if size == head.size:
                return head
            result = ReplayResult()
            if active_backend(self.path, offset=head.size) == "rust":
                resp = scan_log_rust(
                    self.path,
                    start_offset=head.size,
                    include_records=True,
                    suffix_from=head.checkpoint(),
                )
                if resp.status != "unsupported_edge_case":
                    if resp.incomplete_tail is not None or resp.parse_error is not None or resp.chain_error is not None:
                        return None
                    records, _consumed_end = self._consume(resp.records, result)
                    end_offset = resp.end_offset
                    if end_offset is None:
                        return None
                    if not records:  # only blank lines were added
                        return replace(head, size=end_offset)
                    if resp.checkpoint is None:
                        return None
                    return _Head(end_offset, resp.checkpoint.seq, resp.checkpoint.head_hash, resp.checkpoint.log_id)
            records, end_offset = self._consume(iter_jsonl_spans(self.path, start_offset=head.size), result)
            if result.incomplete_tail is not None or end_offset is None:
                return None
            if not records:  # only blank lines were added
                return replace(head, size=end_offset)
            checkpoint = verify_chain_suffix(self.path, records, head.checkpoint())
            return _Head(end_offset, checkpoint.seq, checkpoint.head_hash, checkpoint.log_id)
        except (ReplayError, OSError):
            return None

    def _locked_head(self, verified: tuple[ReplayResult, list[tuple[int, int, dict[str, Any]]]] | None = None) -> tuple[_Head | None, bool]:
        """The verified head of the log and whether the log has any record.  The caller holds the file lock.

        A log with records but no head is a legacy unchained log.  Raises ``ReplayError`` for corruption and for a
        torn tail (which only ``recover_torn_tail`` may remove).
        """
        if verified is None and self.chain_integrity and self._head is not None:
            warm = self._warm_head(self._head)
            if warm is not None:
                self._head = warm
                return warm, True
        existing, parsed_records = verified if verified is not None else self._scan_unlocked()
        if existing.incomplete_tail is not None:
            raise ReplayError(existing.incomplete_tail)
        checkpoint = existing.checkpoint
        head: _Head | None = None
        if self.chain_integrity and checkpoint is not None and parsed_records and checkpoint.offset is not None:
            head = _Head(checkpoint.offset, checkpoint.seq, checkpoint.head_hash, checkpoint.log_id)
        self._head = head
        return head, bool(parsed_records)

    # ------------------------------------------------------------------ appending
    def _prepare(self, event: Event) -> None:
        """Refuse an event that could not be stored faithfully or that the fold could never apply."""
        problem = _lossy_reason(event.payload)
        if problem is None:
            try:
                replayed = Event.model_validate(json.loads(event.model_dump_json()))
            except Exception as exc:
                raise ReplayError(
                    ReplayDiagnostic(str(self.path), 0, 0, f"unserialisable event: {type(exc).__name__}", event.id, event.event_type, event.schema_version)
                ) from exc
            problem = unapplicable_reason(replayed)
            if problem is not None:
                problem = f"unapplicable payload for {event.event_type}: {problem}"
        if problem is not None:
            raise MalformedPayload(
                ReplayDiagnostic(str(self.path), 0, 0, problem, event.id, event.event_type, event.schema_version)
            )

    def _seal(self, event: Event, head: _Head | None, nonempty: bool) -> tuple[Event, str]:
        record = event.model_copy(deep=True)
        if self.chain_integrity and (head is not None or not nonempty):
            if head is not None:
                log_id, next_seq, prev_hash = head.log_id, head.seq + 1, head.head_hash
            else:
                log_id = str(uuid4())
                next_seq, prev_hash = 1, genesis_hash(log_id)
            record.log_id = log_id
            record.seq = next_seq
            record.prev_hash = prev_hash
            record.event_hash = None
            record.event_hash = compute_event_hash(json.loads(record.model_dump_json()))
        # else: an existing legacy unchained log keeps its compatibility; history is never rewritten.
        return record, record.model_dump_json() + "\n"

    def _ends_unterminated(self) -> bool:
        try:
            with self.path.open("rb") as handle:
                if handle.seek(0, os.SEEK_END) == 0:
                    return False
                handle.seek(-1, os.SEEK_END)
                return handle.read(1) != b"\n"
        except FileNotFoundError:
            return False

    def _require_head(self, expected: ChainCheckpoint | None, head: _Head | None, nonempty: bool) -> None:
        if not self.chain_integrity or (nonempty and head is None):
            raise ReplayError(ReplayDiagnostic(str(self.path), 0, 0, "compare-and-append requires a hash-chained log"))
        have = None if head is None else (head.seq, head.head_hash, head.log_id)
        want = None if expected is None else (expected.seq, expected.head_hash, expected.log_id)
        if have != want:
            raise ConcurrencyConflict(
                ReplayDiagnostic(
                    str(self.path), 0, 0,
                    f"log head moved: expected seq {None if want is None else want[0]}, found seq {None if have is None else have[0]}",
                )
            )

    def _anchor(self, head: _Head) -> None:
        if self.anchor_sink is None:
            return
        try:
            self.anchor_sink.record(head.checkpoint())
        except Exception as exc:
            raise AnchorError(
                ReplayDiagnostic(str(self.path), 0, 0, f"anchor update failed (the event IS committed at seq {head.seq}): {exc}")
            ) from exc

    def _validated_history(self, event: Event) -> tuple[ReplayResult, list[tuple[int, int, dict[str, Any]]]]:
        existing, parsed_records = self._scan_unlocked()
        if existing.incomplete_tail is not None:
            raise ReplayError(existing.incomplete_tail)
        # Quarantined records (an unknown future event type, an unsupported schema version, an
        # unapplicable payload) are preserved without authority and are already excluded from the
        # fold.  Their presence must not brick a new, well-formed transition written by an older
        # build, so the authority-bearing append paths validate against the fold, not the raw log.
        if any(item.id == event.id for item in existing.events):
            raise ValueError("duplicate event identity")
        if any(q.parsed.get("id") == event.id for q in existing.quarantined):
            raise ValueError("duplicate event identity")
        return existing, parsed_records

    def append_validated(self, event: Event, validate: Callable[[list[Event], Event], None]) -> Event:
        """Validate with full history under the writer lock; policy must be trusted."""
        return self._append(event, ANY_HEAD, validate)

    def append(self, event: Event, *, expected: ChainCheckpoint | None | _Unconditional = ANY_HEAD) -> Event:
        return self._append(event, expected, None)

    def _append(self, event: Event, expected: ChainCheckpoint | None | _Unconditional,
                validate: Callable[[list[Event], Event], None] | None) -> Event:
        """Durably append ``event`` and return it as stored, with its chain fields.

        With ``expected`` the append is conditional (compare-and-append): it commits only if the log head still is the
        checkpoint the caller observed (``None`` meaning an empty log) and otherwise raises ``ConcurrencyConflict``.
        That is the primitive that makes a read-validate-append command atomic with respect to other writers.

        A record is committed when its terminating newline is written.  If a crash or an editor left a complete,
        verifying final record without its terminator, that record is committed by this append (a newline is written
        before the new record), never fused with it.  A torn (non-JSON) tail still fails closed.
        """
        if event.schema_version != SUPPORTED_SCHEMA_VERSION:
            raise ReplayError(
                ReplayDiagnostic(str(self.path), 0, 0, f"cannot append unsupported schema_version {event.schema_version}", event.id)
            )
        self._prepare(event)
        with exclusive_file_lock(self.path, timeout_s=self.lock_timeout_s):
            verified = self._validated_history(event) if validate is not None else None
            head, nonempty = self._locked_head(verified)
            if not isinstance(expected, _Unconditional):
                self._require_head(expected, head, nonempty)
            record, serialized = self._seal(event, head, nonempty)
            if validate is not None:
                validate(verified[0].events, record)
                if record.model_dump_json() + "\n" != serialized:
                    raise ValueError("validator mutated candidate event")
            newly_created = not self.path.exists()
            try:
                append_text = ("\n" if self._ends_unterminated() else "") + serialized
                size = append_utf8_jsonl_line(self.path, append_text)
            except OSError as exc:
                raise ReplayError(ReplayDiagnostic(str(self.path), 0, 0, f"durable append failed: {exc}", record.id)) from exc
            if newly_created:
                # Persist the new log inode's directory entry so a crash right after the
                # first append cannot lose the dentry.  Symmetric with the anchor sink.
                _fsync_directory(self.path.parent)
            if record.event_hash is not None and record.log_id is not None and record.seq is not None:
                self._head = _Head(size, record.seq, record.event_hash, record.log_id)
                self._anchor(self._head)
            else:
                self._head = None
            return record

    def append_if(self, event: Event, expected: ChainCheckpoint | None) -> Event:
        """Compare-and-append: ``append(event, expected=expected)``."""
        return self.append(event, expected=expected)

    # ------------------------------------------------------------------ reading
    def read_replay(self, *, strict: bool = False, anchor: ChainCheckpoint | None = None) -> ReplayResult:
        """Stream and verify the log without mutating it.

        When ``strict=True``, any torn tail, unknown event type, or unsupported
        schema version raises ``ReplayError``.
        """
        result, _ = self._scan_unlocked(anchor=anchor)
        if strict:
            if result.incomplete_tail is not None:
                raise ReplayError(result.incomplete_tail)
            if result.diagnostics:
                raise ReplayError(result.diagnostics[0])
        return result

    def read_since(self, since: ChainCheckpoint | None, *, strict: bool = True) -> ReplayResult:
        """The events after ``since``, verified to extend it, in time proportional to how many there are.

        ``since=None`` reads the whole log.  ``result.checkpoint`` is the new head to pass next time.  Raises
        ``StaleCheckpoint`` when ``since`` is not a prefix of the log (it was truncated, rewritten or replaced), and
        ``ReplayError`` for corruption, exactly as ``read_replay`` does.
        """
        if since is None:
            return self.read_replay(strict=strict)
        result = self._read_since_fast(since)
        if result is None:
            result = self._read_since_full(since)
        if strict:
            if result.incomplete_tail is not None:
                raise ReplayError(result.incomplete_tail)
            if result.diagnostics:
                raise ReplayError(result.diagnostics[0])
        return result

    def _read_since_fast(self, since: ChainCheckpoint) -> ReplayResult | None:
        if since.offset is None:
            return None
        try:
            if self.path.stat().st_size < since.offset:
                return None
            if not self._is_head_record(since.offset, since.seq, since.head_hash, since.log_id):
                return None
            result = ReplayResult(integrity_status="locally_consistent_unanchored")
            if active_backend(self.path, offset=since.offset) == "rust":
                resp = scan_log_rust(
                    self.path,
                    start_offset=since.offset,
                    include_records=True,
                    suffix_from=since,
                )
                if resp.status != "unsupported_edge_case":
                    if resp.parse_error is not None or resp.chain_error is not None:
                        return None
                    records, _consumed_end = self._consume(resp.records, result)
                    end_offset = resp.end_offset
                    if resp.incomplete_tail is not None:
                        result.incomplete_tail = resp.incomplete_tail
                    end = since.offset if end_offset is None else max(end_offset, since.offset)
                    if records and resp.checkpoint is not None:
                        result.checkpoint = replace(resp.checkpoint, offset=end)
                    else:
                        result.checkpoint = replace(since, offset=end)
                    return result
            records, end_offset = self._consume(iter_jsonl_spans(self.path, start_offset=since.offset), result)
            end = since.offset if end_offset is None else max(end_offset, since.offset)
            if records:
                result.checkpoint = replace(verify_chain_suffix(self.path, records, since), offset=end)
            else:
                result.checkpoint = replace(since, offset=end)
            return result
        except (ReplayError, OSError):
            return None

    def _read_since_full(self, since: ChainCheckpoint) -> ReplayResult:
        if active_backend(self.path) == "rust":
            rust_result = self._scan_unlocked_rust(since=since)
            if rust_result is not None:
                full, _parsed_records = rust_result
                newer = {q.offset for q in full.quarantined if (q.parsed.get("seq") or 0) > since.seq}
                return ReplayResult(
                    events=[e for e in full.events if (e.seq or 0) > since.seq],
                    quarantined=[q for q in full.quarantined if q.offset in newer],
                    incomplete_tail=full.incomplete_tail,
                    diagnostics=[d for d in full.diagnostics if d.offset in newer],
                    integrity_status=full.integrity_status,
                    checkpoint=full.checkpoint,
                )
        full, parsed_records = self._scan_unlocked_python()
        try:
            verify_chain_records(self.path, parsed_records, anchor=since)
        except ReplayError as exc:  # the chain itself verified above, so this is "since is not a prefix"
            raise StaleCheckpoint(exc.diagnostic) from exc
        newer = {q.offset for q in full.quarantined if (q.parsed.get("seq") or 0) > since.seq}
        return ReplayResult(
            events=[e for e in full.events if (e.seq or 0) > since.seq],
            quarantined=[q for q in full.quarantined if q.offset in newer],
            incomplete_tail=full.incomplete_tail,
            diagnostics=[d for d in full.diagnostics if d.offset in newer],
            integrity_status=full.integrity_status,
            checkpoint=full.checkpoint,
        )

    def verify_chain(self, *, anchor: ChainCheckpoint | None = None) -> ReplayResult:
        return self.read_replay(strict=False, anchor=anchor)

    def checkpoint(self) -> ChainCheckpoint | None:
        return self.read_replay(strict=False).checkpoint

    def current_checkpoint(self) -> ChainCheckpoint | None:
        """Return the verified current head, reusing the incremental append head when possible."""
        with exclusive_file_lock(self.path, timeout_s=self.lock_timeout_s):
            head, _ = self._locked_head()
            return None if head is None else head.checkpoint()

    def _preserve_bytes(self, requested: Path) -> Path:
        """Copy the log to ``requested``, or to the first free numbered sibling; never overwrite evidence."""
        number = 0
        while True:
            target = requested if number == 0 else requested.with_name(f"{requested.name}.{number}")
            try:
                with target.open("xb") as backup, self.path.open("rb") as source:
                    shutil.copyfileobj(source, backup)
                    backup.flush()
                    os.fsync(backup.fileno())  # the evidence is durable before the log's own bytes are removed
                return target
            except FileExistsError:
                number += 1

    def recover_torn_tail(self, *, backup_path: Path | None = None) -> ReplayDiagnostic | None:
        """Explicitly truncate an unterminated torn trailing fragment after preserving original bytes.

        The backup is never overwritten: a second incident, or one that reuses ``backup_path``, is kept under a numbered
        name and ``last_recovery_backup`` names where this one went.
        """
        with exclusive_file_lock(self.path, timeout_s=self.lock_timeout_s):
            result, _ = self._scan_unlocked()
            if result.incomplete_tail is None:
                return None
            backup = self._preserve_bytes(backup_path or self.path.with_suffix(self.path.suffix + ".damaged"))
            with self.path.open("r+b") as handle:
                handle.truncate(result.incomplete_tail.offset)
                handle.flush()
                os.fsync(handle.fileno())
            self._head = None
            self.last_recovery_backup = backup
            return result.incomplete_tail

    def events(self, *, strict: bool = True) -> list[Event]:
        return list(self.read_replay(strict=strict).events)

    def export_jsonl(self) -> str:
        """The committed records exactly as stored and in log order, so the export verifies like the log itself."""
        if active_backend(self.path) == "rust":
            raw_lines: list[str] = []
            rust_result = self._scan_unlocked_rust(out_raw_lines=raw_lines)
            if rust_result is not None:
                return "".join(raw_lines)
        replay = self.read_replay(strict=False)
        lines: list[str] = []
        for _line_no, _offset, _end, text, ended_with_nl, is_last in iter_jsonl_spans(self.path):
            if not text.strip() or (is_last and not ended_with_nl and replay.incomplete_tail is not None):
                continue  # blank, or a torn fragment that was never committed
            lines.append(text + "\n")
        return "".join(lines)


class FleetState(BaseModel):
    crew: dict[str, CrewMember] = Field(default_factory=dict)
    ruptures: list[dict[str, Any]] = Field(default_factory=list)
    vessels: dict[str, Vessel] = Field(default_factory=dict)
    unavailable_vessels: dict[str, str] = Field(default_factory=dict)
    attempts: dict[str, WorkAttempt] = Field(default_factory=dict)
    missions: dict[str, MissionRun] = Field(default_factory=dict)


    def active_vessels(self, now: datetime | None = None) -> list[Vessel]:
        """Return vessels admitted and currently covered by their lease."""
        instant = now or datetime.now(UTC)
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("fleet snapshots require a timezone-aware time")
        return [
            vessel for vessel in self.vessels.values()
            if vessel.id not in self.unavailable_vessels
            and (vessel.lease is None or vessel.lease.active(instant))
        ]


def _mission(state: FleetState, mission_id: str) -> MissionRun:
    if mission_id not in state.missions:
        state.missions[mission_id] = MissionRun(mission_id=mission_id)
    return state.missions[mission_id]


def _diagnostic(event: Event, reason: str) -> ReplayDiagnostic:
    return ReplayDiagnostic("<replay>", 0, 0, f"{event.event_type} payload cannot be applied: {reason}", event.id, event.event_type, event.schema_version)


def _crew_id(state: FleetState, event: Event) -> str:
    """The crew member an event refers to.  An id that is not text is a defect of the record; a text id that the
    history does not contain is contextual (it may be in the caller's initial crew), so it is a plain ReplayError."""
    crew_id = event.payload.get("crew_id")
    reason = f"{event.event_type} references unknown crew member: {crew_id!r}"
    diagnostic = ReplayDiagnostic("<replay>", 0, 0, reason, event.id, event.event_type, event.schema_version)
    if not isinstance(crew_id, str):
        raise MalformedPayload(diagnostic)
    if crew_id not in state.crew:
        raise ReplayError(diagnostic)
    return crew_id


def _interruption_reason(value: str) -> AttemptTermination:
    reason = AttemptTermination(value)
    if reason is AttemptTermination.EXECUTION_TIMEOUT:
        raise ValueError("execution timeouts require a work_attempt_timed_out event")
    return reason


def _mission_status(state: FleetState, mission: MissionRun) -> MissionRunStatus:
    """A function of the *set* of the mission's attempt outcomes, not of the order they ended in.

    ACTIVE while any attempt runs; otherwise COMPLETED once any attempt completed (completion is not forgotten because
    a different attempt was lost afterwards); otherwise REPLAN_REQUIRED.
    """
    attempts = [state.attempts[attempt_id] for attempt_id in mission.attempt_ids if attempt_id in state.attempts]
    if any(attempt.status is AttemptStatus.RUNNING for attempt in attempts):
        return MissionRunStatus.ACTIVE
    if any(attempt.status is AttemptStatus.COMPLETED for attempt in attempts):
        return MissionRunStatus.COMPLETED
    return MissionRunStatus.REPLAN_REQUIRED


def _end_attempt(
    state: FleetState,
    attempt_id: str,
    *,
    event: Event,
    status: AttemptStatus,
    termination: AttemptTermination | None,
) -> None:
    attempt = state.attempts.get(attempt_id)
    if attempt is None or attempt.status is not AttemptStatus.RUNNING:
        return
    attempt.status = status
    attempt.termination = termination
    attempt.ended_at = event.timestamp
    attempt.end_event_id = event.id
    mission = _mission(state, attempt.mission_id)
    mission.active_attempt_ids = [value for value in mission.active_attempt_ids if value != attempt_id]
    mission.status = _mission_status(state, mission)


def _apply_embodiment_change(state: FleetState, event: Event) -> None:
    crew_id = _crew_id(state, event)
    member = state.crew[crew_id]
    embodiment = Embodiment.model_validate(event.payload["embodiment"])
    generation = event.payload.get("generation", member.generation + 1)
    if isinstance(generation, bool) or not isinstance(generation, int):
        raise MalformedPayload(_diagnostic(event, f"generation must be an integer, got {type(generation).__name__}"))
    member.embodiment = embodiment
    member.generation = generation


def _apply_competence_update(state: FleetState, event: Event) -> None:
    crew_id = _crew_id(state, event)
    state.crew[crew_id].competence = [Competence.model_validate(item) for item in event.payload["competence"]]


def _apply_rupture(state: FleetState, event: Event) -> None:
    state.ruptures.append(event.payload)


def _apply_repair(state: FleetState, event: Event) -> None:
    rupture_id = event.payload.get("rupture_id")
    state.ruptures = [rupture for rupture in state.ruptures if rupture.get("id") != rupture_id]


def _apply_resource_admitted(state: FleetState, event: Event) -> None:
    vessel = Vessel.model_validate(event.payload["vessel"])
    state.vessels[vessel.id] = vessel
    state.unavailable_vessels.pop(vessel.id, None)


def _apply_resource_lease_renewed(state: FleetState, event: Event) -> None:
    vessel = state.vessels.get(event.payload["vessel_id"])
    if vessel is not None:
        vessel.lease = ResourceLease.model_validate(event.payload["lease"])


def _apply_resource_disappeared(state: FleetState, event: Event) -> None:
    vessel_id = event.payload["vessel_id"]
    state.unavailable_vessels[vessel_id] = event.payload["lease_id"]
    reason = _interruption_reason(event.payload["reason"])
    for attempt_id in event.payload.get("interrupted_attempt_ids", []):
        _end_attempt(
            state,
            attempt_id,
            event=event,
            status=AttemptStatus.INCONCLUSIVE,
            termination=reason,
        )


def _apply_work_attempt_started(state: FleetState, event: Event) -> None:
    attempt = WorkAttempt(
        attempt_id=event.payload["attempt_id"],
        mission_id=event.payload["mission_id"],
        vessel_id=event.payload["vessel_id"],
        lease_id=event.payload["lease_id"],
        restartable=event.payload.get("restartable", False),
        started_at=event.timestamp,
        start_event_id=event.id,
    )
    earlier = state.attempts.get(attempt.attempt_id)
    if earlier is not None:
        same = (earlier.mission_id, earlier.vessel_id, earlier.lease_id, earlier.restartable) == (
            attempt.mission_id, attempt.vessel_id, attempt.lease_id, attempt.restartable,
        )
        if not same:
            raise ReplayError(ReplayDiagnostic(
                "<replay>", 0, 0, f"work_attempt_started reuses attempt id {attempt.attempt_id!r} with different content",
                event.id, event.event_type, event.schema_version,
            ))
        return  # the same start delivered twice (or raced): the first stands, so replaying twice equals replaying once
    state.attempts[attempt.attempt_id] = attempt
    mission = _mission(state, attempt.mission_id)
    mission.attempt_ids.append(attempt.attempt_id)
    mission.active_attempt_ids.append(attempt.attempt_id)
    mission.status = _mission_status(state, mission)


def _apply_work_attempt_interrupted(state: FleetState, event: Event) -> None:
    _end_attempt(
        state,
        event.payload["attempt_id"],
        event=event,
        status=AttemptStatus.INCONCLUSIVE,
        termination=_interruption_reason(event.payload["reason"]),
    )


def _apply_work_attempt_timed_out(state: FleetState, event: Event) -> None:
    _end_attempt(
        state,
        event.payload["attempt_id"],
        event=event,
        status=AttemptStatus.TIMED_OUT,
        termination=AttemptTermination.EXECUTION_TIMEOUT,
    )


def _apply_work_attempt_completed(state: FleetState, event: Event) -> None:
    if "attempt_id" not in event.payload:
        return
    _end_attempt(
        state,
        event.payload["attempt_id"],
        event=event,
        status=AttemptStatus.COMPLETED,
        termination=None,
    )


_EVENT_HANDLERS: dict[str, Callable[[FleetState, Event], None]] = {
    "embodiment_change": _apply_embodiment_change,
    "competence_update": _apply_competence_update,
    "rupture": _apply_rupture,
    "repair": _apply_repair,
    "resource_admitted": _apply_resource_admitted,
    "resource_lease_renewed": _apply_resource_lease_renewed,
    "resource_disappeared": _apply_resource_disappeared,
    "work_attempt_started": _apply_work_attempt_started,
    "work_attempt_interrupted": _apply_work_attempt_interrupted,
    "work_attempt_timed_out": _apply_work_attempt_timed_out,
    "work_attempt_completed": _apply_work_attempt_completed,
}


def _apply_event(state: FleetState, event: Event) -> None:
    if event.schema_version != SUPPORTED_SCHEMA_VERSION:
        raise ReplayError(
            ReplayDiagnostic(
                "<replay>", 0, 0,
                f"unsupported schema_version {event.schema_version} (supported: {SUPPORTED_SCHEMA_VERSION})",
                event.id, event.event_type, event.schema_version,
            )
        )
    handler = _EVENT_HANDLERS.get(event.event_type)
    if handler is None:
        return
    try:
        handler(state, event)
    except ReplayError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:  # pydantic's ValidationError is a ValueError
        raise MalformedPayload(_diagnostic(event, f"{type(exc).__name__}: {exc}")) from exc


def extend_state(state: FleetState, events: Iterable[Event]) -> None:
    """Fold ``events`` into ``state`` in place: ``materialize(a + b)`` equals ``extend_state(materialize(a), b)``.

    This is the incremental-maintenance law the lease controller relies on to avoid re-reading the whole log.  If an
    event cannot be applied, ``state`` is left partially updated and must be discarded.
    """
    for event in events:
        _apply_event(state, event)


def materialize(
    events: list[Event],
    initial_crew: list[CrewMember] | None = None,
    initial_vessels: list[Vessel] | None = None,
) -> FleetState:
    initial_crew = initial_crew or []
    initial_vessels = initial_vessels or []
    state = FleetState(
        crew={member.crew_id: member.model_copy(deep=True) for member in initial_crew},
        vessels={vessel.id: vessel.model_copy(deep=True) for vessel in initial_vessels},
    )
    extend_state(state, events)
    return state


def _scaffold_state(event: Event) -> FleetState:
    """A scratch state in which the history-dependent preconditions of ``event`` hold, so only its own defects can fail."""
    state = FleetState()
    payload = event.payload
    crew_id = payload.get("crew_id")
    if event.event_type in ("embodiment_change", "competence_update") and isinstance(crew_id, str):
        state.crew[crew_id] = CrewMember(crew_id=crew_id, callsign="-", primary_role="-")
    vessel_id = payload.get("vessel_id")
    if event.event_type == "resource_lease_renewed" and isinstance(vessel_id, str):
        state.vessels[vessel_id] = Vessel(id=vessel_id, name="-", class_name="station")
    return state


def unapplicable_reason(event: Event) -> str | None:
    """Why the fold can never apply ``event`` whatever history precedes it, or None.

    This runs the real handler on a scratch state, so it cannot drift from the fold.  A failure that depends on the
    history (an unknown crew member) is not a defect of the record and does not count.
    """
    try:
        _apply_event(_scaffold_state(event), event)
    except MalformedPayload as exc:
        return exc.diagnostic.reason
    except ReplayError:
        return None
    return None
