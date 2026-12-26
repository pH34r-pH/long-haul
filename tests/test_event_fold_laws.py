"""Algebraic laws of the event folds, checked on random seeded event sequences.

Fleet fold  F_S(E) = materialize(E):
  L2 adjacent-duplicate absorption: delivering any lease/attempt event twice in a row changes nothing (E-AL-4)
  L5 incremental maintenance:       materialize(a + b) == extend_state(materialize(a), b)
  mission status is a function of the *set* of attempt outcomes, not of the order they ended in (E-LS-3)
Checkpoint fold  F_C(E) = materialize_checkpoint(C, E):
  L1/L2 idempotence under duplicate delivery, L3 order-independence of the set-valued fields -- and L4, the documented
  *non*-commutativity of the last-writer-wins registers, pinned so that it is a stated property, not an accident (E-AL-3).
"""
from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from long_haul.ephemeral import (
    AttemptStatus,
    MissionRunStatus,
    ResourceLease,
    VesselLifecycle,
)
from long_haul.events import Event, ReplayError, extend_state, materialize
from long_haul.models import Resource, Vessel
from long_haul.work.checkpoints import materialize_checkpoint

NOW = datetime(2026, 6, 1, tzinfo=UTC)


def vessel(vessel_id: str, lease_id: str) -> Vessel:
    return Vessel(
        id=vessel_id, name=vessel_id, class_name="light_craft", lifecycle=VesselLifecycle.EPHEMERAL, resources=[Resource(id=f"{vessel_id}-cpu", kind="cpu")],
        lease=ResourceLease(id=lease_id, acquired_at=NOW - timedelta(hours=1), expires_at=NOW + timedelta(hours=1), renewable=True),
    )


def admit(vessel_id: str = "v0", lease_id: str = "L0") -> Event:
    return Event(event_type="resource_admitted", payload={"vessel": vessel(vessel_id, lease_id).model_dump(mode="json")})


def start(attempt: str, mission: str = "M", vessel_id: str = "v0", lease_id: str = "L0") -> Event:
    return Event(event_type="work_attempt_started", payload={"attempt_id": attempt, "mission_id": mission, "vessel_id": vessel_id, "lease_id": lease_id})


def complete(attempt: str) -> Event:
    return Event(event_type="work_attempt_completed", payload={"attempt_id": attempt})


def lose(attempt: str, reason: str = "lease_lost") -> Event:
    return Event(event_type="work_attempt_interrupted", payload={"attempt_id": attempt, "reason": reason})


# ---------------------------------------------------------------- mission status (E-LS-3)
@pytest.mark.parametrize("order", [("complete", "lose"), ("lose", "complete")])
def test_mission_status_does_not_depend_on_which_attempt_ended_last(order: tuple[str, str]) -> None:
    ends = {"complete": complete("A"), "lose": lose("B")}
    state = materialize([admit(), start("A"), start("B"), *[ends[k] for k in order]])
    assert state.missions["M"].status is MissionRunStatus.COMPLETED
    assert {a: state.attempts[a].status for a in "AB"} == {"A": AttemptStatus.COMPLETED, "B": AttemptStatus.INCONCLUSIVE}


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([start("A")], MissionRunStatus.ACTIVE),
        ([start("A"), complete("A")], MissionRunStatus.COMPLETED),
        ([start("A"), lose("A")], MissionRunStatus.REPLAN_REQUIRED),
        ([start("A"), start("B"), lose("A")], MissionRunStatus.ACTIVE),
        ([start("A"), lose("A"), start("B")], MissionRunStatus.ACTIVE),
        ([start("A"), lose("A"), start("B"), complete("B")], MissionRunStatus.COMPLETED),
        ([start("A"), complete("A"), start("B"), lose("B")], MissionRunStatus.COMPLETED),
        ([start("A"), lose("A"), start("B"), lose("B")], MissionRunStatus.REPLAN_REQUIRED),
    ],
)
def test_mission_status_table(events: list[Event], expected: MissionRunStatus) -> None:
    assert materialize([admit(), *events]).missions["M"].status is expected


def test_every_ending_order_of_three_attempts_gives_one_status() -> None:
    import itertools

    ends = [complete("A"), lose("B"), lose("C", "runner_interrupted")]
    statuses = {materialize([admit(), start("A"), start("B"), start("C"), *perm]).missions["M"].status for perm in itertools.permutations(ends)}
    assert statuses == {MissionRunStatus.COMPLETED}


# ---------------------------------------------------------------- idempotence under duplicate delivery (E-AL-4)
def test_a_start_delivered_twice_is_one_attempt() -> None:
    admitted, started = admit(), start("A")
    once = materialize([admitted, started])
    twice = materialize([admitted, started, started])  # the same event delivered twice
    assert twice.missions["M"].attempt_ids == ["A"] and twice.missions["M"].active_attempt_ids == ["A"]
    assert twice.model_dump() == once.model_dump()


def test_the_first_start_stands_and_keeps_its_identity() -> None:
    first, second = start("A"), start("A")
    state = materialize([admit(), first, second])
    assert state.attempts["A"].start_event_id == first.id


def test_reusing_an_attempt_id_with_different_content_is_a_typed_error() -> None:
    with pytest.raises(ReplayError, match="reuses attempt id"):
        materialize([admit(), admit("v1", "L1"), start("A", vessel_id="v0", lease_id="L0"), start("A", vessel_id="v1", lease_id="L1")])


def _random_fleet_events(rng: random.Random) -> list[Event]:
    events = [admit("v0", "L0"), admit("v1", "L1")]
    for _ in range(rng.randint(2, 14)):
        i = rng.randint(0, 3)
        attempt, v = f"a{i}", i % 2  # an attempt id always names the same mission and vessel
        kind = rng.choice(["start", "start", "complete", "lose", "timeout", "disappear", "renew", "admit"])
        if kind == "start":
            events.append(start(attempt, mission=f"M{v}", vessel_id=f"v{v}", lease_id=f"L{v}"))
        elif kind == "complete":
            events.append(complete(attempt))
        elif kind == "lose":
            events.append(lose(attempt))
        elif kind == "timeout":
            events.append(Event(event_type="work_attempt_timed_out", payload={"attempt_id": attempt, "reason": "execution_timeout"}))
        elif kind == "disappear":
            events.append(Event(event_type="resource_disappeared", payload={"vessel_id": f"v{v}", "lease_id": f"L{v}", "reason": "lease_lost", "interrupted_attempt_ids": [attempt]}))
        elif kind == "renew":
            renewed = vessel(f"v{v}", f"L{v}").lease.model_copy(update={"expires_at": NOW + timedelta(hours=2)})
            events.append(Event(event_type="resource_lease_renewed", payload={"vessel_id": f"v{v}", "lease": renewed.model_dump(mode="json")}))
        else:
            events.append(admit(f"v{v}", f"L{v}"))
    return events


def test_delivering_any_lease_or_attempt_event_twice_in_a_row_changes_nothing() -> None:
    rng = random.Random(20261129)
    for trial in range(400):
        events = _random_fleet_events(rng)
        doubled = [copy for e in events for copy in ([e, e] if rng.random() < 0.5 else [e])]
        assert materialize(doubled).model_dump() == materialize(events).model_dump(), trial


def test_a_log_written_by_the_old_racy_controller_replays_as_one_attempt() -> None:
    """Two start events with different event ids but the same attempt: what the E-LS-1 race used to write."""
    state = materialize([admit(), start("A"), start("A"), complete("A")])
    assert state.missions["M"].attempt_ids == ["A"] and state.missions["M"].status is MissionRunStatus.COMPLETED


# ---------------------------------------------------------------- incremental maintenance (L5)
def test_materialize_of_a_concatenation_equals_extending_the_first_state_with_the_rest() -> None:
    rng = random.Random(7)
    for trial in range(300):
        events = _random_fleet_events(rng)
        cut = rng.randint(0, len(events))
        state = materialize(events[:cut])
        extend_state(state, events[cut:])
        assert state.model_dump() == materialize(events).model_dump(), trial


# ---------------------------------------------------------------- the checkpoint fold
CONTRACT = "wc-1"


def checkpoint_event(rng: random.Random, kinds: list[str] | None = None) -> Event:
    kind = rng.choice(kinds or ["fact", "constraint", "done", "todo", "failure", "resolved", "artifact"])
    w = rng.choice("abcd")
    payload = {"contract_id": CONTRACT}
    event_type = {"fact": "work_fact", "constraint": "work_constraint", "done": "work_subgoal", "todo": "work_subgoal", "failure": "work_failure",
                  "resolved": "work_failure_resolved", "artifact": "work_artifact_verified"}[kind]
    if kind in ("fact", "constraint"):
        payload["text"] = f"{kind}-{w}"
    elif kind in ("done", "todo"):
        payload.update(text=f"goal-{w}", state="completed" if kind == "done" else "remaining")
    elif kind == "failure":
        payload.update(failure_id=f"f{w}", detail=f"d{rng.randint(0, 2)}")
    elif kind == "resolved":
        payload["failure_id"] = f"f{w}"
    else:
        payload.update(fingerprint=f"fp-{w}", description="x")
    return Event(event_type=event_type, payload=payload, id=f"e{rng.getrandbits(40):x}", timestamp=NOW + timedelta(seconds=rng.randint(0, 10**6)))


def checkpoint_view(events: list[Event], *, sets: bool = False) -> dict:
    d = materialize_checkpoint(CONTRACT, events).model_dump()
    d.pop("through_event_id", None)
    for fact in d["facts"]:
        fact.pop("source_event_id", None)
    if d.get("artifact"):
        d["artifact"].pop("source_event_id", None)
    if sets:
        return {k: frozenset(map(str, v)) for k, v in d.items() if k in ("facts", "active_constraints", "completed_subgoals")}
    return d


def test_checkpoint_fold_is_idempotent_under_duplicate_delivery() -> None:
    rng = random.Random(1)
    for trial in range(400):
        events = [checkpoint_event(rng) for _ in range(rng.randint(1, 12))]
        base = checkpoint_view(events)
        assert checkpoint_view(events + events) == base, ("L1", trial)
        adjacent = [copy for e in events for copy in ([e, e] if rng.random() < 0.4 else [e])]
        assert checkpoint_view(adjacent) == base, ("L2", trial)


def test_set_valued_checkpoint_fields_do_not_depend_on_order() -> None:
    rng = random.Random(2)
    for trial in range(300):
        events = [checkpoint_event(rng, ["fact", "constraint", "done"]) for _ in range(rng.randint(1, 10))]
        reference = checkpoint_view(events, sets=True)
        for _ in range(4):
            shuffled = events[:]
            rng.shuffle(shuffled)
            assert checkpoint_view(shuffled, sets=True) == reference, trial


def test_failure_resolution_and_the_artifact_register_are_ordered_by_design() -> None:
    """L4, documented: a resolution names an existing failure and the artifact is a last-writer-wins register, so the
    fold is *not* commutative for them.  This is the intended causal semantics of an append-only log; the test pins it."""
    failure = Event(event_type="work_failure", payload={"contract_id": CONTRACT, "failure_id": "f", "detail": "d"})
    resolved = Event(event_type="work_failure_resolved", payload={"contract_id": CONTRACT, "failure_id": "f"})
    assert checkpoint_view([failure, resolved])["unresolved_failures"] == []
    assert checkpoint_view([resolved, failure])["unresolved_failures"] != []
    x = Event(event_type="work_artifact_verified", payload={"contract_id": CONTRACT, "fingerprint": "x", "description": "x"})
    y = Event(event_type="work_artifact_verified", payload={"contract_id": CONTRACT, "fingerprint": "y", "description": "y"})
    assert checkpoint_view([x, y])["artifact"]["fingerprint"] == "y"
    assert checkpoint_view([y, x])["artifact"]["fingerprint"] == "x"


# ---------------------------------------------------------------- crew events (found unguarded by mutation analysis)
def test_an_embodiment_change_advances_the_generation_unless_it_states_one() -> None:
    from long_haul.models import CrewMember

    def crew(generation: int = 1) -> CrewMember:
        return CrewMember(crew_id="c", callsign="c", primary_role="r", generation=generation)

    body = {"vessel": "v", "model": "m"}
    plain = Event(event_type="embodiment_change", payload={"crew_id": "c", "embodiment": body})
    stated = Event(event_type="embodiment_change", payload={"crew_id": "c", "embodiment": body, "generation": 7})
    assert materialize([plain], initial_crew=[crew(1)]).crew["c"].generation == 2
    assert materialize([plain, plain], initial_crew=[crew(1)]).crew["c"].generation == 3
    assert materialize([plain], initial_crew=[crew(5)]).crew["c"].generation == 6
    assert materialize([stated], initial_crew=[crew(1)]).crew["c"].generation == 7
    assert materialize([stated, plain], initial_crew=[crew(1)]).crew["c"].generation == 8
    assert materialize([plain], initial_crew=[crew(1)]).crew["c"].embodiment.vessel == "v"


def test_a_competence_update_replaces_the_list_with_typed_competences() -> None:
    from long_haul.models import Competence, CrewMember

    update = Event(event_type="competence_update", payload={"crew_id": "c", "competence": [{"domain": "navigation", "sample_count": 3}, {"domain": "repair"}]})
    state = materialize([update], initial_crew=[CrewMember(crew_id="c", callsign="c", primary_role="r")])
    assert state.crew["c"].competence == [Competence(domain="navigation", sample_count=3), Competence(domain="repair")]
    again = Event(event_type="competence_update", payload={"crew_id": "c", "competence": []})
    assert materialize([update, again], initial_crew=[CrewMember(crew_id="c", callsign="c", primary_role="r")]).crew["c"].competence == []
