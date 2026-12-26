"""Tests for ``long_haul.experiments.leaf_history`` historical receipt ingestion and schema rules."""
from __future__ import annotations

import shutil
from collections import Counter
from pathlib import Path

import pytest
from pydantic import ValidationError

from long_haul.events.anchors import FileAnchorSink
from long_haul.events.store import Event, EventStore
from long_haul.experiments.leaf_history import (
    SOURCE,
    build_events,
    classify_checks,
    failure_tags,
    import_e1,
    import_history,
    parse_observation,
    validate_append,
)

PHASE_E_ROOT = Path(r"C:\Users\tyler\.long-haul\t3-eval\phase-e")
ANCHORAGE_ROOT = Path(
    r"C:\Users\tyler\.t3\scratch\2026-12-06-investigate-the-listed-models-lets-ceb68843\logs\qwen4-matrix-now"
)


def test_classify_checks_and_failure_taxonomy():
    checks = [
        {"check": "kit_cli", "passed": False, "detail": "printed '6.0', expected '6'"},
        {"check": "hidden_tests", "passed": False, "detail": "SlugifyTest.test_punctuation_runs_and_edges)\nAssertionError"},
        {"check": "kit_speed", "passed": False, "detail": "200,000 items took 20.38 s"},
        {"check": "implementation", "passed": False, "detail": "tree unchanged"},
        {"check": "syntax_probe", "passed": False, "detail": "SyntaxError: invalid syntax"},
        {"check": "symbol_probe", "passed": False, "detail": "NameError: name 'foo' is not defined"},
    ]
    assert classify_checks(checks) == {"boundary", "timeout", "delivery", "syntax", "hallucinated-symbol"}
    assert failure_tags("PASS", "PASS", outcome="settled", terminal=True) == []
    assert failure_tags("SKIPPED", "NOT_RUN", outcome="stalled", terminal=True) == ["stall"]
    assert failure_tags("SKIPPED", "NOT_RUN", outcome="capped", terminal=True) == ["timeout"]
    assert failure_tags("PASS", "FAIL", checks=[{"check": "mystery", "passed": False, "detail": "opaque"}]) == ["unknown"]


@pytest.mark.skipif(not PHASE_E_ROOT.is_dir(), reason="frozen host Phase E receipts not present")
def test_real_phase_e_and_anchorage_import_is_deterministic_and_idempotent(tmp_path: Path):
    assert PHASE_E_ROOT.is_dir(), f"expected retained Phase E receipts at {PHASE_E_ROOT}"
    assert ANCHORAGE_ROOT.is_dir(), f"expected retained Anchorage receipts at {ANCHORAGE_ROOT}"

    store_a = EventStore(tmp_path / "a" / "events.jsonl", anchor_sink=FileAnchorSink(tmp_path / "a" / "anchor.json"))
    report_1 = import_history(store_a, PHASE_E_ROOT, ANCHORAGE_ROOT)
    assert report_1.appended == 128
    assert report_1.already_present == 0

    # Idempotent re-import appends nothing and validates existing records match byte-for-byte
    report_2 = import_history(store_a, PHASE_E_ROOT, ANCHORAGE_ROOT)
    assert report_2.appended == 0
    assert report_2.already_present == 128

    # Independent import into a second EventStore yields identical event IDs, timestamps, and payloads
    store_b = EventStore(tmp_path / "b" / "events.jsonl", anchor_sink=FileAnchorSink(tmp_path / "b" / "anchor.json"))
    import_history(store_b, PHASE_E_ROOT, ANCHORAGE_ROOT)

    events_a = store_a.read_replay(strict=True).events
    events_b = store_b.read_replay(strict=True).events
    assert len(events_a) == len(events_b) == 128
    for ea, eb in zip(events_a, events_b, strict=True):
        assert (ea.id, ea.timestamp, ea.event_type, ea.source, ea.payload) == (
            eb.id,
            eb.timestamp,
            eb.event_type,
            eb.source,
            eb.payload,
        )

    observations = [parse_observation(e.payload) for e in events_a]
    by_stage = Counter((o.historical.stage, o.kind, o.is_assignment) for o in observations)
    assert by_stage == {
        ("E1", "attempt_summary", True): 23,
        ("E2", "attempt_summary", True): 25,
        ("E2.1", "attempt_summary", True): 8,
        ("E2.1-replay", "replay_observation", False): 24,
        ("anchorage-qwen4-matrix", "attempt_summary", True): 48,
    }

    # Verify E2.1-m1-r2-2 punctuation failure is classified as boundary
    r22 = next(o for o in observations if o.attempt_id == "E21-m1-r2-2-1")
    assert r22.verification.failure_tags == ["boundary"]


@pytest.mark.skipif(not PHASE_E_ROOT.is_dir(), reason="frozen host Phase E receipts not present")
def test_replay_exclusion_and_append_validator_guards(tmp_path: Path):
    events = build_events(PHASE_E_ROOT)
    first_e1 = events[0]
    obs_dict = dict(first_e1.payload)

    # Replay observations can never count as assignments
    replay_event = next(e for e in events if e.payload["kind"] == "replay_observation")
    bad_replay = dict(replay_event.payload)
    bad_replay["historical"] = {**bad_replay["historical"], "counts_as_assignment": True}
    with pytest.raises(ValidationError):
        parse_observation(bad_replay)

    # Appending a replay before its underlying E2 assignment is rejected
    store = EventStore(tmp_path / "guard.jsonl")
    with pytest.raises(ValueError, match="replay of unknown assignment"):
        store.append_validated(replay_event, validate_append)

    # Appending pass 2 without pass 1 is rejected
    repair_event = next(e for e in events if e.payload["verification"]["pass"] == 2)
    with pytest.raises(ValueError, match="repair recorded without a first pass"):
        store.append_validated(repair_event, validate_append)

    # Duplicate observation identity is rejected
    store.append_validated(first_e1, validate_append)
    dup = Event(event_type="observation", source=SOURCE, payload=obs_dict)
    with pytest.raises(ValueError, match="duplicate observation identity"):
        store.append_validated(dup, validate_append)


@pytest.mark.skipif(not PHASE_E_ROOT.is_dir(), reason="frozen host Phase E receipts not present")
def test_mutated_receipt_after_import_is_rejected(tmp_path: Path):
    """Mutating a receipt file on disk causes re-import against the anchored store to fail closed."""
    e1_copy = tmp_path / "phase-e-copy"
    (e1_copy / "e2").mkdir(parents=True)
    shutil.copy2(PHASE_E_ROOT / "E1-trials.csv", e1_copy / "E1-trials.csv")
    shutil.copy2(PHASE_E_ROOT / "e2" / "model-builds.json", e1_copy / "e2" / "model-builds.json")
    shutil.copytree(PHASE_E_ROOT / "evidence", e1_copy / "evidence")

    # Build minimal empty E2/E2.1 ledgers so import_history exercises E1 receipts cleanly
    (e1_copy / "e2" / "E2-trials.csv").write_text("trial,evidence\n", encoding="utf-8")
    (e1_copy / "e21").mkdir()
    (e1_copy / "e21" / "E21-trials.csv").write_text("trial,evidence\n", encoding="utf-8")
    shutil.copy2(PHASE_E_ROOT / "e21" / "model-builds.json", e1_copy / "e21" / "model-builds.json")
    (e1_copy / "e21" / "replay.json").write_text(
        '{"rule_sha256": "' + "a" * 64 + '", "e2_ledger_sha256": "' + "b" * 64 + '", "trials": []}\n',
        encoding="utf-8",
    )
    (e1_copy / "e21" / "preflight.json").write_text('{"at": "2026-12-12T18:00:00Z"}\n', encoding="utf-8")

    store = EventStore(tmp_path / "store.jsonl")
    initial = import_history(store, e1_copy)
    assert initial.appended == len(import_e1(PHASE_E_ROOT)) == 23

    # Mutate one retained score.json byte in the copy -> source digest changes -> hard error
    first_score = next((e1_copy / "evidence").glob("*/score.json"))
    first_score.write_text(first_score.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="historical source changed"):
        import_history(store, e1_copy)
