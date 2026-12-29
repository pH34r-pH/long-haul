"""Differential oracle tests comparing the Rust event scanner against the Python reference oracle."""
from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from long_haul.events import (
    ChainCheckpoint,
    Event,
    EventStore,
    FileAnchorSink,
    ReplayError,
    StaleCheckpoint,
    rust_scanner,
)
from long_haul.events import integrity as py_integrity
from long_haul.events.integrity import compute_event_hash, genesis_hash


def _require_rust_binary() -> Path:
    binary = rust_scanner.resolve_scanner_binary()
    if binary is None or not binary.is_file():
        pytest.skip("long-haul-event-scanner binary not built")
    return binary


def test_auto_uses_remaining_bytes_and_keeps_head_checks_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b" " * (1024 * 1024))
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "auto")
    monkeypatch.delenv(rust_scanner.BINARY_ENV, raising=False)
    monkeypatch.setattr(rust_scanner, "resolve_scanner_binary", lambda: path)
    assert rust_scanner.active_backend(path) == "rust"
    assert rust_scanner.active_backend(path, offset=1) == "python"
    assert rust_scanner.active_backend(path, head_only=True) == "python"


def _capture_outcome(fn):
    try:
        return ("ok", fn())
    except Exception as exc:  # noqa: BLE001 — differential oracle compares exact exception type and diagnostic
        if isinstance(exc, ReplayError):
            d = exc.diagnostic
            return (
                "err",
                type(exc).__name__,
                (d.path, d.line, d.offset, d.reason, d.event_id, d.raw_type, d.schema_version),
            )
        return ("err", type(exc).__name__, str(exc))


def _snapshot_replay(result) -> dict[str, Any]:
    return {
        "events": [e.model_dump(mode="json") for e in result.events],
        "quarantined": [
            (q.line, q.offset, q.raw_line, q.parsed, q.reason) for q in result.quarantined
        ],
        "incomplete_tail": result.incomplete_tail,
        "diagnostics": result.diagnostics,
        "integrity_status": result.integrity_status,
        "checkpoint": result.checkpoint,
        "checkpoint_offset": result.checkpoint.offset if result.checkpoint is not None else None,
        "complete": result.complete,
    }


def _assert_same_replay(path: Path, monkeypatch: pytest.MonkeyPatch, *, strict: bool = False, anchor=None) -> None:
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
    py_out = _capture_outcome(lambda: _snapshot_replay(EventStore(path).read_replay(strict=strict, anchor=anchor)))
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
    rs_out = _capture_outcome(lambda: _snapshot_replay(EventStore(path).read_replay(strict=strict, anchor=anchor)))
    assert rs_out == py_out


def test_differential_canonical_bytes_and_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_rust_binary()
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")

    samples: list[dict[str, Any]] = [
        {"a": 1, "b": "hello", "event_hash": "ignored"},
        {"z": "αβγ😀\n\r\t\b\f/\\\"", "a": {"nested_b": 2, "nested_a": [0, -0, 0.0, -0.0, 1.0]}},
        {"ctrl": "".join(chr(i) for i in range(0x20)), "del": "\x7f", "event_hash": "drop-me"},
        {"floats": [1e15, 1e16, 1e20, 1e-4, 1e-5, 1e-6, 0.1 + 0.2, 1e308, 1.7976931348623157e308]},
        {"bigints": [1234567890123456789012345678901234567890, -99999999999999999999999999999999]},
        {"nested_event_hash": {"event_hash": "keep-nested"}, "event_hash": "drop-top"},
    ]
    for obj in samples:
        raw = json.dumps(obj, ensure_ascii=False)
        py_canon = py_integrity.canonical_event_json(obj)
        rs_canon = rust_scanner.canonical_event_json_rust(raw)
        assert rs_canon == py_canon
        assert rust_scanner.compute_event_hash_rust(raw) == py_integrity.compute_event_hash(obj)

    # Duplicate keys: last wins, matching Python json.loads.
    dup_raw = '{"b":1,"a":"first","a":"second","event_hash":"skip"}'
    dup_obj = json.loads(dup_raw)
    assert rust_scanner.canonical_event_json_rust(dup_raw) == py_integrity.canonical_event_json(dup_obj)
    assert rust_scanner.compute_event_hash_rust(dup_raw) == py_integrity.compute_event_hash(dup_obj)

    # Genesis hashes.
    for log_id in ("", "abc", "log-αβγ-😀", "00000000-0000-0000-0000-000000000000"):
        assert rust_scanner.genesis_hash_rust(log_id) == genesis_hash(log_id)

    # Explicit edge cases defer cleanly (None).
    assert rust_scanner.canonical_event_json_rust('{"s":"\\ud800"}') is None
    assert rust_scanner.canonical_event_json_rust('{"x":NaN}') is None
    assert rust_scanner.canonical_event_json_rust('{"x":Infinity}') is None


def test_differential_seeded_logs_quarantine_and_whitespace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _require_rust_binary()
    rng = random.Random(20261229)

    for trial in range(12):
        path = tmp_path / f"seeded-{trial}.jsonl"
        log_id = f"log-{trial}"
        prev = genesis_hash(log_id)
        chunks: list[bytes] = []
        seq = 0
        for _ in range(rng.randint(0, 12)):
            kind = rng.choice(["blank_nl", "blank_crlf", "blank_ws", "obs", "future", "v999", "poison"])
            if kind == "blank_nl":
                chunks.append(b"\n")
                continue
            if kind == "blank_crlf":
                chunks.append(b"\r\n")
                continue
            if kind == "blank_ws":
                chunks.append(" \t\x1c\u00a0\u3000\n".encode("utf-8"))
                continue
            seq += 1
            rec: dict[str, Any] = {
                "id": f"e-{trial}-{seq}",
                "timestamp": "2026-12-29T12:00:00+00:00",
                "event_type": "observation",
                "actor": None,
                "source": None,
                "payload": {"n": seq, "f": rng.choice([0.0, -0.0, 1.5, 1e16, 1e-5]), "u": "αβγ😀"},
                "schema_version": 1,
                "log_id": log_id,
                "seq": seq,
                "prev_hash": prev,
            }
            if kind == "future":
                rec["event_type"] = "future_experimental_event"
            elif kind == "v999":
                rec["schema_version"] = 999
            elif kind == "poison":
                rec["event_type"] = "resource_admitted"
                rec["payload"] = {}
            rec["event_hash"] = compute_event_hash(rec)
            prev = rec["event_hash"]
            ending = rng.choice([b"\n", b"\r\n", b"\r\r\n"])
            chunks.append(json.dumps(rec, ensure_ascii=False).encode("utf-8") + ending)
        data = b"".join(chunks)
        if trial % 2 == 1 and data.endswith(b"\n"):
            data = data[:-1]  # valid final record without newline
        path.write_bytes(data)

        _assert_same_replay(path, monkeypatch, strict=False)
        _assert_same_replay(path, monkeypatch, strict=True)

        monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
        py_export = EventStore(path).export_jsonl()
        monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
        rs_export = EventStore(path).export_jsonl()
        assert rs_export == py_export


def test_differential_torn_tail_every_byte_offset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _require_rust_binary()
    src = tmp_path / "src.jsonl"
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
    model = EventStore(src)
    model.append(Event(event_type="observation", payload={"n": 1, "text": "αβ"}))
    model.append(Event(event_type="observation", payload={"n": 2, "text": "γδ"}))
    raw = src.read_bytes()
    cut = raw.index(b"\n") + 1
    prefix, second = raw[:cut], raw[cut:]

    for k in range(len(second) + 1):
        path = tmp_path / f"torn-{k}.jsonl"
        path.write_bytes(prefix + second[:k])
        _assert_same_replay(path, monkeypatch, strict=False)
        _assert_same_replay(path, monkeypatch, strict=True)

        monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
        py_exp = _capture_outcome(lambda p=path: EventStore(p).export_jsonl())
        monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
        rs_exp = _capture_outcome(lambda p=path: EventStore(p).export_jsonl())
        assert rs_exp == py_exp


def test_differential_errors_tampering_invalid_utf8_and_anchors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _require_rust_binary()
    src = tmp_path / "base.jsonl"
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
    store = EventStore(src)
    for i in range(1, 4):
        store.append(Event(event_type="observation", payload={"i": i}))
    anchor = store.checkpoint()
    assert anchor is not None
    lines = src.read_text(encoding="utf-8").splitlines()

    cases: list[tuple[str, bytes, ChainCheckpoint | None]] = [
        ("empty", b"", None),
        ("empty-anchored", b"", anchor),
        ("legacy-anchored", Event(event_type="observation").model_dump_json().encode() + b"\n", anchor),
        ("interior-malformed", (lines[0] + "\n{bad\n" + lines[1] + "\n").encode(), None),
        ("trailing-malformed-with-nl", (lines[0] + "\n{bad\n").encode(), None),
        ("non-object-array", b"[1,2,3]\n", None),
        ("non-object-last-no-nl", b"[1,2,3]", None),
        ("bad-datetime-before-bad-json", b'{"event_type":"observation","timestamp":"nope"}\n{bad\n', None),
        ("deleted-interior", (lines[0] + "\n" + lines[2] + "\n").encode(), None),
        ("reordered", (lines[1] + "\n" + lines[0] + "\n" + lines[2] + "\n").encode(), None),
        ("truncated-anchored", (lines[0] + "\n" + lines[1] + "\n").encode(), anchor),
        ("wrong-log-id-anchor", src.read_bytes(), ChainCheckpoint("other-log", 1, "0" * 64, 1)),
        ("wrong-hash-anchor", src.read_bytes(), ChainCheckpoint(anchor.log_id, 2, "0" * 64, 2)),
        ("invalid-utf8-in-legacy", b'{"id":"utf8-1","timestamp":"2026-12-29T12:00:00Z","event_type":"observation","payload":{"s":"\xff\xfe"}}\n', None),
        ("trailing-comma", b'{"event_type":"observation",}\n', None),
        ("array-trailing-comma", b'{"payload":[0, ]}\n', None),
        ("array-comma-tail", b'{"payload":[0,]}', None),
        ("extra-data", b'{"event_type":"observation"} trailing\n', None),
    ]
    for name, content, anc in cases:
        path = tmp_path / f"case-{name}.jsonl"
        path.write_bytes(content)
        _assert_same_replay(path, monkeypatch, strict=False, anchor=anc)

    # Edited payload on line 2
    edited_rec = json.loads(lines[1])
    edited_rec["payload"]["i"] = 999
    edited_path = tmp_path / "edited.jsonl"
    edited_path.write_text("\n".join([lines[0], json.dumps(edited_rec), lines[2]]) + "\n", encoding="utf-8")
    _assert_same_replay(edited_path, monkeypatch, strict=False)

    # Broken anchor sink + corrupt log preserves record-error precedence
    class BrokenAnchor:
        def latest(self):
            raise RuntimeError("anchor unreadable")

        def record(self, cp):
            raise AssertionError("not called")

    corrupt = tmp_path / "corrupt-and-anchor.jsonl"
    corrupt.write_bytes(b"{bad\n")
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
    py_err = _capture_outcome(lambda: EventStore(corrupt, anchor_sink=BrokenAnchor()).read_replay())
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
    rs_err = _capture_outcome(lambda: EventStore(corrupt, anchor_sink=BrokenAnchor()).read_replay())
    assert rs_err == py_err


def test_differential_read_since_and_large_head_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _require_rust_binary()
    path = tmp_path / "since.jsonl"
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
    store = EventStore(path)
    for n in range(1, 4):
        store.append(Event(event_type="observation", payload={"n": n}))
    head = store.checkpoint()
    assert head is not None
    no_locator = ChainCheckpoint(head.log_id, head.seq, head.head_hash, head.event_count)
    store.append(Event(event_type="observation", payload={"blob": "x" * 200_000}))
    big_head = store.checkpoint()
    assert big_head is not None and big_head.offset is not None

    for since in (None, head, no_locator, ChainCheckpoint(head.log_id, 2, "0" * 64, 2)):
        monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
        py_res = _capture_outcome(lambda s=since: _snapshot_replay(EventStore(path).read_since(s, strict=False)))
        monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
        rs_res = _capture_outcome(lambda s=since: _snapshot_replay(EventStore(path).read_since(s, strict=False)))
        assert rs_res == py_res

    assert rust_scanner.verify_head_rust(
        path,
        offset=big_head.offset,
        seq=big_head.seq,
        head_hash=big_head.head_hash,
        log_id=big_head.log_id,
    ) is True
    assert rust_scanner.verify_head_rust(
        path,
        offset=big_head.offset,
        seq=big_head.seq,
        head_hash="0" * 64,
        log_id=big_head.log_id,
    ) is False

    # StaleCheckpoint preserved explicitly on Rust backend.
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
    with pytest.raises(StaleCheckpoint):
        EventStore(path).read_since(ChainCheckpoint(head.log_id, 2, "0" * 64, 2))

    # Trailing blank lines advance checkpoint.offset identically on full scan and read_since.
    with path.open("ab") as fh:
        fh.write(b"\n \t\r\n")
    _assert_same_replay(path, monkeypatch, strict=False)
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "python")
    py_blank_since = _capture_outcome(lambda: _snapshot_replay(EventStore(path).read_since(big_head, strict=False)))
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
    rs_blank_since = _capture_outcome(lambda: _snapshot_replay(EventStore(path).read_since(big_head, strict=False)))
    assert rs_blank_since == py_blank_since


def test_differential_edge_case_nonfinite_and_anchor_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _require_rust_binary()
    # Unchained NaN parses in both backends.
    unchained = tmp_path / "unchained-nan.jsonl"
    unchained.write_text(
        '{"id":"nan-1","timestamp":"2026-12-29T12:00:00Z","event_type":"observation","payload":{"x":NaN}}\n',
        encoding="utf-8",
    )
    _assert_same_replay(unchained, monkeypatch, strict=False)

    # Chained NaN falls back cleanly to Python oracle and raises the same ValueError.
    chained_nan = tmp_path / "chained-nan.jsonl"
    chained_nan.write_text(
        '{"id":"nan-2","timestamp":"2026-12-29T12:00:00Z","event_type":"observation","payload":{"x":NaN},"log_id":"L","seq":1,"prev_hash":"p","event_hash":"h"}\n',
        encoding="utf-8",
    )
    _assert_same_replay(chained_nan, monkeypatch, strict=False)

    # Full FileAnchorSink roundtrip under Rust backend.
    log_path = tmp_path / "anchored.jsonl"
    anchor_path = tmp_path / "anchor.json"
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, "rust")
    anchored_store = EventStore(log_path, anchor_sink=FileAnchorSink(anchor_path))
    anchored_store.append(Event(event_type="observation", payload={"n": 1}))
    anchored_store.append(Event(event_type="observation", payload={"n": 2}))
    assert anchored_store.verify_chain().integrity_status == "verified_against_anchor"


@pytest.mark.parametrize("mode", ["auto", "rust"])
def test_rust_backend_fails_closed_when_explicitly_requested_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    path = tmp_path / "log.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv(rust_scanner.BACKEND_ENV, mode)
    monkeypatch.setenv(rust_scanner.BINARY_ENV, str(tmp_path / "does-not-exist.exe"))
    with pytest.raises(ReplayError, match="not found"):
        EventStore(path).read_replay()
