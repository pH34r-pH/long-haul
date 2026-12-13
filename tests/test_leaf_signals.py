"""coding-leaf-v1 observations: strict schema, identity rules, anchored replay, tamper detection and metrics."""
from __future__ import annotations

import copy
import json

import pytest
from pydantic import ValidationError

from long_haul.events.anchors import FileAnchorSink
from long_haul.events.integrity import ConcurrencyConflict, ReplayError
from long_haul.events.store import Event, EventStore
from long_haul.work.leaf_signals import (
    SIGNAL_SOURCE,
    UNKNOWN_COUNTERFACTUAL,
    AttemptSummary,
    FrontierBaseline,
    LeafOutcome,
    LeafSignalEmitter,
    counterfactual,
    leaf_metrics,
    metrics_digest,
    parse_signal,
    replay_signals,
    signal_payload,
)
from long_haul.work.repository_models import content_digest


def d(label: str) -> str:
    return content_digest(label.encode())


def attempt(run="leaf-001", n=1, public="FAIL", independent="NOT_RUN", tags=("boundary",), **extra):
    """The blueprint's illustrative attempt_summary with concrete digests."""
    payload = {
        "signal_version": 1, "kind": "attempt_summary", "run_id": run, "attempt_id": f"{run}-{n}",
        "contract_fingerprint": d("contract"), "candidate_fingerprint": d(f"candidate-{n}"),
        "task": {"family": "format", "files": 1, "context_mode": "deterministic", "core_tokens": 1800,
                 "evidence_tokens": 700},
        "execution": {"model_digest": d("model"), "runtime_digest": d("runtime"), "profile": "resident-mtp2",
                      "vessel_snapshot": d("vessel"), "protocol_digest": d("protocol")},
        "verification": {"pass": n, "public": public, "independent": independent, "failure_tags": list(tags),
                         "stop_mode": "shadow", "triggered": True, "post_trigger_requests": 4, "escalated": False},
        "usage": {"wall_ms": 82500, "evaluated_prompt_tokens": 3800, "cached_prompt_tokens": 9200,
                  "generation_tokens": 740, "peak_vram_mib_by_device": [6550, 6640], "incremental_energy_wh": None},
        "counterfactual": {"baseline_digest": None, "frontier_tokens_saved": None, "frontier_usd_saved": None},
        "evidence_digest": d(f"evidence-{n}"),
    }
    for key, value in extra.items():
        payload[key] = value
    return payload


def outcome(run="leaf-001", attempts=2, accepted=True, savings=UNKNOWN_COUNTERFACTUAL):
    return {
        "signal_version": 1, "kind": "leaf_outcome", "run_id": run, "contract_fingerprint": d("contract"),
        "candidate_fingerprint": d("candidate-2"),
        "first_pass": {"public": "FAIL", "independent": "NOT_RUN"},
        "repair": {"public": "PASS", "independent": "PASS" if accepted else "FAIL"} if attempts == 2 else None,
        "final": {"disposition": "ACCEPTED" if accepted else "REJECTED",
                  "terminal": "accepted" if accepted else "handed_back", "failure_tags": [] if accepted else ["boundary"],
                  "receipt_digest": d("receipt")},
        "escalation": {"escalated": not accepted, "reason": None if accepted else "acceptance_failed",
                       "caller": None if accepted else "opus", "eventual_outcome": "not_applicable" if accepted else "pending"},
        "usage": {"wall_ms": 120000, "attempts": attempts, "generation_tokens": 1400},
        "counterfactual": savings.model_dump(mode="json"), "evidence_digest": d("outcome"),
    }


def store_with_anchor(tmp_path):
    anchor = tmp_path / "anchor" / "a.json"
    return EventStore(tmp_path / "log" / "events.jsonl", anchor_sink=FileAnchorSink(anchor)), anchor


def emit_run(emitter, run="leaf-001", accepted=True):
    emitter.emit(parse_signal(attempt(run, 1)))
    emitter.emit(parse_signal(attempt(run, 2, public="PASS", independent="PASS" if accepted else "FAIL", tags=())))
    return emitter.emit(parse_signal(outcome(run, accepted=accepted)))


# ---------------------------------------------------------------------------------------------- schema
def test_blueprint_attempt_summary_round_trips_exactly():
    payload = attempt()
    signal = parse_signal(payload)
    assert isinstance(signal, AttemptSummary)
    assert signal_payload(signal) == payload
    assert next(iter(signal_payload(signal)["verification"])) == "pass"


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(extra=1),
    lambda p: p["task"].update(files="1"),
    lambda p: p["task"].update(cost=1),
    lambda p: p.update(signal_version=2),
    lambda p: p.update(attempt_id="leaf-001-9"),
    lambda p: p["verification"].update(failure_tags=["made-up"]),
    lambda p: p["verification"].update(failure_tags=["syntax", "boundary"]),
    lambda p: p["verification"].update({"pass": 3}),
    lambda p: p["verification"].update(stop_mode="off"),
    lambda p: p["usage"].update(wall_ms=-1),
    lambda p: p["usage"].update(incremental_energy_wh=float("nan")),
    lambda p: p["execution"].update(model_digest="abc"),
    lambda p: p["counterfactual"].update(frontier_tokens_saved=10),
    lambda p: p["usage"].update(generation_tokens=1.5),
    lambda p: p.update(run_id="has space"),
])
def test_strict_schema_rejects_malformed_payloads(mutate):
    payload = attempt()
    mutate(payload)
    with pytest.raises((ValidationError, ValueError)):
        parse_signal(payload)


def test_outcome_consistency_rules():
    parse_signal(outcome())
    bad = outcome()
    bad["escalation"] = {"escalated": True, "reason": "acceptance_failed", "caller": "opus", "eventual_outcome": "pending"}
    with pytest.raises(ValidationError):
        parse_signal(bad)  # accepted terminal cannot be escalated
    bad = outcome(accepted=False)
    bad["final"]["disposition"] = "ACCEPTED"
    with pytest.raises(ValidationError):
        parse_signal(bad)
    bad = outcome(attempts=1)
    bad["repair"] = {"public": "PASS", "independent": "PASS"}
    with pytest.raises(ValidationError):
        parse_signal(bad)


# ---------------------------------------------------------------------------------------- counterfactual
def test_counterfactual_preserves_negative_savings_and_unknown_baselines():
    baseline = FrontierBaseline(baseline_version=2, task_family="format", matched_on=d("matched"),
                                expected_frontier_tokens=5000, expected_frontier_usd=0.05)
    loss = counterfactual(baseline, actual_frontier_tokens=7000, actual_frontier_usd=0.09)
    assert (loss.frontier_tokens_saved, loss.frontier_usd_saved) == (-2000, -0.04)
    assert loss.baseline_digest == baseline.digest
    gain = counterfactual(baseline, actual_frontier_tokens=1000, actual_frontier_usd=0.01)
    assert (gain.frontier_tokens_saved, gain.frontier_usd_saved) == (4000, 0.04)
    unknown = counterfactual(None, actual_frontier_tokens=1000, actual_frontier_usd=0.01)
    assert unknown == UNKNOWN_COUNTERFACTUAL
    partial = counterfactual(baseline, actual_frontier_tokens=None, actual_frontier_usd=None)
    assert partial.baseline_digest and partial.frontier_tokens_saved is None
    assert baseline.digest != FrontierBaseline(**{**baseline.model_dump(), "baseline_version": 3}).digest


# -------------------------------------------------------------------------------------- event store
def test_signals_are_chained_observations_with_identity_rules(tmp_path):
    store, _ = store_with_anchor(tmp_path)
    emitter = LeafSignalEmitter(store)
    with pytest.raises(ValueError, match="without a first pass"):
        emitter.emit(parse_signal(attempt(n=2)))
    stored = emitter.emit(parse_signal(attempt()))
    assert (stored.event_type, stored.source, stored.seq) == ("observation", SIGNAL_SOURCE, 1)
    assert stored.event_hash and stored.prev_hash and stored.log_id
    with pytest.raises(ValueError, match="duplicate attempt"):
        emitter.emit(parse_signal(attempt()))
    with pytest.raises(ValueError, match="contract fingerprint changed"):
        emitter.emit(parse_signal(attempt(n=2, contract_fingerprint=d("other"))))
    with pytest.raises(ValueError, match="attempt count"):
        emitter.emit(parse_signal(outcome()))
    emitter.emit(parse_signal(attempt(n=2, public="PASS", independent="PASS", tags=())))
    emitter.emit(parse_signal(outcome()))
    with pytest.raises(ValueError, match="duplicate leaf outcome"):
        emitter.emit(parse_signal(outcome()))
    with pytest.raises(ValueError, match="after the leaf outcome"):
        emitter.emit(parse_signal(attempt(n=1, attempt_id="leaf-001-1")))
    with pytest.raises(ValueError, match="escalated leaf outcome"):
        emitter.emit(parse_signal({"signal_version": 1, "kind": "escalation_resolution", "run_id": "leaf-001",
                                   "caller": "opus", "eventual_outcome": "frontier_accepted", "frontier_tokens": 1,
                                   "frontier_usd": 0.0, "counterfactual": UNKNOWN_COUNTERFACTUAL.model_dump(),
                                   "evidence_digest": d("e")}))
    assert len(store.events()) == 3
    with pytest.raises(ValueError):
        LeafSignalEmitter(EventStore(tmp_path / "plain.jsonl", chain_integrity=False))


def test_handed_back_resolution_caller_must_match(tmp_path):
    store, _ = store_with_anchor(tmp_path)
    emitter = LeafSignalEmitter(store)
    emit_run(emitter, accepted=False)
    resolution = {"signal_version": 1, "kind": "escalation_resolution", "run_id": "leaf-001", "caller": "neon",
                  "eventual_outcome": "frontier_accepted", "frontier_tokens": 10, "frontier_usd": 0.1,
                  "counterfactual": UNKNOWN_COUNTERFACTUAL.model_dump(), "evidence_digest": d("e")}
    with pytest.raises(ValueError, match="caller"):
        emitter.emit(parse_signal(resolution))
    emitter.emit(parse_signal({**resolution, "caller": "opus"}))


def test_append_if_refuses_a_moved_head(tmp_path):
    store, _ = store_with_anchor(tmp_path)
    emitter = LeafSignalEmitter(store)
    seen = emitter.checkpoint()
    assert seen is None
    emitter.emit_if(parse_signal(attempt()), seen)
    with pytest.raises(ConcurrencyConflict):
        emitter.emit_if(parse_signal(attempt(n=2, public="PASS", independent="PASS", tags=())), seen)
    head = emitter.checkpoint()
    emitter.emit_if(parse_signal(attempt(n=2, public="PASS", independent="PASS", tags=())), head)
    with pytest.raises(ValueError, match="duplicate attempt"):
        emitter.emit_if(parse_signal(attempt()), emitter.checkpoint())


def test_anchored_replay_and_deterministic_metrics(tmp_path):
    store, anchor_path = store_with_anchor(tmp_path)
    emitter = LeafSignalEmitter(store)
    emit_run(emitter, "leaf-001", accepted=True)
    prefix = FileAnchorSink(anchor_path).latest()
    emit_run(emitter, "leaf-002", accepted=False)
    full = FileAnchorSink(anchor_path).latest()
    first = leaf_metrics(replay_signals(store, anchor=prefix))
    second = leaf_metrics(replay_signals(store, anchor=prefix))
    assert first == second and metrics_digest(first) == metrics_digest(second)
    assert first["runs"] == 1 and first["final"]["accepted"] == 1
    everything = leaf_metrics(replay_signals(store, anchor=full))
    assert everything["runs"] == 2 and everything["final"]["handed_back"] == 1
    assert everything["escalation"]["reasons"] == {"acceptance_failed": 1}
    assert everything["failure_tags"] == {"boundary": 2}
    assert everything["counterfactual"] == {"known": 0, "unknown": 2, "frontier_tokens_saved": None,
                                            "frontier_usd_saved": None}
    assert everything["stop_rule"] == {"triggered": 4}


@pytest.mark.parametrize("attack", ["payload", "hash", "delete-middle", "truncate", "rechain"])
def test_event_store_tamper_is_detected(tmp_path, attack):
    store, anchor_path = store_with_anchor(tmp_path)
    emitter = LeafSignalEmitter(store)
    emit_run(emitter)
    anchor = FileAnchorSink(anchor_path).latest()
    lines = store.path.read_text(encoding="utf-8").splitlines(keepends=True)
    if attack == "payload":
        lines[2] = lines[2].replace('"disposition":"ACCEPTED"', '"disposition":"REJECTED"')
    elif attack == "hash":
        record = json.loads(lines[0])
        record["event_hash"] = "0" * 64
        lines[0] = json.dumps(record) + "\n"
    elif attack == "delete-middle":
        del lines[1]
    elif attack == "truncate":
        lines = lines[:2]
    else:
        # Rewrite history and re-chain every record from a fresh log: self-consistent, but not the anchored log.
        rewritten = EventStore(tmp_path / "forged.jsonl")
        for line in lines:
            event = Event.model_validate(json.loads(line))
            payload = copy.deepcopy(event.payload)
            payload["evidence_digest"] = d("forged")
            rewritten.append(Event(event_type="observation", source=SIGNAL_SOURCE, actor=event.actor, payload=payload))
        lines = rewritten.path.read_text(encoding="utf-8").splitlines(keepends=True)
    store.path.write_text("".join(lines), encoding="utf-8")
    with pytest.raises(ReplayError):
        replay_signals(EventStore(store.path), anchor=anchor)


def test_non_signal_events_are_ignored_and_invalid_signals_fail_replay(tmp_path):
    store, anchor_path = store_with_anchor(tmp_path)
    store.append(Event(event_type="observation", source="other-source", payload={"anything": True}))
    LeafSignalEmitter(store).emit(parse_signal(attempt()))
    assert len(replay_signals(store, anchor=FileAnchorSink(anchor_path).latest())) == 1
    # A writer that bypasses the emitter cannot smuggle an invalid coding-leaf payload into analysis.
    store.append(Event(event_type="observation", source=SIGNAL_SOURCE, payload={"signal_version": 1, "kind": "x"}))
    with pytest.raises(ReplayError, match="invalid coding-leaf signal"):
        replay_signals(store, anchor=FileAnchorSink(anchor_path).latest())


def test_outcome_with_savings_round_trips(tmp_path):
    baseline = FrontierBaseline(baseline_version=1, task_family="format", matched_on=d("m"),
                                expected_frontier_tokens=900, expected_frontier_usd=0.009)
    savings = counterfactual(baseline, actual_frontier_tokens=1200, actual_frontier_usd=0.012)
    signal = parse_signal(outcome(savings=savings))
    assert isinstance(signal, LeafOutcome) and signal.counterfactual.frontier_tokens_saved == -300
    store, anchor_path = store_with_anchor(tmp_path)
    emitter = LeafSignalEmitter(store)
    emitter.emit(parse_signal(attempt()))
    emitter.emit(parse_signal(attempt(n=2, public="PASS", independent="PASS", tags=())))
    emitter.emit(signal)
    replayed = replay_signals(store, anchor=FileAnchorSink(anchor_path).latest())
    metrics = leaf_metrics(replayed)
    assert metrics["counterfactual"] == {"known": 1, "unknown": 0, "frontier_tokens_saved": -300,
                                         "frontier_usd_saved": -0.003}
