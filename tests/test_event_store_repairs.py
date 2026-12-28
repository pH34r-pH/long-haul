"""Regression tests for the event-store repairs: commit marker, recovery, typed refusals, verbatim export,
incremental verification, compare-and-append, unapplicable payloads, and anchors.

Each test names the failure it kills.  Complexity is asserted by counting the records a call re-reads, never by timing.
"""
from __future__ import annotations

import dataclasses
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

import long_haul
from long_haul.events import (
    AnchorError,
    ChainCheckpoint,
    ConcurrencyConflict,
    Event,
    EventStore,
    FileAnchorSink,
    MalformedPayload,
    ReplayError,
    ReplayResult,
    StaleCheckpoint,
    materialize,
    unapplicable_reason,
)
from long_haul.events import store as store_module
from long_haul.events.integrity import (
    compute_event_hash,
    exclusive_file_lock,
    genesis_hash,
)


def obs(n: int) -> Event:
    return Event(event_type="observation", payload={"n": n})


def numbers(store: EventStore) -> list[int]:
    return [e.payload["n"] for e in store.events()]


def test_validated_append_seals_the_observed_event_and_advances_compare_and_append(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.jsonl")
    store.append(obs(1))
    checkpoint = store.read_replay().checkpoint
    seen = []
    committed = store.append_validated(obs(2), lambda history, candidate: seen.append((history, candidate.model_copy(deep=True))))
    assert [event.payload["n"] for event in seen[0][0]] == [1]
    assert seen[0][1] == committed == store.events()[-1]
    with pytest.raises(ConcurrencyConflict):
        store.append_if(obs(3), checkpoint)
    assert numbers(store) == [1, 2]


# ---------------------------------------------------------------- commit marker (an unterminated but valid tail)
@pytest.mark.parametrize("warm", [True, False], ids=["same-instance", "fresh-instance"])
def test_append_after_unterminated_valid_tail_completes_the_record_instead_of_fusing_two_records(tmp_path: Path, warm: bool) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    store.append(obs(2))
    path.write_bytes(path.read_bytes()[:-1])  # lose only the terminator: the record still verifies

    writer = store if warm else EventStore(path)
    assert len(writer.events()) == 2
    writer.append(obs(3))

    replay = writer.read_replay(strict=True)
    assert [e.payload["n"] for e in replay.events] == [1, 2, 3]
    assert replay.integrity_status == "locally_consistent_unanchored"
    assert replay.checkpoint is not None and replay.checkpoint.seq == 3
    lines = path.read_bytes().split(b"\n")
    assert lines[-1] == b"" and all(lines[:-1]), "every record is on its own terminated line"
    assert writer.recover_torn_tail() is None


def _line_of_third_record(tmp_path: Path) -> tuple[bytes, bytes]:
    """Return (the log's first two records, the third record's line including its terminator)."""
    src = tmp_path / "model.jsonl"
    model = EventStore(src)
    for n in (1, 2, 3):
        model.append(obs(n))
    raw = src.read_bytes()
    cut = raw.index(b"\n", raw.index(b"\n") + 1) + 1
    return raw[:cut], raw[cut:]


def test_every_byte_offset_of_a_torn_final_record_is_detected_recoverable_and_never_fused(tmp_path: Path) -> None:
    """Model-based crash test: the file holds the committed prefix plus the first k bytes of one more record."""
    prefix, line = _line_of_third_record(tmp_path)
    assert line.endswith(b"\n")
    for k in range(len(line) + 1):
        path = tmp_path / f"crash-{k}.jsonl"
        path.write_bytes(prefix + line[:k])
        store = EventStore(path)
        record_is_whole = k >= len(line) - 1  # complete JSON, with or without its terminator
        torn = 0 < k < len(line) - 1
        replay = store.read_replay(strict=False)
        assert (replay.incomplete_tail is not None) == torn, k
        assert len(replay.events) == (3 if record_is_whole else 2), k
        if torn:
            before = path.read_bytes()
            with pytest.raises(ReplayError):
                store.append(obs(99))  # fails closed on a torn tail
            assert path.read_bytes() == before
            assert store.recover_torn_tail() is not None
            assert store.last_recovery_backup is not None and store.last_recovery_backup.read_bytes() == before
        store.append(obs(99))
        final = store.read_replay(strict=True)
        committed = [1, 2, 3, 99] if record_is_whole else [1, 2, 99]
        assert [e.payload["n"] for e in final.events] == committed, k
        assert [e.seq for e in final.events] == list(range(1, len(committed) + 1)), k


# ---------------------------------------------------------------- recovery never destroys evidence
def test_recovery_keeps_every_incident_even_when_they_tear_at_the_same_offset(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    fragments = [b'{"event_type":"obser', b'{"event_type":"SECOND_INCIDENT', b'{"event_type":"THIRD_INCIDENT']
    backups = []
    for fragment in fragments:  # no complete record between the incidents: the same truncation offset each time
        with path.open("ab") as handle:
            handle.write(fragment)
        assert store.recover_torn_tail() is not None
        assert store.last_recovery_backup is not None
        backups.append(store.last_recovery_backup)
    assert len(set(backups)) == 3 and backups[0].name == "log.jsonl.damaged"
    for fragment, backup in zip(fragments, backups, strict=True):
        assert fragment in backup.read_bytes()
    assert numbers(store) == [1]


def test_recovery_does_not_overwrite_a_caller_supplied_backup_path(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    chosen = tmp_path / "evidence.bin"
    chosen.write_bytes(b"precious")
    with path.open("ab") as handle:
        handle.write(b'{"torn')
    store.recover_torn_tail(backup_path=chosen)
    assert chosen.read_bytes() == b"precious"
    assert store.last_recovery_backup == tmp_path / "evidence.bin.1"


# ---------------------------------------------------------------- typed refusals
@pytest.mark.parametrize(
    "payload",
    [{"s": "\ud800"}, {"x": float("nan")}, {"deep": [{"x": float("inf")}]}, {"k": {1: "a"}}],
    ids=["lone-surrogate", "nan", "nested-infinity", "non-string-key"],
)
def test_unrepresentable_payload_is_a_typed_refusal_that_leaves_the_log_untouched(tmp_path: Path, payload: dict) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    before = path.read_bytes()
    with pytest.raises(ReplayError):
        store.append(Event(event_type="observation", payload=payload))
    assert path.read_bytes() == before
    store.append(obs(2))
    assert numbers(store) == [1, 2]


# ---------------------------------------------------------------- export
def test_export_is_verbatim_ordered_and_verifies_like_the_log(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    first = store.append(obs(1))
    # Append a properly chained record of a type this version does not know, spelled with an explicit "+00:00" offset.
    future = {
        "id": "future-1", "timestamp": "2026-11-27T12:00:00+00:00", "event_type": "future_experimental_event", "actor": None,
        "source": None, "payload": {"note": "opaque"}, "schema_version": 1, "log_id": first.log_id, "seq": 2, "prev_hash": first.event_hash,
    }
    future["event_hash"] = compute_event_hash(future)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(future, ensure_ascii=False) + "\n")
    store.append(obs(3))

    exported = store.export_jsonl()
    assert exported.splitlines() == path.read_text(encoding="utf-8").splitlines()
    copy = tmp_path / "copy.jsonl"
    copy.write_text(exported, encoding="utf-8", newline="")
    original, copied = store.read_replay(), EventStore(copy).read_replay()
    assert copied.integrity_status == original.integrity_status == "locally_consistent_unanchored"
    assert copied.checkpoint == original.checkpoint
    assert len(copied.quarantined) == 1


def test_export_omits_a_torn_fragment_that_was_never_committed(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    with path.open("ab") as handle:
        handle.write(b'{"event_type":"TORN_FRAGMENT')
    exported = store.export_jsonl()
    assert "TORN_FRAGMENT" not in exported and exported.count("\n") == 1


# ---------------------------------------------------------------- incremental verification
def _count_scans(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    scanned: list[int] = []
    real = store_module._classify_parsed_record

    def spy(*args, **kwargs):
        scanned.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(store_module, "_classify_parsed_record", spy)
    return scanned


def test_append_rereads_only_the_records_it_has_not_verified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    for n in range(60):
        store.append(obs(n))
    scanned = _count_scans(monkeypatch)

    store.append(obs(100))
    assert scanned == [], "a verified head means no old record is parsed again"

    other = EventStore(path)  # another writer; in production, another process
    other.append(obs(101))
    other.append(obs(102))
    scanned.clear()
    store.append(obs(103))
    assert len(scanned) == 2, "only the two records the other writer added are verified"

    fresh = EventStore(path)  # has never verified this log: one full scan, once
    scanned.clear()
    fresh.append(obs(104))
    assert len(scanned) == 60 + 1 + 2 + 1
    scanned.clear()
    fresh.append(obs(105))
    assert scanned == []
    assert store.read_replay(strict=True).checkpoint.seq == 60 + 1 + 2 + 1 + 1 + 1


def test_validated_append_reuses_its_full_scan_for_the_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    for n in range(25):
        store.append(obs(n))
    fresh = EventStore(store.path)
    scanned = _count_scans(monkeypatch)
    fresh.append_validated(obs(25), lambda history, candidate: None)
    assert len(scanned) == 25, "validated append scans history once and reuses that verification for its head"
    EventStore(store.path).append(obs(26))
    scanned.clear()
    fresh.append_validated(obs(27), lambda history, candidate: None)
    assert len(scanned) == 27, "a validated append reuses its scan even when another writer moved the head"


def test_append_never_chains_onto_a_head_record_that_was_edited(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    for n in (1, 2, 3):
        store.append(obs(n))
    raw = path.read_bytes()
    assert raw.count(b'"n":3') == 1
    path.write_bytes(raw.replace(b'"n":3', b'"n":9'))  # same length, hash no longer matches
    with pytest.raises(ReplayError, match="event_hash mismatch"):
        store.append(obs(4))
    assert path.read_bytes() == raw.replace(b'"n":3', b'"n":9')


def test_append_adopts_a_log_that_was_replaced_by_another_valid_log(tmp_path: Path) -> None:
    path, other_path = tmp_path / "log.jsonl", tmp_path / "other.jsonl"
    store = EventStore(path)
    for n in (1, 2, 3):
        store.append(obs(n))
    other = EventStore(other_path)
    for n in (10, 20, 30, 40):
        other.append(obs(n))
    path.write_bytes(other_path.read_bytes())
    store.append(obs(50))
    assert numbers(store) == [10, 20, 30, 40, 50]


def test_head_check_reads_a_record_larger_than_one_chunk(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    store.append(obs(2))
    store.append(Event(event_type="observation", payload={"blob": "x" * 200_000}))  # the head record spans several chunks
    assert store._head is not None and store._warm_head(store._head) == store._head
    store.append(obs(4))  # warm: the 200 kB head record is re-read in chunks and still verifies
    assert [e.seq for e in EventStore(path).events()] == [1, 2, 3, 4]


# ---------------------------------------------------------------- compare-and-append
def test_append_if_commits_only_against_the_head_the_caller_observed(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    store.append_if(obs(1), None)
    head = store.checkpoint()
    store.append_if(obs(2), head)
    with pytest.raises(ConcurrencyConflict):
        store.append_if(obs(3), head)  # stale: the head moved
    with pytest.raises(ConcurrencyConflict):
        store.append_if(obs(4), None)  # the log is not empty
    assert numbers(store) == [1, 2]
    assert issubclass(ConcurrencyConflict, ReplayError)


def test_append_if_fails_closed_on_a_legacy_unchained_log(tmp_path: Path) -> None:
    path = tmp_path / "legacy.jsonl"
    path.write_text(obs(1).model_dump_json() + "\n", encoding="utf-8")
    store = EventStore(path)
    with pytest.raises(ReplayError, match="hash-chained"):
        store.append_if(obs(2), None)
    assert store.append(obs(2)).seq is None  # plain append keeps legacy logs working


def test_read_since_returns_exactly_the_new_events_and_a_head_to_resume_from(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    for n in (1, 2, 3):
        store.append(obs(n))
    head = store.checkpoint()
    assert store.read_since(head).events == []
    for n in (4, 5):
        EventStore(path).append(obs(n))
    suffix = store.read_since(head)
    assert [e.payload["n"] for e in suffix.events] == [4, 5]
    assert suffix.checkpoint is not None and suffix.checkpoint.seq == 5
    assert suffix.checkpoint == store.checkpoint() and suffix.checkpoint.offset == store.checkpoint().offset


def test_read_since_rejects_a_checkpoint_the_log_no_longer_extends(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    for n in (1, 2, 3):
        store.append(obs(n))
    head = store.checkpoint()
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:2]))  # rolled back
    with pytest.raises(StaleCheckpoint):
        store.read_since(head)
    rewritten = tmp_path / "rewritten.jsonl"
    other = EventStore(rewritten)
    for n in (7, 8, 9, 10):
        other.append(obs(n))
    path.write_bytes(rewritten.read_bytes())
    with pytest.raises(StaleCheckpoint):
        store.read_since(head)


# ---------------------------------------------------------------- unapplicable payloads
POISON = [
    ("resource_admitted", {}),
    ("resource_admitted", {"vessel": {"id": "v"}}),
    ("resource_lease_renewed", {"vessel_id": "v"}),
    ("resource_disappeared", {"vessel_id": "v", "lease_id": "L", "reason": "execution_timeout"}),
    ("resource_disappeared", {"vessel_id": "v", "lease_id": "L", "reason": "lease_lost", "interrupted_attempt_ids": 5}),
    ("work_attempt_started", {}),
    ("work_attempt_started", {"attempt_id": "a", "mission_id": "m", "vessel_id": "v", "lease_id": "L", "restartable": "maybe"}),
    ("work_attempt_interrupted", {"attempt_id": "a"}),
    ("work_attempt_interrupted", {"attempt_id": ["unhashable"], "reason": "lease_lost"}),
    ("work_attempt_timed_out", {}),
    ("embodiment_change", {}),
    ("embodiment_change", {"crew_id": 5, "embodiment": {"vessel": "v", "model": "m"}}),
    ("competence_update", {}),
    ("embodiment_change", {"crew_id": "c", "embodiment": {}}),
    ("embodiment_change", {"crew_id": "c", "embodiment": {"vessel": "v", "model": "m"}, "generation": None}),
    ("competence_update", {"crew_id": "c", "competence": [{"nonsense": 1}]}),
    ("competence_update", {"crew_id": "c", "competence": 5}),
]


@pytest.mark.parametrize(("event_type", "payload"), POISON)
def test_append_refuses_an_event_the_fold_could_never_apply(tmp_path: Path, event_type: str, payload: dict) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    before = path.read_bytes()
    with pytest.raises(MalformedPayload):
        store.append(Event(event_type=event_type, payload=payload))
    assert path.read_bytes() == before
    store.append(obs(2))
    materialize(store.events())  # still replayable


def test_a_poison_event_already_in_a_log_is_quarantined_not_fatal(tmp_path: Path) -> None:
    """A log written before the check can hold an event whose payload the fold cannot apply."""
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    head = store.checkpoint()
    assert head is not None
    poison = {
        "id": "poison-1", "timestamp": "2026-11-27T12:00:00Z", "event_type": "resource_admitted", "actor": None, "source": None,
        "payload": {}, "schema_version": 1, "log_id": head.log_id, "seq": 2, "prev_hash": head.head_hash,
    }
    poison["event_hash"] = compute_event_hash(poison)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(poison) + "\n")
    store.append(obs(3))  # the log is still appendable: the chain covers the poison record

    replay = store.read_replay(strict=False)
    assert [e.payload["n"] for e in replay.events] == [1, 3]
    assert [q.parsed["id"] for q in replay.quarantined] == ["poison-1"]
    assert "unapplicable payload" in replay.quarantined[0].reason and not replay.complete
    assert replay.integrity_status == "locally_consistent_unanchored" and replay.checkpoint.seq == 3
    assert materialize(replay.events) is not None  # lenient consumers keep working
    with pytest.raises(ReplayError, match="unapplicable payload"):
        store.events(strict=True)  # strict consumers fail closed, with a typed, located diagnostic


def test_the_fold_reports_unapplicable_events_as_typed_errors_never_raw_exceptions() -> None:
    for event_type, payload in POISON:
        event = Event(event_type=event_type, payload=payload)
        try:
            materialize([event])
        except ReplayError:
            continue
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"{event_type} {payload}: raw {type(exc).__name__} escaped the fold")


def test_a_missing_crew_member_is_a_contextual_error_not_a_defect_of_the_record() -> None:
    event = Event(event_type="competence_update", payload={"crew_id": "nobody", "competence": []})
    assert unapplicable_reason(event) is None
    with pytest.raises(ReplayError, match="unknown crew member") as caught:
        materialize([event])
    assert not isinstance(caught.value, MalformedPayload)


def test_accepting_an_event_implies_the_fold_can_apply_it_given_its_context() -> None:
    """Soundness, fuzzed: if the dry run accepts a payload, materialize never raises a non-ReplayError for it."""
    rng = random.Random(20261129)
    scalars = [None, True, False, 0, 1, -3, 2.5, "", "x", "lease_lost", "runner_interrupted", "execution_timeout", [], {}, ["a"], {"k": 1}]
    keys = ["crew_id", "embodiment", "generation", "competence", "vessel", "vessel_id", "lease", "lease_id", "reason",
            "interrupted_attempt_ids", "attempt_id", "mission_id", "restartable"]
    types = ["embodiment_change", "competence_update", "resource_admitted", "resource_lease_renewed", "resource_disappeared",
             "work_attempt_started", "work_attempt_interrupted", "work_attempt_timed_out", "work_attempt_completed", "repair", "rupture"]
    accepted = 0
    for _ in range(4000):
        payload = {k: rng.choice(scalars) for k in rng.sample(keys, rng.randint(0, 7))}
        event = Event(event_type=rng.choice(types), payload=payload)
        if unapplicable_reason(event) is not None:
            continue
        accepted += 1
        try:
            materialize([event], initial_crew=None)
        except ReplayError:
            pass  # contextual (unknown crew member), typed
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"accepted {event.event_type} {payload} but the fold raised {type(exc).__name__}: {exc}")
    assert accepted > 300, "the fuzzer must exercise the accepting side too"


# ---------------------------------------------------------------- anchors
def test_anchor_detects_a_rewrite_that_re_chains_every_record(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    anchor_path = tmp_path / "elsewhere" / "head.json"
    store = EventStore(path, anchor_sink=FileAnchorSink(anchor_path))
    for n in range(5):
        store.append(obs(n))
    assert FileAnchorSink(anchor_path).latest().seq == 5

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    records[1]["payload"] = {"n": "FORGED"}
    prev = genesis_hash(records[0]["log_id"])
    for rec in records:
        rec["prev_hash"] = prev
        rec.pop("event_hash", None)
        rec["event_hash"] = compute_event_hash(rec)
        prev = rec["event_hash"]
    path.write_text("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records), encoding="utf-8", newline="")

    assert EventStore(path).verify_chain().integrity_status == "locally_consistent_unanchored"  # no sink: undetectable
    for call in (
        lambda: EventStore(path, anchor_sink=FileAnchorSink(anchor_path)).verify_chain(),
        lambda: EventStore(path, anchor_sink=FileAnchorSink(anchor_path)).append(obs(99)),
    ):
        with pytest.raises(ReplayError, match="anchor hash mismatch"):
            call()


def test_anchor_detects_truncation_and_deletion(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    sink = FileAnchorSink(tmp_path / "head.json")
    store = EventStore(path, anchor_sink=sink)
    for n in range(4):
        store.append(obs(n))
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:2]))
    with pytest.raises(ReplayError, match="truncated/rolled back"):
        EventStore(path, anchor_sink=sink).append(obs(99))
    path.write_bytes(b"")
    with pytest.raises(ReplayError, match="empty but trusted anchor"):
        EventStore(path, anchor_sink=sink).verify_chain()


def test_a_warm_store_notices_a_rollback_because_the_file_shrank(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    sink = FileAnchorSink(tmp_path / "head.json")
    store = EventStore(path, anchor_sink=sink)
    for n in range(4):
        store.append(obs(n))
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:2]))
    with pytest.raises(ReplayError, match="truncated/rolled back"):
        store.append(obs(99))  # same instance: its cached head no longer fits the file, so it re-verifies


def test_the_anchor_may_lag_the_log_by_a_crash_between_commit_and_record(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    sink = FileAnchorSink(tmp_path / "head.json")
    store = EventStore(path, anchor_sink=sink)
    for n in range(3):
        store.append(obs(n))
    behind = sink.latest()
    assert behind is not None and behind.seq == 3
    EventStore(path).append(obs(3))  # a commit whose anchor update never happened
    assert EventStore(path, anchor_sink=sink).verify_chain().integrity_status == "verified_against_anchor"
    EventStore(path, anchor_sink=sink).append(obs(4))
    assert sink.latest().seq == 5


def test_file_anchor_refuses_to_move_backwards_and_authenticates_when_keyed(tmp_path: Path) -> None:
    sink = FileAnchorSink(tmp_path / "head.json", key=b"k" * 32)
    cp = ChainCheckpoint(log_id="L", seq=5, head_hash="a" * 64, event_count=5)
    sink.record(cp)
    with pytest.raises(AnchorError, match="backwards"):
        sink.record(ChainCheckpoint(log_id="L", seq=4, head_hash="b" * 64, event_count=4))
    assert sink.latest() == cp
    doc = json.loads((tmp_path / "head.json").read_text())
    doc["seq"] = 2
    (tmp_path / "head.json").write_text(json.dumps(doc))
    with pytest.raises(AnchorError, match="authentication"):
        sink.latest()
    with pytest.raises(AnchorError, match="authentication"):
        FileAnchorSink(tmp_path / "head.json", key=b"wrong").latest()


def test_a_failing_sink_surfaces_after_the_event_is_durable(tmp_path: Path) -> None:
    class Broken:
        def latest(self):
            return None

        def record(self, checkpoint):
            raise OSError("disk full")

    path = tmp_path / "log.jsonl"
    store = EventStore(path, anchor_sink=Broken())
    with pytest.raises(AnchorError, match="IS committed at seq 1"):
        store.append(obs(1))
    assert numbers(EventStore(path)) == [1]


def test_an_anchor_inside_the_writers_reach_is_not_a_defence(tmp_path: Path) -> None:
    """The documented trust boundary, pinned: whoever can rewrite the log and its anchor is not detected."""
    path = tmp_path / "log.jsonl"
    sink = FileAnchorSink(tmp_path / "head.json")
    store = EventStore(path, anchor_sink=sink)
    for n in range(3):
        store.append(obs(n))
    forged = tmp_path / "forged.jsonl"
    other = EventStore(forged)
    for n in (7, 8):
        other.append(obs(n))
    path.write_bytes(forged.read_bytes())
    (tmp_path / "head.json").unlink()  # the attacker also controls the anchor's medium
    assert EventStore(path, anchor_sink=sink).verify_chain().integrity_status == "locally_consistent_unanchored"


# ---------------------------------------------------------------- processes
_WRITER = """
import sys
from long_haul.events import Event, EventStore
store = EventStore(sys.argv[1], lock_timeout_s=60)
for i in range(int(sys.argv[3])):
    store.append(Event(event_type="observation", payload={"writer": sys.argv[2], "i": i}))
"""


def test_concurrent_processes_produce_one_strictly_sequential_chain(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    src = str(Path(long_haul.__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([src, os.environ.get("PYTHONPATH", "")]), "PYTHONDONTWRITEBYTECODE": "1"}
    writers, each = 4, 20
    procs = [subprocess.Popen([sys.executable, "-c", _WRITER, str(path), str(w), str(each)], env=env) for w in range(writers)]
    assert [p.wait(timeout=120) for p in procs] == [0] * writers
    replay = EventStore(path).read_replay(strict=True)
    assert [e.seq for e in replay.events] == list(range(1, writers * each + 1))
    assert replay.integrity_status == "locally_consistent_unanchored"
    for w in range(writers):
        assert [e.payload["i"] for e in replay.events if e.payload["writer"] == str(w)] == list(range(each))


@pytest.mark.posix_only(reason="requires unprivileged POSIX symlinks")
def test_a_symlinked_log_shares_the_real_logs_lock_file(tmp_path: Path) -> None:
    """Two spellings of one log (symlink vs. real path) must open the same lock file.

    Locks were previously derived from the *unresolved* path, so a writer opening the log through a
    symlink and one opening it directly serialised against different ``.lock`` files and could
    interleave appends at the byte level.  The canonical lock path closes that gap.
    """
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = real_dir / "log.jsonl"
    link = tmp_path / "link.jsonl"
    link.symlink_to(real)
    with exclusive_file_lock(link):
        # The lock must live beside the resolved file, not beside the symlink.
        assert (real_dir / "log.jsonl.lock").exists()
    assert not (tmp_path / "link.jsonl.lock").exists()


# ---------------------------------------------------------------- gaps found by mutation analysis of the repair
def test_a_warm_store_still_fails_closed_on_a_torn_tail_that_another_writer_left(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    store.append(obs(2))  # the head is cached
    with path.open("ab") as handle:
        handle.write(obs(3).model_dump_json().encode()[:40])  # a second process died mid-write
    before = path.read_bytes()
    with pytest.raises(ReplayError):
        store.append(obs(4))
    assert path.read_bytes() == before, "nothing may be appended after a torn fragment"
    assert store.recover_torn_tail() is not None
    store.append(obs(5))
    assert numbers(store) == [1, 2, 5]


def test_a_warm_store_refuses_after_another_writers_records_when_the_last_of_them_is_torn(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    warm = EventStore(path)
    warm.append(obs(1))
    other = EventStore(path)  # a second process commits two more records and dies while writing a third
    other.append(obs(2))
    other.append(obs(3))
    with path.open("ab") as handle:
        handle.write(obs(4).model_dump_json().encode()[:40])
    before = path.read_bytes()
    with pytest.raises(ReplayError):
        warm.append(obs(5))
    assert path.read_bytes() == before, "the warm path must not skip over a torn fragment it can see"
    assert warm.recover_torn_tail() is not None
    warm.append(obs(6))
    assert numbers(warm) == [1, 2, 3, 6]


def test_the_stored_record_is_a_snapshot_not_an_alias_of_the_callers_event(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    event = Event(event_type="observation", payload={"n": 1, "nested": {"k": [1]}})
    stored = store.append(event)
    event.payload["nested"]["k"].append(2)  # the caller keeps using its own object
    assert stored.payload == {"n": 1, "nested": {"k": [1]}}
    assert store.events()[0].payload == {"n": 1, "nested": {"k": [1]}}


def test_the_cached_head_cannot_be_mutated_in_place(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    store.append(obs(1))
    head = store._head
    assert head is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        head.size = 0  # type: ignore[misc]


def test_appending_to_an_existing_empty_or_blank_file_starts_a_chain(tmp_path: Path) -> None:
    for content in (b"", b"\n", b"\n\n  \n"):
        path = tmp_path / f"blank-{len(content)}.jsonl"
        path.write_bytes(content)
        store = EventStore(path)
        first = store.append(obs(1))
        assert first.seq == 1
        if not content:
            assert path.read_bytes().startswith(b"{"), "an empty file gets no leading blank line"
        store.append(obs(2))
        assert store.read_replay(strict=True).checkpoint.seq == 2 and numbers(store) == [1, 2]
        assert store.append_if(obs(3), store.checkpoint()).seq == 3


def test_read_since_none_reads_everything(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    for n in (1, 2, 3):
        store.append(obs(n))
    result = store.read_since(None)
    assert [e.payload["n"] for e in result.events] == [1, 2, 3] and result.checkpoint.seq == 3


def _chained_poison(path: Path, head: ChainCheckpoint, seq: int | None = None) -> None:
    record = {
        "id": f"poison-{head.seq}", "timestamp": "2026-11-27T12:00:00Z", "event_type": "resource_admitted", "actor": None, "source": None,
        "payload": {}, "schema_version": 1, "log_id": head.log_id, "seq": head.seq + 1, "prev_hash": head.head_hash,
    }
    record["event_hash"] = compute_event_hash(record)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record) + "\n")


def test_read_since_is_strict_by_default_and_reports_what_it_found_when_asked(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    for n in (1, 2):
        store.append(obs(n))
    head = store.checkpoint()
    with path.open("ab") as handle:
        handle.write(b'{"event_type":"obser')
    with pytest.raises(ReplayError):
        store.read_since(head)
    lenient = store.read_since(head, strict=False)
    assert lenient.incomplete_tail is not None and lenient.events == []
    store.recover_torn_tail()

    _chained_poison(path, head)
    with pytest.raises(ReplayError, match="unapplicable payload"):
        store.read_since(head)
    lenient = store.read_since(head, strict=False)
    assert [q.parsed["id"] for q in lenient.quarantined] == ["poison-2"] and len(lenient.diagnostics) == 1 and lenient.events == []
    assert lenient.checkpoint.seq == 3, "the chain covers the quarantined record"


def _log_with_a_quarantined_record(tmp_path: Path) -> tuple[EventStore, ChainCheckpoint, ReplayResult]:
    """Records 1-3, an unapplicable record 4 (quarantined, but part of the chain), and record 5."""
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    for n in (1, 2, 3):
        store.append(obs(n))
    at_three = store.checkpoint()
    _chained_poison(path, at_three)
    store.append(obs(5))
    return store, at_three, store.read_replay(strict=False)


def _without_a_locator(log_id: str, seq: int, head_hash: str) -> ChainCheckpoint:
    """A checkpoint as an external sink would hand it over: no byte offset."""
    return ChainCheckpoint(log_id=log_id, seq=seq, head_hash=head_hash, event_count=seq)


def test_read_since_a_checkpoint_without_a_locator_filters_the_full_scan_by_sequence(tmp_path: Path) -> None:
    store, at_three, full = _log_with_a_quarantined_record(tmp_path)
    assert [e.seq for e in full.events] == [1, 2, 3, 5] and [q.parsed["seq"] for q in full.quarantined] == [4]
    hashes = {e.seq: e.event_hash for e in full.events}

    def anchor(seq: int) -> ChainCheckpoint:
        return _without_a_locator(at_three.log_id, seq, hashes[seq])

    after_two = store.read_since(anchor(2), strict=False)
    assert [e.seq for e in after_two.events] == [3, 5]
    assert [q.parsed["seq"] for q in after_two.quarantined] == [4] and len(after_two.diagnostics) == 1
    assert after_two.checkpoint.seq == 5 and after_two.integrity_status == "locally_consistent_unanchored"
    after_three = store.read_since(anchor(3), strict=False)
    assert [e.seq for e in after_three.events] == [5] and [q.parsed["seq"] for q in after_three.quarantined] == [4]
    after_five = store.read_since(anchor(5), strict=False)
    assert after_five.events == [] and after_five.quarantined == [] and after_five.diagnostics == []
    with pytest.raises(ReplayError, match="unapplicable payload"):
        store.read_since(anchor(2))  # strict by default


def test_a_checkpoint_may_sit_on_a_quarantined_record_which_is_then_not_reported_again(tmp_path: Path) -> None:
    store, at_three, full = _log_with_a_quarantined_record(tmp_path)
    on_the_quarantined_one = _without_a_locator(at_three.log_id, 4, full.quarantined[0].parsed["event_hash"])
    after_four = store.read_since(on_the_quarantined_one, strict=False)
    assert [e.seq for e in after_four.events] == [5] and after_four.quarantined == [] and after_four.diagnostics == []


def test_a_conflict_names_both_heads_in_its_message(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    with pytest.raises(ConcurrencyConflict) as empty:
        store.append_if(obs(0), ChainCheckpoint("L", 7, "a" * 64, 7))
    assert "expected seq 7, found seq None" in str(empty.value)
    store.append(obs(1))
    store.append(obs(2))
    with pytest.raises(ConcurrencyConflict) as moved:
        store.append_if(obs(3), None)
    assert "expected seq None, found seq 2" in str(moved.value)


def test_the_unconditional_marker_has_a_readable_name() -> None:
    assert repr(store_module.ANY_HEAD) == "ANY_HEAD"


def test_recovery_makes_the_evidence_durable_before_it_truncates_the_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "log.jsonl"
    store = EventStore(path)
    store.append(obs(1))
    with path.open("ab") as handle:
        handle.write(b'{"event_type":"TORN')
    original_size = path.stat().st_size
    synced: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        synced.append((os.fstat(fd).st_size, path.stat().st_size))  # (the synced file's size, the log's size at that moment)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    store.recover_torn_tail()
    assert synced[0] == (original_size, original_size), "the backup was synced while the log still held its original bytes"
    assert path.stat().st_size < original_size and len(synced) >= 2
