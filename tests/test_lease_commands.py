"""Each lease command accepts exactly what its contract allows and refuses the rest, branch by branch.

The transactional rewrite moved every command's validation into one closure per command; this pins each refusal and the
accepted path so a change to any condition is caught.  Times are explicit (``at=``) so expiry branches are exercised.
"""
from __future__ import annotations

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
from long_haul.events import Event, EventStore, ReplayError, materialize
from long_haul.events import store as store_module
from long_haul.models import Resource, Vessel

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


def vessel(vessel_id: str = "v1", lease_id: str = "L1", *, renewable: bool = True, expires: datetime | None = T0 + HOUR, lifecycle=VesselLifecycle.EPHEMERAL) -> Vessel:
    return Vessel(
        id=vessel_id, name=vessel_id, class_name="light_craft", lifecycle=lifecycle, resources=[Resource(id=f"{vessel_id}-cpu", kind="cpu")],
        lease=ResourceLease(id=lease_id, acquired_at=T0, expires_at=expires, renewable=renewable),
    )


@pytest.fixture
def fleet(tmp_path: Path):
    store = EventStore(tmp_path / "log.jsonl")
    controller = FleetLeaseController(store)
    controller.admit(vessel(), at=T0)
    return store, controller


def state(store: EventStore):
    return materialize(store.events())


# ---------------------------------------------------------------- admit
def test_admit_refuses_a_persistent_vessel_and_a_vessel_without_a_lease(tmp_path: Path) -> None:
    controller = FleetLeaseController(EventStore(tmp_path / "log.jsonl"))
    persistent = Vessel(id="p", name="p", class_name="station", resources=[Resource(id="p-cpu", kind="cpu")])
    with pytest.raises(LeaseLifecycleError, match="requires an ephemeral or external vessel with a lease"):
        controller.admit(persistent, at=T0)


@pytest.mark.parametrize("at", [T0 - HOUR, T0 + 2 * HOUR], ids=["not-yet-active", "expired"])
def test_admit_refuses_an_inactive_lease(tmp_path: Path, at: datetime) -> None:
    controller = FleetLeaseController(EventStore(tmp_path / "log.jsonl"))
    with pytest.raises(LeaseLifecycleError, match="inactive lease"):
        controller.admit(vessel(), at=at)


def test_admit_refuses_a_vessel_that_is_already_admitted_but_allows_it_back_after_it_disappeared(fleet) -> None:
    store, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="already admitted"):
        controller.admit(vessel(), at=T0)
    controller.disappear("v1", "L1", at=T0 + timedelta(minutes=5))
    controller.admit(vessel(lease_id="L2"), at=T0 + timedelta(minutes=6))
    assert "v1" not in state(store).unavailable_vessels and state(store).vessels["v1"].lease.id == "L2"


# ---------------------------------------------------------------- renew
@pytest.mark.parametrize(
    ("vessel_id", "lease_id", "message"),
    [("nope", "L1", "stale or vessel is unavailable"), ("v1", "WRONG", "stale or vessel is unavailable")],
)
def test_renew_refuses_an_unknown_vessel_and_a_stale_lease_id(fleet, vessel_id: str, lease_id: str, message: str) -> None:
    _, controller = fleet
    with pytest.raises(LeaseLifecycleError, match=message):
        controller.renew(vessel_id, lease_id, T0 + 2 * HOUR, at=T0 + timedelta(minutes=1))


def test_renew_refuses_an_unavailable_vessel(fleet) -> None:
    _, controller = fleet
    controller.disappear("v1", "L1", at=T0 + timedelta(minutes=1))
    with pytest.raises(LeaseLifecycleError, match="stale or vessel is unavailable"):
        controller.renew("v1", "L1", T0 + 2 * HOUR, at=T0 + timedelta(minutes=2))


def test_renew_refuses_a_lease_that_does_not_support_renewal(tmp_path: Path) -> None:
    controller = FleetLeaseController(EventStore(tmp_path / "log.jsonl"))
    controller.admit(vessel(renewable=False), at=T0)
    with pytest.raises(LeaseLifecycleError, match="does not support renewal"):
        controller.renew("v1", "L1", T0 + 2 * HOUR, at=T0 + timedelta(minutes=1))


@pytest.mark.parametrize(
    ("at", "new_expiry"),
    [(T0 + 2 * HOUR, T0 + 3 * HOUR), (T0 + timedelta(minutes=30), T0 + timedelta(minutes=20)), (T0 + timedelta(minutes=30), T0 + timedelta(minutes=30))],
    ids=["already-expired", "new-expiry-in-the-past", "new-expiry-is-now"],
)
def test_renew_refuses_after_expiry_or_into_the_past(fleet, at: datetime, new_expiry: datetime) -> None:
    _, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="cannot be renewed after expiry"):
        controller.renew("v1", "L1", new_expiry, at=at)


@pytest.mark.parametrize("new_expiry", [T0 + HOUR, T0 + HOUR - timedelta(minutes=1)], ids=["same-expiry", "earlier-expiry"])
def test_renew_must_extend_the_current_lease(fleet, new_expiry: datetime) -> None:
    _, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="must extend the current lease"):
        controller.renew("v1", "L1", new_expiry, at=T0 + timedelta(minutes=1))


def test_renew_extends_the_lease_and_a_lease_without_expiry_can_be_given_one(fleet, tmp_path: Path) -> None:
    store, controller = fleet
    controller.renew("v1", "L1", T0 + 2 * HOUR, at=T0 + timedelta(minutes=1))
    assert state(store).vessels["v1"].lease.expires_at == T0 + 2 * HOUR
    open_ended = FleetLeaseController(EventStore(tmp_path / "other.jsonl"))
    open_ended.admit(vessel(expires=None), at=T0)
    open_ended.renew("v1", "L1", T0 + 5 * HOUR, at=T0 + timedelta(minutes=1))
    assert materialize(open_ended.event_store.events()).vessels["v1"].lease.expires_at == T0 + 5 * HOUR


# ---------------------------------------------------------------- start_attempt
def start(controller: FleetLeaseController, attempt_id: str = "A", *, vessel_id: str = "v1", lease_id: str = "L1", at: datetime | None = None, **extra):
    return controller.start_attempt(attempt_id=attempt_id, mission_id="M", vessel_id=vessel_id, lease_id=lease_id, at=at or T0 + timedelta(minutes=1), **extra)


@pytest.mark.parametrize(("vessel_id", "lease_id"), [("nope", "L1"), ("v1", "WRONG")])
def test_start_refuses_an_unknown_vessel_and_a_mismatched_lease(fleet, vessel_id: str, lease_id: str) -> None:
    _, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="no matching available lease"):
        start(controller, vessel_id=vessel_id, lease_id=lease_id)


def test_start_refuses_an_unavailable_vessel(fleet) -> None:
    _, controller = fleet
    controller.disappear("v1", "L1", at=T0 + timedelta(minutes=1))
    with pytest.raises(LeaseLifecycleError, match="no matching available lease"):
        start(controller)


@pytest.mark.parametrize("at", [T0 - HOUR, T0 + HOUR, T0 + 2 * HOUR], ids=["before-acquisition", "at-expiry (exclusive)", "after-expiry"])
def test_start_refuses_a_lease_that_is_not_active(fleet, at: datetime) -> None:
    _, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="expired or not yet active"):
        start(controller, at=at)


def test_start_records_the_attempt_and_refuses_to_reuse_its_id(fleet) -> None:
    store, controller = fleet
    start(controller, restartable=True)
    attempt = state(store).attempts["A"]
    assert attempt.status is AttemptStatus.RUNNING and attempt.restartable and (attempt.vessel_id, attempt.lease_id, attempt.mission_id) == ("v1", "L1", "M")
    with pytest.raises(LeaseLifecycleError, match="already been used"):
        start(controller)


# ---------------------------------------------------------------- disappear
def test_disappear_accepts_only_lease_loss_and_runner_interruption(fleet) -> None:
    _, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="must be lease_lost or runner_interrupted"):
        controller.disappear("v1", "L1", reason=AttemptTermination.EXECUTION_TIMEOUT, at=T0)


@pytest.mark.parametrize(("vessel_id", "lease_id"), [("nope", "L1"), ("v1", "WRONG")])
def test_disappear_refuses_an_unknown_vessel_and_a_stale_lease(fleet, vessel_id: str, lease_id: str) -> None:
    _, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="stale or vessel is already unavailable"):
        controller.disappear(vessel_id, lease_id, at=T0 + timedelta(minutes=1))


def test_disappear_twice_is_refused(fleet) -> None:
    _, controller = fleet
    controller.disappear("v1", "L1", at=T0 + timedelta(minutes=1))
    with pytest.raises(LeaseLifecycleError, match="already unavailable"):
        controller.disappear("v1", "L1", at=T0 + timedelta(minutes=2))


def test_disappear_interrupts_exactly_the_running_attempts_of_that_vessel_and_lease(fleet) -> None:
    store, controller = fleet
    controller.admit(vessel("v2", "L2"), at=T0)
    for attempt_id, vessel_id, lease_id in (("A", "v1", "L1"), ("B", "v1", "L1"), ("C", "v2", "L2")):
        start(controller, attempt_id, vessel_id=vessel_id, lease_id=lease_id)
    store.append(Event(event_type="work_attempt_completed", payload={"attempt_id": "B"}))  # B is finished: it must not be interrupted
    store.append(Event(event_type="work_attempt_started", payload={"attempt_id": "D", "mission_id": "M", "vessel_id": "v1", "lease_id": "L-old"}))
    event = controller.disappear("v1", "L1", reason=AttemptTermination.RUNNER_INTERRUPTED, at=T0 + timedelta(minutes=5))
    assert event.payload["interrupted_attempt_ids"] == ["A"]
    attempts = state(store).attempts
    assert (attempts["A"].status, attempts["A"].termination) == (AttemptStatus.INCONCLUSIVE, AttemptTermination.RUNNER_INTERRUPTED)
    assert attempts["B"].status is AttemptStatus.COMPLETED
    assert attempts["C"].status is AttemptStatus.RUNNING and attempts["D"].status is AttemptStatus.RUNNING


# ---------------------------------------------------------------- record_execution_timeout
def test_timeout_needs_a_running_attempt(fleet) -> None:
    store, controller = fleet
    with pytest.raises(LeaseLifecycleError, match="only a running attempt can time out"):
        controller.record_execution_timeout("ghost", at=T0)
    start(controller)
    controller.record_execution_timeout("A", at=T0 + timedelta(minutes=2))
    attempt = state(store).attempts["A"]
    assert (attempt.status, attempt.termination) == (AttemptStatus.TIMED_OUT, AttemptTermination.EXECUTION_TIMEOUT)
    with pytest.raises(LeaseLifecycleError, match="only a running attempt can time out"):
        controller.record_execution_timeout("A", at=T0 + timedelta(minutes=3))
    store.append(Event(event_type="work_attempt_started", payload={"attempt_id": "B", "mission_id": "M", "vessel_id": "v1", "lease_id": "L1"}))
    store.append(Event(event_type="work_attempt_completed", payload={"attempt_id": "B"}))
    with pytest.raises(LeaseLifecycleError, match="only a running attempt can time out"):
        controller.record_execution_timeout("B", at=T0 + timedelta(minutes=4))


# ---------------------------------------------------------------- the cached fold
def test_a_fold_that_fails_halfway_never_leaves_a_half_updated_cache(fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    store, controller = fleet
    controller._observe()
    EventStore(store.path).append(Event(event_type="observation", payload={"n": 1}))
    real = store_module.extend_state
    calls = []

    def broken_once(state_, events_):
        calls.append(1)
        if len(calls) == 1:  # only the incremental fold fails; the cold path (materialize) must be left working
            events_ = list(events_)
            real(state_, events_[:1])  # apply part of the suffix, then fail: the state is now half-updated
            raise RuntimeError("fold failed")
        real(state_, events_)

    monkeypatch.setattr(store_module, "extend_state", broken_once)
    with pytest.raises(RuntimeError, match="fold failed"):  # the failure must reach the caller, not be absorbed
        controller._observe()
    assert controller._observed is None, "a failed fold must discard the cache"
    recovered, _ = controller._observe()  # the next observation starts from a full read
    assert recovered.model_dump() == state(store).model_dump()


def test_commands_fail_closed_on_a_torn_tail_and_on_a_quarantined_record(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    controller = FleetLeaseController(EventStore(path))
    controller.admit(vessel(), at=T0)
    with path.open("ab") as handle:
        handle.write(b'{"event_type":"obser')
    with pytest.raises(ReplayError):
        start(FleetLeaseController(EventStore(path)))
    EventStore(path).recover_torn_tail()
    head = EventStore(path).checkpoint()
    import json

    from long_haul.events.integrity import compute_event_hash

    future = {"id": "f", "timestamp": "2026-11-27T12:00:00Z", "event_type": "future_event", "actor": None, "source": None, "payload": {}, "schema_version": 1,
              "log_id": head.log_id, "seq": 2, "prev_hash": head.head_hash}
    future["event_hash"] = compute_event_hash(future)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(future) + "\n")
    with pytest.raises(ReplayError):
        start(FleetLeaseController(EventStore(path)))
