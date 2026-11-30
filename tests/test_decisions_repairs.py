"""Regression tests for the decision-record repairs: deterministic payload bytes, a canonical form for final positions,
and replay that never lets a later event silently rewrite a recorded decision.

E-DS-1 payload bytes depend on the hash seed, E-DS-2 last-writer-wins replay, E-DS-3 no canonical form.
"""
from __future__ import annotations

import functools
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import long_haul
from long_haul.decisions import (
    DecisionConflict,
    DecisionEngine,
    DecisionRecord,
    replay_decision_history,
    replay_decisions,
)
from long_haul.events import Event, EventStore
from long_haul.models import DecisionPosition, Position

PARTICIPANTS = ("NAV-01", "ENG-01", "QA-01", "OPS-01")
ENGINE = DecisionEngine()


def captured(participants=PARTICIPANTS, proposal: str = "p", record_id: str = "d1") -> DecisionRecord:
    record = DecisionRecord(id=record_id, proposal=proposal, participants=frozenset(participants))
    for who in participants:
        record = ENGINE.capture_initial(record, DecisionPosition(participant=who, position=Position.SUPPORT))
    return record


# ---------------------------------------------------------------- E-DS-1
_SCRIPT = """
import functools, hashlib, json
from long_haul.decisions import DecisionEngine, DecisionRecord
from long_haul.models import DecisionPosition, Position
P = ("NAV-01", "ENG-01", "QA-01", "OPS-01")
e = DecisionEngine()
r = functools.reduce(lambda a, w: e.capture_initial(a, DecisionPosition(participant=w, position=Position.SUPPORT)),
                     P, DecisionRecord(id="d1", proposal="p", participants=frozenset(P)))
d = e.resolve(r, "consensus", "go").model_dump(mode="json")
print(json.dumps(d["participants"]), hashlib.sha256(json.dumps({"record": d}, sort_keys=True).encode()).hexdigest())
"""


def test_a_resolved_record_serialises_to_the_same_bytes_under_every_hash_seed() -> None:
    src = str(Path(long_haul.__file__).resolve().parents[1])
    outputs = set()
    for seed in range(8):
        env = {**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1"}
        outputs.add(subprocess.run([sys.executable, "-c", _SCRIPT], capture_output=True, text=True, env=env, check=True).stdout.strip())
    assert len(outputs) == 1, outputs
    assert json.loads(next(iter(outputs)).rsplit(" ", 1)[0]) == sorted(PARTICIPANTS)


def test_participants_still_load_from_an_old_unsorted_payload_and_round_trip() -> None:
    record = ENGINE.resolve(captured(), "consensus", "go")
    payload = record.model_dump(mode="json")
    payload["participants"] = list(reversed(payload["participants"]))  # as written by the old serialiser
    assert DecisionRecord.model_validate(payload) == record
    assert record.model_dump()["participants"] == frozenset(PARTICIPANTS), "python-mode dumps keep the frozenset"


# ---------------------------------------------------------------- E-DS-3
def test_final_positions_have_one_representation_whatever_order_they_were_recorded_in() -> None:
    base = DecisionRecord(id="d", proposal="p", participants=frozenset(PARTICIPANTS[:3]))
    for who in PARTICIPANTS[:3]:
        base = ENGINE.capture_initial(base, DecisionPosition(participant=who, position=Position.CONCERN, category="factual", rationale="r"))
    representations, meanings = set(), set()
    for order in itertools.permutations(PARTICIPANTS[:3]):
        record = functools.reduce(lambda r, who: ENGINE.record_final(r, DecisionPosition(participant=who, position=Position.CONSENT)), order, base)
        representations.add(record.model_dump_json())
        meanings.add(json.dumps({k: v.position.value for k, v in sorted(ENGINE.effective_positions(record).items())}))
    assert len(meanings) == 1 and len(representations) == 1


def test_a_replaced_final_position_keeps_the_canonical_order() -> None:
    base = captured(PARTICIPANTS[:2])
    first = ENGINE.record_final(ENGINE.record_final(base, DecisionPosition(participant="NAV-01", position=Position.SUPPORT)),
                                DecisionPosition(participant="ENG-01", position=Position.SUPPORT))
    again = ENGINE.record_final(first, DecisionPosition(participant="ENG-01", position=Position.CONSENT))
    assert [p.participant for p in again.final_positions] == ["ENG-01", "NAV-01"]
    assert ENGINE.effective_positions(again)["ENG-01"].position is Position.CONSENT


def test_initial_positions_keep_capture_order() -> None:
    record = DecisionRecord(id="d", proposal="p", participants=frozenset({"B", "A"}))
    for who in ("B", "A"):
        record = ENGINE.capture_initial(record, DecisionPosition(participant=who, position=Position.SUPPORT))
    assert [p.participant for p in record.initial_positions] == ["B", "A"]


# ---------------------------------------------------------------- E-DS-2
def log_with(tmp_path: Path) -> EventStore:
    return EventStore(tmp_path / "decisions.jsonl")


def decision_events(store: EventStore) -> list[Event]:
    return [e for e in store.events() if e.event_type == "decision"]


def test_a_second_resolution_of_one_id_that_does_not_supersede_the_first_is_a_conflict(tmp_path: Path) -> None:
    store = log_with(tmp_path)
    ENGINE.resolve(captured(), "consensus", "ship it", event_store=store)
    ENGINE.resolve(captured(proposal="another proposal, same id"), "escalation", "escalate instead", event_store=store)
    with pytest.raises(DecisionConflict, match="without superseding"):
        replay_decisions(store.events())


def test_an_identical_redelivery_is_ignored(tmp_path: Path) -> None:
    store = log_with(tmp_path)
    resolved = ENGINE.resolve(captured(), "consensus", "ship it", event_store=store)
    store.append(decision_events(store)[0].model_copy(update={"id": "redelivered", "seq": None, "log_id": None, "prev_hash": None, "event_hash": None}))
    assert len(decision_events(store)) == 2
    assert replay_decisions(store.events())["d1"] == resolved
    assert len(replay_decision_history(store.events())["d1"]) == 1


def test_an_explicit_supersession_extends_the_history_and_never_rewrites_it(tmp_path: Path) -> None:
    store = log_with(tmp_path)
    first = ENGINE.resolve(captured(), "consensus", "ship it", event_store=store)
    first_event = decision_events(store)[-1].id
    second = ENGINE.resolve(captured(proposal="revised"), "escalation", "escalate instead", event_store=store, supersedes=first_event)
    history = replay_decision_history(store.events())["d1"]
    assert [record.resolution for _, record in history] == ["consensus", "escalation"]
    assert history[0][1] == first and history[1][1] == second
    assert replay_decisions(store.events())["d1"] == second


@pytest.mark.parametrize("wrong", ["not-an-event", "the-head-is-someone-else"])
def test_a_supersession_that_names_the_wrong_event_is_a_conflict(tmp_path: Path, wrong: str) -> None:
    store = log_with(tmp_path)
    ENGINE.resolve(captured(), "consensus", "ship it", event_store=store)
    ENGINE.resolve(captured(proposal="revised"), "escalation", "escalate", event_store=store, supersedes=wrong)
    with pytest.raises(DecisionConflict):
        replay_decisions(store.events())


def test_a_supersession_of_an_already_superseded_event_is_a_conflict(tmp_path: Path) -> None:
    store = log_with(tmp_path)
    ENGINE.resolve(captured(), "consensus", "one", event_store=store)
    root = decision_events(store)[-1].id
    ENGINE.resolve(captured(proposal="two"), "escalation", "two", event_store=store, supersedes=root)
    ENGINE.resolve(captured(proposal="three"), "consensus", "three", event_store=store, supersedes=root)  # forks the chain
    with pytest.raises(DecisionConflict):
        replay_decisions(store.events())


def test_a_first_event_cannot_claim_to_supersede_something(tmp_path: Path) -> None:
    store = log_with(tmp_path)
    ENGINE.resolve(captured(), "consensus", "ship it", event_store=store, supersedes="ghost")
    with pytest.raises(DecisionConflict, match="not an earlier decision"):
        replay_decisions(store.events())


def test_different_ids_never_interfere(tmp_path: Path) -> None:
    store = log_with(tmp_path)
    ENGINE.resolve(captured(record_id="a"), "consensus", "x", event_store=store)
    ENGINE.resolve(captured(record_id="b", proposal="q"), "escalation", "y", event_store=store)
    assert {k: v.resolution for k, v in replay_decisions(store.events()).items()} == {"a": "consensus", "b": "escalation"}
