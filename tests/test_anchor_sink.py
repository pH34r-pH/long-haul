"""FileAnchorSink: atomic, durable, monotone, authenticated storage of a log's head checkpoint.

A mutation run over the sink showed that its failure handling, its durability ordering, its input validation and the exact bytes
it authenticates were not guarded by tests.  These tests state each of those.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from long_haul.events import AnchorError, ChainCheckpoint, FileAnchorSink
from long_haul.events import anchors as anchors_module

HEAD = "a" * 64
KEY = b"k" * 32
# HMAC-SHA256 over {"event_count":5,"head_hash":"aaaa...","log_id":"L","seq":5} (compact, key-sorted, ASCII JSON), computed from the
# specification independently of the implementation.
KNOWN_MAC = "2efd002063a5110803a1265d3a3529ed418cb5467c343709b6c0c4847c35c97b"


def checkpoint(seq: int = 5, log_id: str = "L") -> ChainCheckpoint:
    return ChainCheckpoint(log_id=log_id, seq=seq, head_hash=HEAD, event_count=seq)


def test_the_anchor_round_trips_and_its_file_bytes_are_deterministic(tmp_path: Path) -> None:
    path = tmp_path / "two" / "levels" / "head.json"  # neither directory exists
    sink = FileAnchorSink(path)
    assert sink.latest() is None
    sink.record(checkpoint())
    assert sink.latest() == checkpoint()
    assert path.read_bytes() == b'{"event_count": 5, "head_hash": "' + HEAD.encode() + b'", "log_id": "L", "seq": 5}\n'
    assert sorted(p.name for p in path.parent.iterdir()) == ["head.json"], "no temporary file is left behind"


def test_the_checkpoint_offset_is_a_locator_that_is_neither_stored_nor_compared(tmp_path: Path) -> None:
    sink = FileAnchorSink(tmp_path / "head.json")
    sink.record(ChainCheckpoint("L", 5, HEAD, 5, offset=1234))
    assert sink.latest() == ChainCheckpoint("L", 5, HEAD, 5, offset=999)
    assert sink.latest().offset is None
    assert ChainCheckpoint("L", 5, HEAD, 5, offset=1) == ChainCheckpoint("L", 5, HEAD, 5, offset=2)


def test_the_same_head_may_be_recorded_again_but_the_anchor_never_moves_backwards(tmp_path: Path) -> None:
    sink = FileAnchorSink(tmp_path / "head.json")
    sink.record(checkpoint(5))
    sink.record(checkpoint(5))  # an idempotent retry
    sink.record(checkpoint(6))
    with pytest.raises(AnchorError, match="backwards"):
        sink.record(checkpoint(5))
    assert sink.latest().seq == 6
    sink.record(checkpoint(1, log_id="another log"))  # a different log is not ordered against this one
    assert sink.latest().log_id == "another log"


def test_an_anchor_for_an_empty_log_is_valid(tmp_path: Path) -> None:
    path = tmp_path / "head.json"
    path.write_text(json.dumps({"log_id": "L", "seq": 0, "head_hash": HEAD, "event_count": 0}), encoding="ascii")
    assert FileAnchorSink(path).latest() == ChainCheckpoint("L", 0, HEAD, 0)


GOOD = {"log_id": "L", "seq": 5, "head_hash": HEAD, "event_count": 5}


@pytest.mark.parametrize(
    "content",
    [
        b"", b"not json", b"[]", b"5", b"null", b"{}",
        *[json.dumps({**GOOD, key: bad}).encode() for key, bad in (
            ("log_id", 1), ("log_id", None), ("head_hash", 5), ("head_hash", None), ("seq", "5"), ("seq", 5.0), ("seq", True), ("seq", -1), ("seq", None),
            ("event_count", "5"), ("event_count", 5.0), ("event_count", True), ("event_count", None))],
        *[json.dumps({k: v for k, v in GOOD.items() if k != missing}).encode() for missing in GOOD],
    ],
)
def test_an_unreadable_or_ill_typed_anchor_file_is_refused(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "head.json"
    path.write_bytes(content)
    with pytest.raises(AnchorError, match="unreadable"):
        FileAnchorSink(path).latest()


def test_the_mac_authenticates_exactly_the_documented_bytes(tmp_path: Path) -> None:
    sink = FileAnchorSink(tmp_path / "head.json", key=KEY)
    assert sink._tag({"log_id": "L", "seq": 5, "head_hash": HEAD, "event_count": 5}) == KNOWN_MAC
    sink.record(checkpoint())
    assert json.loads((tmp_path / "head.json").read_text())["mac"] == KNOWN_MAC


def test_the_authenticated_bytes_are_ascii_and_a_non_finite_number_cannot_be_authenticated() -> None:
    assert anchors_module._canonical({"seq": 1, "log_id": "é"}) == b'{"log_id":"\\u00e9","seq":1}'
    with pytest.raises(ValueError):
        anchors_module._canonical({"x": float("nan")})


def test_a_keyed_sink_refuses_every_way_the_tag_can_be_wrong(tmp_path: Path) -> None:
    path = tmp_path / "head.json"
    FileAnchorSink(path, key=KEY).record(checkpoint())
    good = json.loads(path.read_text())
    cases = {
        "missing tag": {k: v for k, v in good.items() if k != "mac"},
        "wrong tag": {**good, "mac": "0" * 64},
        "tag of the wrong type": {**good, "mac": 5},
        "edited field": {**good, "seq": 4},
        "edited hash": {**good, "head_hash": "b" * 64},
    }
    for label, doc in cases.items():
        path.write_text(json.dumps(doc), encoding="ascii")
        with pytest.raises(AnchorError, match="authentication"):
            FileAnchorSink(path, key=KEY).latest()
        assert FileAnchorSink(path).latest() is not None, f"{label}: an unkeyed sink does not look at the tag"
    path.write_text(json.dumps(good), encoding="ascii")
    assert FileAnchorSink(path, key=KEY).latest() == checkpoint()
    with pytest.raises(AnchorError, match="authentication"):
        FileAnchorSink(path, key=b"another key").latest()


def test_the_temporary_file_is_synced_before_it_is_published_and_the_directory_after(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, int | str]] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        events.append(("fsync", os.fstat(fd).st_size))  # size 0 is a directory handle on POSIX; a data file has the anchor's bytes
        real_fsync(fd)

    def replace(source, target) -> None:
        events.append(("replace", Path(target).name))
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    FileAnchorSink(tmp_path / "head.json").record(checkpoint())
    kinds = [kind for kind, _ in events]
    assert kinds[:2] == ["fsync", "replace"], "the data must be durable before it becomes the anchor"
    assert events[0][1] > 0
    if os.name != "nt":
        assert kinds == ["fsync", "replace", "fsync"], "the rename itself is made durable by syncing the directory"


@pytest.mark.skipif(os.name == "nt", reason="Windows has no directory fsync; the replace is atomic there")
def test_the_directory_handle_is_closed_even_when_the_sync_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close
    monkeypatch.setattr(os, "open", lambda *a, **k: opened.append(real_open(*a, **k)) or opened[-1])
    monkeypatch.setattr(os, "close", lambda fd: (closed.append(fd), real_close(fd))[1])

    def fsync(fd: int) -> None:
        raise OSError("injected")  # the directory sync is the only fsync of this call

    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(OSError, match="injected"):
        anchors_module._fsync_directory(tmp_path)
    assert len(opened) == 1 and closed == opened, "the directory handle is opened once and must not leak"


def test_a_failed_publish_leaves_no_temporary_file_and_propagates_the_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sink = FileAnchorSink(tmp_path / "head.json")
    sink.record(checkpoint(1))

    def broken(*args, **kwargs):
        raise OSError("disk went away")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError, match="disk went away"):
        sink.record(checkpoint(2))
    monkeypatch.undo()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["head.json"]
    assert sink.latest().seq == 1, "a failed update leaves the previous anchor intact"


def test_a_failed_write_to_the_temporary_file_is_cleaned_up_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(OSError, match="fsync failed"):
        FileAnchorSink(tmp_path / "head.json").record(checkpoint())
    assert list(tmp_path.iterdir()) == []
