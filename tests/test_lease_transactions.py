"""Lease commands are transactions: races between *every* pair of state-writing commands, forced deterministically.

Each race pauses both threads after they read the log and before either appends, so both hold the same stale view; a
command that does not re-validate on conflict then corrupts the log.  Every race asserts that the adversary really fired
(both threads paused, and a conflict was actually raised), and ``test_the_race_harness_detects_unconditional_appends``
re-runs one race with compare-and-append disabled to show the harness can fail.
"""
from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from long_haul.ephemeral import (
    AttemptStatus,
    AttemptTermination,
    FleetLeaseController,
    LeaseLifecycleError,
    ResourceLease,
    VesselLifecycle,
)
from long_haul.events import (
    ConcurrencyConflict,
    Event,
    EventStore,
    ReplayError,
    materialize,
)
from long_haul.events import store as store_module
from long_haul.events.store import ANY_HEAD
from long_haul.models import Resource, Vessel

NOW = datetime.now(UTC)


def vessel(vessel_id: str = "v1", lease_id: str = "L1") -> Vessel:
    return Vessel(
        id=vessel_id, name=vessel_id, class_name="light_craft", lifecycle=VesselLifecycle.EPHEMERAL,
        resources=[Resource(id=f"{vessel_id}-cpu", kind="cpu")],
        lease=ResourceLease(id=lease_id, acquired_at=NOW - timedelta(minutes=1), expires_at=NOW + timedelta(hours=1), renewable=True),
    )


def prepared(tmp_path: Path, *, running: tuple[str, ...] = ()) -> EventStore:
    store = EventStore(tmp_path / "log.jsonl")
    controller = FleetLeaseController(store)
    controller.admit(vessel())
    for attempt_id in running:
        controller.start_attempt(attempt_id=attempt_id, mission_id="M", vessel_id="v1", lease_id="L1")
    return store


class Race:
    """Hold each of ``n`` threads between its first read of the log and its append until all of them have read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, n: int = 2) -> None:
        self.barrier = threading.Barrier(n, timeout=30)
        self.paused = 0
        self.conflicts = 0
        self.active = True  # the hook must not pause the test's own reads once the racing threads are done
        self._lock = threading.Lock()
        original_read = EventStore.read_replay
        original_append = EventStore.append
        seen = threading.local()
        race = self

        def read_replay(store: EventStore, *args, **kwargs):
            out = original_read(store, *args, **kwargs)
            if race.active and not getattr(seen, "done", False):
                seen.done = True
                with race._lock:
                    race.paused += 1
                race.barrier.wait()
            return out

        def append(store: EventStore, event: Event, **kwargs):
            try:
                return original_append(store, event, **kwargs)
            except ConcurrencyConflict:
                with race._lock:
                    race.conflicts += 1
                raise

        monkeypatch.setattr(EventStore, "read_replay", read_replay)
        monkeypatch.setattr(EventStore, "append", append)

    def run(self, store: EventStore, *commands: Callable[[FleetLeaseController], object]) -> list[str]:
        outcomes = [""] * len(commands)

        def worker(index: int, command: Callable[[FleetLeaseController], object]) -> None:
            try:
                command(FleetLeaseController(store))
                outcomes[index] = "accepted"
            except LeaseLifecycleError as exc:
                outcomes[index] = f"refused: {exc}"
            except Exception as exc:  # noqa: BLE001
                outcomes[index] = f"error {type(exc).__name__}: {exc}"

        threads = [threading.Thread(target=worker, args=(i, c)) for i, c in enumerate(commands)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.active = False
        assert not any(t.is_alive() for t in threads), "a command hung"
        assert self.paused == len(commands), f"the adversary did not fire: only {self.paused} threads paused"
        return outcomes


def events(store: EventStore) -> list[Event]:
    return store.events()


def count(store: EventStore, event_type: str, **payload: object) -> int:
    return sum(1 for e in events(store) if e.event_type == event_type and all(e.payload.get(k) == v for k, v in payload.items()))


def start(attempt_id: str = "A") -> Callable[[FleetLeaseController], object]:
    return lambda c: c.start_attempt(attempt_id=attempt_id, mission_id="M", vessel_id="v1", lease_id="L1")


def disappear() -> Callable[[FleetLeaseController], object]:
    return lambda c: c.disappear("v1", "L1")


def renew(minutes: int = 120) -> Callable[[FleetLeaseController], object]:
    return lambda c: c.renew("v1", "L1", NOW + timedelta(minutes=minutes))


def timeout(attempt_id: str = "A") -> Callable[[FleetLeaseController], object]:
    return lambda c: c.record_execution_timeout(attempt_id)


def accepted(outcomes: list[str]) -> int:
    return sum(o == "accepted" for o in outcomes)


# ---------------------------------------------------------------- the five commands, against each other and themselves
def test_two_racing_start_attempts_admit_exactly_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path)
    race = Race(monkeypatch)
    outcomes = race.run(store, start("A"), start("A"))
    assert accepted(outcomes) == 1 and any("attempt id has already been used" in o for o in outcomes), outcomes
    assert count(store, "work_attempt_started", attempt_id="A") == 1
    assert race.conflicts >= 1, "the loser must have lost a real compare-and-append"


def test_start_attempt_racing_disappear_never_leaves_a_running_attempt_on_a_lost_vessel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path)
    race = Race(monkeypatch)
    outcomes = race.run(store, start("A"), disappear())
    state = materialize(events(store))
    assert "v1" in state.unavailable_vessels and accepted(outcomes) >= 1, outcomes
    assert [a.attempt_id for a in state.attempts.values() if a.status is AttemptStatus.RUNNING] == []
    if "A" in state.attempts:  # started first: the disappearance re-read and interrupted it
        assert state.attempts["A"].termination is AttemptTermination.LEASE_LOST
    assert race.conflicts >= 1


def test_two_racing_admissions_of_one_vessel_admit_exactly_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    race = Race(monkeypatch)
    outcomes = race.run(store, lambda c: c.admit(vessel()), lambda c: c.admit(vessel()))
    assert accepted(outcomes) == 1 and any("vessel is already admitted" in o for o in outcomes), outcomes
    assert count(store, "resource_admitted") == 1
    assert race.conflicts >= 1


def test_two_racing_renewals_to_the_same_expiry_renew_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path)
    race = Race(monkeypatch)
    outcomes = race.run(store, renew(120), renew(120))
    assert accepted(outcomes) == 1 and any("must extend the current lease" in o for o in outcomes), outcomes
    assert count(store, "resource_lease_renewed") == 1
    assert race.conflicts >= 1


def test_renewal_racing_disappearance_never_renews_a_lost_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path)
    race = Race(monkeypatch)
    outcomes = race.run(store, renew(120), disappear())
    log = [e.event_type for e in events(store)]
    assert "resource_disappeared" in log, outcomes
    if "resource_lease_renewed" in log:  # renewal committed first; it must precede the disappearance
        assert log.index("resource_lease_renewed") < log.index("resource_disappeared")
    else:
        assert any("stale or vessel is unavailable" in o for o in outcomes), outcomes
    assert race.conflicts >= 1


def test_execution_timeout_racing_disappearance_ends_the_attempt_exactly_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path, running=("A",))
    race = Race(monkeypatch)
    outcomes = race.run(store, timeout("A"), disappear())
    ending = [e for e in events(store) if (e.event_type == "work_attempt_timed_out" and e.payload["attempt_id"] == "A")
              or (e.event_type == "resource_disappeared" and "A" in e.payload.get("interrupted_attempt_ids", []))]
    assert len(ending) == 1, (outcomes, [e.event_type for e in ending])
    final = materialize(events(store)).attempts["A"]
    assert final.status is not AttemptStatus.RUNNING and final.end_event_id == ending[0].id
    assert race.conflicts >= 1


def test_two_racing_execution_timeouts_record_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path, running=("A",))
    race = Race(monkeypatch)
    outcomes = race.run(store, timeout("A"), timeout("A"))
    assert accepted(outcomes) == 1 and any("only a running attempt can time out" in o for o in outcomes), outcomes
    assert count(store, "work_attempt_timed_out", attempt_id="A") == 1
    assert race.conflicts >= 1


def test_many_racing_start_attempts_for_one_id_admit_exactly_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path)
    race = Race(monkeypatch, n=6)
    outcomes = race.run(store, *[start("A")] * 6)
    assert accepted(outcomes) == 1 and all("already been used" in o for o in outcomes if o != "accepted"), outcomes
    assert count(store, "work_attempt_started") == 1


def test_the_race_harness_detects_unconditional_appends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test of the test: with compare-and-append disabled the same race must produce the duplicate attempt."""
    original = EventStore.append
    monkeypatch.setattr(EventStore, "append", lambda self, event, *, expected=ANY_HEAD: original(self, event))
    store = prepared(tmp_path)
    race = Race(monkeypatch)
    outcomes = race.run(store, start("A"), start("A"))
    assert accepted(outcomes) == 2 and count(store, "work_attempt_started", attempt_id="A") == 2, outcomes


# ---------------------------------------------------------------- failure behaviour
def test_contention_that_never_clears_is_a_typed_refusal_that_appends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = prepared(tmp_path)
    before = len(events(store))

    def always_conflict(self, event, **kwargs):
        raise ConcurrencyConflict(__import__("long_haul.events").events.ReplayDiagnostic(str(self.path), 0, 0, "moved"))

    monkeypatch.setattr(EventStore, "append", always_conflict)
    with pytest.raises(LeaseLifecycleError, match="too much contention"):
        FleetLeaseController(store).start_attempt(attempt_id="A", mission_id="M", vessel_id="v1", lease_id="L1")
    monkeypatch.undo()
    assert len(events(store)) == before


def test_commands_fail_closed_on_an_unchained_legacy_log(tmp_path: Path) -> None:
    path = tmp_path / "legacy.jsonl"
    path.write_text(Event(event_type="observation", payload={"n": 1}).model_dump_json() + "\n", encoding="utf-8")
    with pytest.raises(ReplayError, match="hash-chained"):
        FleetLeaseController(EventStore(path)).admit(vessel())


# ---------------------------------------------------------------- the incremental fold equals the full fold
def _command(rng: random.Random, controller: FleetLeaseController, step: int) -> None:
    kind = rng.choice(["admit", "start", "start", "renew", "timeout", "disappear"])
    try:
        if kind == "admit":
            controller.admit(vessel(rng.choice(["v1", "v2", "v3"]), rng.choice(["L1", "L2"])))
        elif kind == "start":
            controller.start_attempt(
                attempt_id=f"a{rng.randint(0, 6)}", mission_id=rng.choice(["M", "N"]),
                vessel_id=rng.choice(["v1", "v2", "v3"]), lease_id=rng.choice(["L1", "L2"]),
            )
        elif kind == "renew":
            controller.renew(rng.choice(["v1", "v2"]), rng.choice(["L1", "L2"]), NOW + timedelta(minutes=61 + step))
        elif kind == "timeout":
            controller.record_execution_timeout(f"a{rng.randint(0, 6)}")
        else:
            controller.disappear(rng.choice(["v1", "v2", "v3"]), rng.choice(["L1", "L2"]))
    except LeaseLifecycleError:
        pass


def test_incremental_state_equals_a_full_replay_after_every_command_and_foreign_append(tmp_path: Path) -> None:
    rng = random.Random(20261129)
    path = tmp_path / "log.jsonl"
    store, foreign = EventStore(path), EventStore(path)
    controller = FleetLeaseController(store)
    for step in range(120):
        if rng.random() < 0.25:  # a writer that bypasses the controller (another process, an adapter)
            foreign.append(Event(event_type="observation", payload={"step": step}))
        _command(rng, controller, step)
        incremental, head = controller._observe()
        full = materialize(EventStore(path).events())
        assert incremental.model_dump() == full.model_dump(), step
        assert head == EventStore(path).checkpoint(), step


def test_the_controller_recovers_when_the_log_is_replaced_underneath_it(tmp_path: Path) -> None:
    path, other = tmp_path / "log.jsonl", tmp_path / "other.jsonl"
    store = EventStore(path)
    controller = FleetLeaseController(store)
    controller.admit(vessel("v1", "L1"))
    controller.start_attempt(attempt_id="A", mission_id="M", vessel_id="v1", lease_id="L1")
    FleetLeaseController(EventStore(other)).admit(vessel("v9", "L9"))
    path.write_bytes(other.read_bytes())  # restored from a different history
    state, _ = controller._observe()
    assert set(state.vessels) == {"v9"} and not state.attempts
    controller.start_attempt(attempt_id="B", mission_id="M", vessel_id="v9", lease_id="L9")
    assert set(materialize(EventStore(path).events()).attempts) == {"B"}


def test_a_command_re_reads_only_what_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = EventStore(tmp_path / "log.jsonl")
    controller = FleetLeaseController(store)
    controller.admit(vessel())
    for n in range(150):
        controller.start_attempt(attempt_id=f"a{n}", mission_id="M", vessel_id="v1", lease_id="L1")
    scanned: list[int] = []
    real = store_module._classify_parsed_record

    def spy(*args, **kwargs):
        scanned.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(store_module, "_classify_parsed_record", spy)
    controller.start_attempt(attempt_id="late", mission_id="M", vessel_id="v1", lease_id="L1")
    assert len(scanned) <= 2, f"a command at n=151 re-read {len(scanned)} records"
    scanned.clear()
    controller.disappear("v1", "L1")
    assert len(scanned) <= 2


def _shared_controller_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controller_factory=FleetLeaseController) -> tuple[list[str], FleetLeaseController, EventStore]:
    store = prepared(tmp_path)
    controller = controller_factory(store)
    controller._observe()  # cache the fold at the current head
    foreign = EventStore(store.path)
    for n in range(3):  # events another writer appended; ruptures are the fold's non-idempotent event, so a double fold shows
        foreign.append(Event(event_type="rupture", payload={"id": f"r{n}"}))
    original = EventStore.read_since

    def slow_read_since(self, *args, **kwargs):
        time.sleep(0.02)  # every observation overlaps with the others unless the controller serialises them
        return original(self, *args, **kwargs)

    monkeypatch.setattr(EventStore, "read_since", slow_read_since)
    outcomes: list[str] = []
    guard = threading.Lock()

    def worker(attempt_id: str) -> None:
        try:
            controller.start_attempt(attempt_id=attempt_id, mission_id="M", vessel_id="v1", lease_id="L1")
            result = "accepted"
        except LeaseLifecycleError as exc:
            result = f"refused: {exc}"
        except (ReplayError, OSError, ValueError) as exc:
            result = f"unexpected: {type(exc).__name__}: {exc}"
        with guard:
            outcomes.append(result)

    threads = [threading.Thread(target=worker, args=(f"a{i % 5}",)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    monkeypatch.undo()
    return outcomes, controller, store


def test_one_controller_may_be_shared_between_threads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The controller used to be stateless; its cached fold must not make sharing one instance unsafe."""
    outcomes, controller, store = _shared_controller_run(tmp_path, monkeypatch)
    assert accepted(outcomes) == 5 and len(outcomes) == 20, outcomes
    assert all(not outcome.startswith("unexpected:") for outcome in outcomes), outcomes
    assert sorted(a.attempt_id for a in materialize(events(store)).attempts.values()) == [f"a{i}" for i in range(5)]
    assert controller._observe()[0].model_dump() == materialize(events(store)).model_dump()


def test_the_shared_controller_test_detects_an_unguarded_fold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test of the test: with the controller's lock removed, overlapping observations double-apply the same suffix."""

    class Unguarded(FleetLeaseController):
        def __init__(self, event_store: EventStore) -> None:
            super().__init__(event_store)

            class NoLock:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            self._lock = NoLock()

    outcomes, controller, store = _shared_controller_run(tmp_path, monkeypatch, Unguarded)
    corrupted = (
        len(outcomes) != 20
        or any(outcome.startswith("unexpected:") for outcome in outcomes)
        or accepted(outcomes) != 5
        or controller._observe()[0].model_dump() != materialize(events(store)).model_dump()
    )
    assert corrupted, "the overlap was not forced: this test cannot tell a guarded fold from an unguarded one"
