"""Tests for ``long_haul.experiments.leaf_metrics`` pure rebuildable cohort reducer."""
from __future__ import annotations

from pathlib import Path

import pytest

from long_haul.events.anchors import FileAnchorSink
from long_haul.events.integrity import ReplayError
from long_haul.events.store import Event, EventStore
from long_haul.experiments.leaf_history import import_history, sha256_bytes
from long_haul.experiments.leaf_metrics import (
    canonical_metrics_bytes,
    metrics_report_digest,
    reduce_leaf_metrics,
)
from long_haul.work.leaf_signals import (
    FrontierBaseline,
    LeafSignalEmitter,
    counterfactual,
    parse_signal,
)

PHASE_E_ROOT = Path(r"C:\Users\tyler\.long-haul\t3-eval\phase-e")
ANCHORAGE_ROOT = Path(
    r"C:\Users\tyler\.t3\scratch\2026-12-06-investigate-the-listed-models-lets-ceb68843\logs\qwen4-matrix-now"
)


def _digest(label: str) -> str:
    return sha256_bytes(label.encode("utf-8"))


@pytest.mark.skipif(not PHASE_E_ROOT.is_dir(), reason="frozen host Phase E receipts not present")
def test_real_history_metrics_rebuild_byte_identical_and_exclude_replays(tmp_path: Path):
    anchor_file = tmp_path / "anchor.json"
    store = EventStore(tmp_path / "events.jsonl", anchor_sink=FileAnchorSink(anchor_file))

    # First import Phase E only and capture its prefix anchor
    import_history(store, PHASE_E_ROOT)
    phase_e_anchor = FileAnchorSink(anchor_file).latest()
    assert phase_e_anchor is not None and phase_e_anchor.seq == 80

    phase_e_m1 = reduce_leaf_metrics(store, anchor=phase_e_anchor)
    phase_e_m2 = reduce_leaf_metrics(store, anchor=phase_e_anchor)
    assert canonical_metrics_bytes(phase_e_m1) == canonical_metrics_bytes(phase_e_m2)
    assert metrics_report_digest(phase_e_m1) == metrics_report_digest(phase_e_m2)

    # Phase E has 16 (E1) + 24 (E2) + 8 (E2.1) = 48 assigned runs, and 24 E2.1-replay observations
    assert phase_e_m1["overall"]["assignments"]["runs"] == 48
    assert phase_e_m1["overall"]["assignments"]["attempts"] == 56
    assert phase_e_m1["replays"]["overall"]["counts_as_assignment"] is False
    assert phase_e_m1["replays"]["overall"]["observations"] == 24
    assert phase_e_m1["replays"]["overall"]["triggered"] == 5
    assert phase_e_m1["overall"]["counterfactual"]["frontier_tokens_saved"] is None
    assert phase_e_m1["overall"]["counterfactual"]["frontier_usd_saved"] is None

    # Verify Phase E repair accounting: 3 rescued repairs on E1 cli-numbers diagnostic arm
    # plus 1 rescued repair on E2 speed-up structured arm (4 total, 0 regressed).
    assert phase_e_m1["overall"]["repair"]["rescued"] == 4
    assert phase_e_m1["overall"]["repair"]["regressed"] == 0
    e1_diag_rescued = sum(
        c["metrics"]["repair"]["rescued"]
        for c in phase_e_m1["cohorts"]
        if c["stratum"]["stage"] == "E1" and c["stratum"]["arm"] == "diagnostic"
    )
    e2_struct_rescued = sum(
        c["metrics"]["repair"]["rescued"]
        for c in phase_e_m1["cohorts"]
        if c["stratum"]["stage"] == "E2" and c["stratum"]["arm"] == "structured"
    )
    assert e1_diag_rescued == 3
    assert e2_struct_rescued == 1

    # Verify E2 + E2.1 public-green, independent-red accounting (15 in E2 + 5 in E2.1 = 20)
    assert phase_e_m1["overall"]["public_green_independent_red"]["terminal_runs"] == 20
    assert phase_e_m1["overall"]["public_green_independent_red"]["by_failure_tag"]["boundary"] == 11

    # Verify E2.1 live shadow waste accounting (2 shadow triggers, 12 requests, 76781 ms, 1417 tokens)
    shadow_waste = phase_e_m1["overall"]["stop_rule"]["shadow_waste"]
    assert shadow_waste == {
        "triggered_attempts": 2,
        "post_trigger_requests": 12,
        "post_trigger_wall_ms": 76781,
        "post_trigger_generation_tokens": 1417,
    }

    # Now append Anchorage receipts (48 more runs -> seq 128) and verify prefix rebuild at seq 80 is STILL byte-identical!
    import_history(store, PHASE_E_ROOT, ANCHORAGE_ROOT)
    full_anchor = FileAnchorSink(anchor_file).latest()
    assert full_anchor is not None and full_anchor.seq == 128

    prefix_after_append = reduce_leaf_metrics(store, anchor=phase_e_anchor)
    assert canonical_metrics_bytes(prefix_after_append) == canonical_metrics_bytes(phase_e_m1)

    full_m1 = reduce_leaf_metrics(store)
    full_m2 = reduce_leaf_metrics(store)
    assert canonical_metrics_bytes(full_m1) == canonical_metrics_bytes(full_m2)
    assert full_m1["overall"]["assignments"]["runs"] == 96
    assert full_m1["replays"]["overall"]["observations"] == 24

    # Historical arms remain strictly separated in cohorts
    e1_arms = {c["stratum"]["arm"] for c in full_m1["cohorts"] if c["stratum"]["stage"] == "E1"}
    assert e1_arms == {"split", "aligned", "review", "diagnostic"}
    e2_arms = {c["stratum"]["arm"] for c in full_m1["cohorts"] if c["stratum"]["stage"] == "E2"}
    assert e2_arms == {"tools", "structured"}


def _attempt_base(n: int) -> dict:
    """The identity, task and execution fields shared by the first attempt of live run ``n``."""
    return {
        "signal_version": 1,
        "kind": "attempt_summary",
        "run_id": f"live-00{n}",
        "attempt_id": f"live-00{n}-1",
        "contract_fingerprint": _digest(f"c{n}"),
        "candidate_fingerprint": _digest(f"cand{n}"),
        "task": {"family": "format", "files": 1, "context_mode": "deterministic", "core_tokens": 900,
                 "evidence_tokens": 300},
        "execution": {
            "model_digest": _digest("m1"),
            "runtime_digest": _digest("rt1"),
            "profile": "resident-mtp2",
            "vessel_snapshot": _digest("v1"),
            "protocol_digest": _digest("p1"),
        },
    }


def _emit_accepted_run(emitter: LeafSignalEmitter, store: EventStore, baseline: FrontierBaseline) -> None:
    # Run 1: accepted on pass 1, positive savings (+3000 tokens, +$0.03), plus unrelated non-leaf event ignored
    store.append(Event(event_type="observation", source="home-chat", payload={"ignored": True}))
    gain = counterfactual(baseline, actual_frontier_tokens=1000, actual_frontier_usd=0.01)
    emitter.emit(
        parse_signal(
            {
                **_attempt_base(1),
                "verification": {
                    "pass": 1,
                    "public": "PASS",
                    "independent": "PASS",
                    "failure_tags": [],
                    "stop_mode": "off",
                    "triggered": False,
                    "post_trigger_requests": None,
                    "escalated": False,
                },
                "usage": {
                    "wall_ms": 15000,
                    "evaluated_prompt_tokens": 1200,
                    "cached_prompt_tokens": 0,
                    "generation_tokens": 300,
                    "peak_vram_mib_by_device": [6200, 6300],
                    "incremental_energy_wh": 0.75,
                },
                "counterfactual": gain.model_dump(mode="json"),
                "evidence_digest": _digest("ev1"),
            }
        )
    )
    emitter.emit(
        parse_signal(
            {
                "signal_version": 1,
                "kind": "leaf_outcome",
                "run_id": "live-001",
                "contract_fingerprint": _digest("c1"),
                "candidate_fingerprint": _digest("cand1"),
                "first_pass": {"public": "PASS", "independent": "PASS"},
                "repair": None,
                "final": {"disposition": "ACCEPTED", "terminal": "accepted", "failure_tags": [], "receipt_digest": _digest("r1")},
                "escalation": {"escalated": False, "reason": None, "caller": None, "eventual_outcome": "not_applicable"},
                "usage": {"wall_ms": 15000, "attempts": 1, "generation_tokens": 300},
                "counterfactual": gain.model_dump(mode="json"),
                "evidence_digest": _digest("out1"),
            }
        )
    )


def _emit_escalated_attempt(emitter: LeafSignalEmitter) -> None:
    # Run 2: failed boundary check, escalated to frontier caller, negative net savings (-5500 tokens, -$0.055)
    emitter.emit(
        parse_signal(
            {
                **_attempt_base(2),
                "verification": {
                    "pass": 1,
                    "public": "PASS",
                    "independent": "FAIL",
                    "failure_tags": ["boundary"],
                    "stop_mode": "off",
                    "triggered": False,
                    "post_trigger_requests": None,
                    "escalated": True,
                },
                "usage": {
                    "wall_ms": 25000,
                    "evaluated_prompt_tokens": 1300,
                    "cached_prompt_tokens": 0,
                    "generation_tokens": 400,
                    "peak_vram_mib_by_device": [6400, 6500],
                    "incremental_energy_wh": 1.25,
                },
                "counterfactual": {"baseline_digest": None, "frontier_tokens_saved": None, "frontier_usd_saved": None},
                "evidence_digest": _digest("ev2"),
            }
        )
    )


def _emit_escalated_run(emitter: LeafSignalEmitter, baseline: FrontierBaseline) -> None:
    loss = counterfactual(baseline, actual_frontier_tokens=9500, actual_frontier_usd=0.095)
    _emit_escalated_attempt(emitter)
    emitter.emit(
        parse_signal(
            {
                "signal_version": 1,
                "kind": "leaf_outcome",
                "run_id": "live-002",
                "contract_fingerprint": _digest("c2"),
                "candidate_fingerprint": _digest("cand2"),
                "first_pass": {"public": "PASS", "independent": "FAIL"},
                "repair": None,
                "final": {"disposition": "REJECTED", "terminal": "handed_back", "failure_tags": ["boundary"], "receipt_digest": _digest("r2")},
                "escalation": {"escalated": True, "reason": "acceptance_failed", "caller": "opus", "eventual_outcome": "pending"},
                "usage": {"wall_ms": 25000, "attempts": 1, "generation_tokens": 400},
                "counterfactual": {"baseline_digest": None, "frontier_tokens_saved": None, "frontier_usd_saved": None},
                "evidence_digest": _digest("out2"),
            }
        )
    )
    emitter.emit(
        parse_signal(
            {
                "signal_version": 1,
                "kind": "escalation_resolution",
                "run_id": "live-002",
                "caller": "opus",
                "eventual_outcome": "frontier_accepted",
                "frontier_tokens": 9500,
                "frontier_usd": 0.095,
                "counterfactual": loss.model_dump(mode="json"),
                "evidence_digest": _digest("res2"),
            }
        )
    )


def test_counterfactual_negative_savings_escalation_and_tamper_detection(tmp_path: Path):
    anchor_file = tmp_path / "anchor.json"
    store = EventStore(tmp_path / "live.jsonl", anchor_sink=FileAnchorSink(anchor_file))
    emitter = LeafSignalEmitter(store)

    baseline = FrontierBaseline(
        baseline_version=1,
        task_family="format",
        matched_on=_digest("contract-class"),
        expected_frontier_tokens=4000,
        expected_frontier_usd=0.04,
    )
    _emit_accepted_run(emitter, store, baseline)
    _emit_escalated_run(emitter, baseline)

    report = reduce_leaf_metrics(store)
    assert len(report["cohorts"]) == 1
    cf = report["overall"]["counterfactual"]
    assert cf["known_runs"] == 2
    assert cf["unknown_runs"] == 0
    assert cf["negative_savings_runs"] == 1
    # +3000 + (-5500) = -2500 tokens; +0.03 + (-0.055) = -0.025 USD (negative savings preserved!)
    assert cf["frontier_tokens_saved"] == -2500
    assert cf["frontier_usd_saved"] == -0.025
    assert report["overall"]["escalation"] == {
        "escalated_runs": 1,
        "escalation_rate": 0.5,
        "reasons": {"acceptance_failed": 1},
        "resolutions": {"frontier_accepted": 1},
    }
    assert report["overall"]["usage"]["peak_vram_mib_by_device"] == [6400, 6500]
    assert report["overall"]["usage"]["incremental_energy_wh"] == 2.0

    # Tamper test: truncating the last line violates the FileAnchorSink checkpoint
    lines = store.path.read_text(encoding="utf-8").splitlines(keepends=True)
    store.path.write_text("".join(lines[:-1]), encoding="utf-8")
    with pytest.raises(ReplayError):
        reduce_leaf_metrics(EventStore(store.path, anchor_sink=FileAnchorSink(anchor_file)))


@pytest.mark.skipif(not PHASE_E_ROOT.is_dir(), reason="frozen host Phase E receipts not present")
def test_historical_and_live_signals_coexist_in_both_orders(tmp_path: Path):
    def _live_attempt(run_id: str) -> object:
        return parse_signal(
            {
                "signal_version": 1,
                "kind": "attempt_summary",
                "run_id": run_id,
                "attempt_id": f"{run_id}-1",
                "contract_fingerprint": _digest(f"c-{run_id}"),
                "candidate_fingerprint": _digest(f"cand-{run_id}"),
                "task": {"family": "cli-numbers", "files": 1, "context_mode": "direct", "core_tokens": 100, "evidence_tokens": 50},
                "execution": {
                    "model_digest": _digest("m-live"),
                    "runtime_digest": _digest("r-live"),
                    "vessel_snapshot": _digest("v-live"),
                    "profile": "resident-mtp2",
                    "protocol_digest": _digest("p-live"),
                },
                "verification": {
                    "pass": 1,
                    "public": "PASS",
                    "independent": "PASS",
                    "failure_tags": [],
                    "stop_mode": "off",
                    "triggered": False,
                    "post_trigger_requests": None,
                    "escalated": False,
                },
                "usage": {
                    "wall_ms": 1000,
                    "evaluated_prompt_tokens": 100,
                    "cached_prompt_tokens": 0,
                    "generation_tokens": 50,
                    "peak_vram_mib_by_device": [6000],
                    "incremental_energy_wh": None,
                },
                "counterfactual": {"baseline_digest": None, "frontier_tokens_saved": None, "frontier_usd_saved": None},
                "evidence_digest": _digest(f"ev-{run_id}"),
            }
        )

    # Order 1: historical first, then live
    a1 = tmp_path / "a1.json"
    s1 = EventStore(tmp_path / "s1.jsonl", anchor_sink=FileAnchorSink(a1))
    import_history(s1, PHASE_E_ROOT)
    LeafSignalEmitter(s1).emit(_live_attempt("live-after-hist"))
    r1 = reduce_leaf_metrics(s1, anchor=FileAnchorSink(a1).latest())
    assert r1["overall"]["assignments"]["runs"] == 49

    # Order 2: live first, then historical
    a2 = tmp_path / "a2.json"
    s2 = EventStore(tmp_path / "s2.jsonl", anchor_sink=FileAnchorSink(a2))
    LeafSignalEmitter(s2).emit(_live_attempt("live-before-hist"))
    import_history(s2, PHASE_E_ROOT)
    r2 = reduce_leaf_metrics(s2, anchor=FileAnchorSink(a2).latest())
    assert r2["overall"]["assignments"]["runs"] == 49
