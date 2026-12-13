"""Tests for ``long_haul.experiments.bottlenecks`` six Astra 6.3 detection rules and ranking."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from long_haul.events.anchors import FileAnchorSink
from long_haul.events.store import Event, EventStore
from long_haul.experiments.bottlenecks import (
    DETECTOR_VERSION,
    canonical_bottlenecks_bytes,
    detect_bottlenecks,
    detect_bottlenecks_from_dataset,
)
from long_haul.experiments.leaf_history import SOURCE, import_history, sha256_bytes
from long_haul.experiments.leaf_metrics import assemble_dataset

PHASE_E_ROOT = Path(r"C:\Users\tyler\.long-haul\t3-eval\phase-e")
ANCHORAGE_ROOT = Path(
    r"C:\Users\tyler\.t3\scratch\2026-12-06-investigate-the-listed-models-lets-ceb68843\logs\qwen4-matrix-now"
)


def _d(label: str) -> str:
    return sha256_bytes(label.encode("utf-8"))


@dataclass(frozen=True)
class _AttemptSpec:
    family: str = "format"
    profile: str = "resident-mtp2"
    public: str = "PASS"
    independent: str = "PASS"
    tags: list[str] | None = None
    stop_mode: str = "off"
    triggered: bool = False
    post_req: int | None = None
    post_wall_ms: int | None = None
    post_tok: int | None = None
    wall_ms: int = 10_000
    context_exhausted: bool | None = False
    allocation_failure: bool | None = False
    min_free_vram_mib: int | None = 2000
    min_free_ram_mib: int | None = 4096
    frontier_usd_saved: float | None = None


def _synthetic_attempt(run_id: str, **overrides: Any) -> Event:
    spec = _AttemptSpec(**overrides)
    cf: dict[str, Any] = (
        {"baseline_digest": None, "frontier_tokens_saved": None, "frontier_usd_saved": None}
        if spec.frontier_usd_saved is None
        else {
            "baseline_digest": _d("baseline"),
            "frontier_tokens_saved": int(spec.frontier_usd_saved * 100_000),
            "frontier_usd_saved": spec.frontier_usd_saved,
        }
    )
    payload = {
        "signal_version": 1,
        "kind": "attempt_summary",
        "run_id": run_id,
        "attempt_id": f"{run_id}-1",
        "contract_fingerprint": _d(f"contract-{run_id}"),
        "candidate_fingerprint": _d(f"cand-{run_id}"),
        "task": {"family": spec.family, "files": 1, "context_mode": "deterministic", "core_tokens": 1000, "evidence_tokens": 200},
        "execution": {
            "model_digest": _d("model-a"),
            "runtime_digest": _d("runtime-a"),
            "profile": spec.profile,
            "vessel_snapshot": _d("vessel-a"),
            "protocol_digest": _d("proto-a"),
        },
        "verification": {
            "pass": 1,
            "public": spec.public,
            "independent": spec.independent,
            "failure_tags": sorted(spec.tags or []),
            "stop_mode": spec.stop_mode,
            "triggered": spec.triggered,
            "post_trigger_requests": spec.post_req,
            "post_trigger_wall_ms": spec.post_wall_ms,
            "post_trigger_generation_tokens": spec.post_tok,
            "escalated": spec.independent != "PASS",
        },
        "usage": {
            "scope": "attempt",
            "wall_ms": spec.wall_ms,
            "evaluated_prompt_tokens": 1200,
            "cached_prompt_tokens": 400,
            "generation_tokens": 300,
            "peak_vram_mib_by_device": [6000, 6100],
            "incremental_energy_wh": None,
            "min_free_vram_mib": spec.min_free_vram_mib,
            "min_free_ram_mib": spec.min_free_ram_mib,
            "allocation_failure": spec.allocation_failure,
            "context_exhausted": spec.context_exhausted,
            "usage_complete": True,
        },
        "counterfactual": cf,
        "evidence_digest": _d(f"ev-{run_id}"),
    }
    return Event(
        id=f"evt-{run_id}",
        timestamp=datetime(2026, 12, 13, 0, 0, tzinfo=UTC),
        event_type="observation",
        source=SOURCE,
        payload=payload,
    )


def _boundary_cohort_events() -> list[Event]:
    events: list[Event] = []

    # Cohort 1 (family="fmt-boundary"): 10 assignments, 3 public-green/independent-red boundary cases
    for i in range(10):
        fail = i < 3
        events.append(
            _synthetic_attempt(
                f"c1-{i:02d}",
                family="fmt-boundary",
                public="PASS",
                independent="FAIL" if fail else "PASS",
                tags=["boundary"] if fail else [],
                wall_ms=20_000,
            )
        )

    # Cohort 1b (family="fmt-under-threshold"): 9 assignments (<10) with 4 failures -> MUST NOT trigger pg_ir
    for i in range(9):
        fail = i < 4
        events.append(
            _synthetic_attempt(
                f"c1b-{i:02d}",
                family="fmt-under-threshold",
                public="PASS",
                independent="FAIL" if fail else "PASS",
                tags=["boundary"] if fail else [],
                wall_ms=5_000,
            )
        )
    return events


def _stop_loop_cohort_events() -> list[Event]:
    events: list[Event] = []

    # Cohort 2 (family="stop-loop"): 4 shadow assignments, 3 triggers with material continuation
    for i in range(4):
        trig = i < 3
        events.append(
            _synthetic_attempt(
                f"c2-{i:02d}",
                family="stop-loop",
                stop_mode="shadow",
                triggered=trig,
                post_req=4 if trig else None,
                post_wall_ms=15_000 if trig else None,
                post_tok=250 if trig else None,
                wall_ms=30_000,
            )
        )
    return events


def _static_error_cohort_events() -> list[Event]:
    events: list[Event] = []

    # Cohort 3 (family="static-err"): 5 assignments, 3 syntax/hallucinated-symbol failures
    for i in range(5):
        tag = ["syntax"] if i < 2 else (["hallucinated-symbol"] if i == 2 else [])
        events.append(
            _synthetic_attempt(
                f"c3-{i:02d}",
                family="static-err",
                public="FAIL" if tag else "PASS",
                independent="FAIL" if tag else "PASS",
                tags=tag,
                wall_ms=12_000,
            )
        )
    return events


def _context_cohort_events() -> list[Event]:
    events: list[Event] = []

    # Cohort 4a (family="ctx-below"): 20 assignments, 1 context exhausted (5% < 10%) -> MUST NOT trigger
    for i in range(20):
        events.append(
            _synthetic_attempt(
                f"c4a-{i:02d}",
                family="ctx-below",
                context_exhausted=(i == 0),
                wall_ms=8_000,
            )
        )

    # Cohort 4b (family="ctx-hit"): 20 assignments, 2 context exhausted (10% of 20) -> MUST trigger
    for i in range(20):
        exh = i < 2
        events.append(
            _synthetic_attempt(
                f"c4b-{i:02d}",
                family="ctx-hit",
                public="FAIL" if exh else "PASS",
                independent="FAIL" if exh else "PASS",
                tags=["timeout"] if exh else [],
                context_exhausted=exh,
                wall_ms=40_000,
            )
        )
    return events


def _memory_and_yield_cohort_events() -> list[Event]:
    events: list[Event] = []

    # Cohort 5 (family="mem-press", profile="tight-vram"): 3 runs with low free VRAM (<=1280 MiB)
    for i in range(3):
        events.append(
            _synthetic_attempt(
                f"c5-{i:02d}",
                family="mem-press",
                profile="tight-vram",
                min_free_vram_mib=900,
                wall_ms=10_000,
            )
        )

    # Cohort 6 (family="low-yield"): 8 runs, 1 accepted, total wall 400,000 ms (400,000 ms/accepted >= 300,000)
    for i in range(8):
        ok = i == 0
        events.append(
            _synthetic_attempt(
                f"c6-{i:02d}",
                family="low-yield",
                public="FAIL" if not ok else "PASS",
                independent="FAIL" if not ok else "PASS",
                tags=["ordering"] if not ok else [],
                wall_ms=50_000,
            )
        )
    return events


def test_all_six_rules_trigger_on_exact_cohorts_and_respect_thresholds():
    events: list[Event] = [
        *_boundary_cohort_events(),
        *_stop_loop_cohort_events(),
        *_static_error_cohort_events(),
        *_context_cohort_events(),
        *_memory_and_yield_cohort_events(),
    ]

    dataset = assemble_dataset(events)
    report = detect_bottlenecks_from_dataset(dataset)
    assert report["detector_version"] == DETECTOR_VERSION

    by_rule_family = {(f["rule_id"], f["stratum"]["task_family"]) for f in report["findings"]}
    assert ("public_green_independent_red", "fmt-boundary") in by_rule_family
    assert ("public_green_independent_red", "fmt-under-threshold") not in by_rule_family
    assert ("repeated_green_checks", "stop-loop") in by_rule_family
    assert ("missing_symbol_or_syntax", "static-err") in by_rule_family
    assert ("context_exhaustion", "ctx-below") not in by_rule_family
    assert ("context_exhaustion", "ctx-hit") in by_rule_family
    assert ("memory_pressure", "mem-press") in by_rule_family
    assert ("low_useful_yield", "low-yield") in by_rule_family
    assert all(f["scope"] == "exact_cohort" for f in report["findings"])


def test_ranking_prioritizes_wasted_time_then_avoidable_frontier_usd():
    events: list[Event] = []
    # Two cohorts with identical wasted_wall_ms (45,000 ms across 3 static failures),
    # but cohort B carries supported avoidable frontier USD expense ($0.45 vs None).
    for prefix, family, usd in [("a", "static-no-baseline", None), ("b", "static-high-frontier-loss", -0.15)]:
        for i in range(4):
            fail = i < 3
            events.append(
                _synthetic_attempt(
                    f"{prefix}-{i}",
                    family=family,
                    public="FAIL" if fail else "PASS",
                    independent="FAIL" if fail else "PASS",
                    tags=["syntax"] if fail else [],
                    wall_ms=15_000,
                    frontier_usd_saved=usd if fail else (0.05 if usd is not None else None),
                )
            )

    report = detect_bottlenecks_from_dataset(assemble_dataset(events))
    assert len(report["findings"]) == 2
    first, second = report["findings"]
    assert first["stratum"]["task_family"] == "static-high-frontier-loss"
    assert first["avoidable_frontier_usd"] == 0.45
    assert second["stratum"]["task_family"] == "static-no-baseline"
    assert second["avoidable_frontier_usd"] is None


@pytest.mark.skipif(not PHASE_E_ROOT.is_dir(), reason="frozen host Phase E receipts not present")
def test_real_phase_e_and_anchorage_bottleneck_detection(tmp_path: Path):
    store = EventStore(tmp_path / "real.jsonl", anchor_sink=FileAnchorSink(tmp_path / "anchor.json"))
    import_history(store, PHASE_E_ROOT, ANCHORAGE_ROOT)

    b1 = detect_bottlenecks(store)
    b2 = detect_bottlenecks(store)
    assert canonical_bottlenecks_bytes(b1) == canonical_bottlenecks_bytes(b2)

    findings = b1["findings"]
    # 1. add-slugify public_green_independent_red boundary finding (11 cases across 16 assignments)
    slug_pg_ir = next(
        f for f in findings if f["rule_id"] == "public_green_independent_red" and f["stratum"]["task_family"] == "add-slugify"
    )
    assert slug_pg_ir["comparable_assignments"] == 16
    assert slug_pg_ir["trigger_count"] == 11
    assert slug_pg_ir["primary_failure_tag"] == "boundary"
    assert slug_pg_ir["failure_tags"] == {"boundary": 11}
    assert len(slug_pg_ir["constituent_cohorts"]) == 8  # 6 E2 model*arm strata + 2 E2.1 arm strata

    # 2. repeated_green_checks finding combines 2 live E2.1 shadow triggers + 5 offline E2.1-replay triggers
    # while comparable_assignments equals ONLY the 32 live E2+E2.1 runs (never counting the 24 replays as assignments!)
    stop_finding = next(f for f in findings if f["rule_id"] == "repeated_green_checks")
    assert stop_finding["comparable_assignments"] == 32
    assert stop_finding["trigger_count"] == 7
    assert stop_finding["measurements"]["live_shadow_triggers"] == 2
    assert stop_finding["measurements"]["replay_shadow_triggers"] == 5
    assert stop_finding["measurements"]["replay_counts_as_assignment"] is False

    # 3. Anchorage ANC-T002 syntax finding (8 syntax failures across 24 assignments)
    anc_syntax = next(f for f in findings if f["rule_id"] == "missing_symbol_or_syntax")
    assert anc_syntax["stratum"]["task_family"] == "ANC-T002"
    assert anc_syntax["trigger_count"] == 8

    # 4. Qualified resident-mtp2 and partial-mmap-mtp2 placements do not false-trigger memory_pressure
    pressured_profiles = {f["stratum"]["profile"] for f in findings if f["rule_id"] == "memory_pressure"}
    assert "single-ssd-mtp2" in pressured_profiles
    assert "partial-cpu-misses-mtp2" in pressured_profiles
    assert "resident-mtp2" not in pressured_profiles
    assert "partial-mmap-mtp2" not in pressured_profiles
