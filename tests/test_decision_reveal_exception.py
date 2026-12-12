"""Real transport coverage for bounded, recorded early position disclosure."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from test_mtls_sessions import connect, paired_sessions

from long_haul.decisions import DecisionLifecycle, materialize_decision
from long_haul.decisions.engine import DecisionRecord
from long_haul.decisions.lifecycle import RevealException
from long_haul.decisions.transport import TransportDecisionCapture
from long_haul.events import EventStore
from long_haul.models import DecisionPosition, Position

pytest_plugins = ["test_mtls_sessions"]


@pytest.fixture
def partial(certificates, tmp_path):
    server, sessions, client_a, client_b = paired_sessions(certificates)
    a, ca = connect(server, client_a)
    b, cb = connect(server, client_b)
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"A", "B", "C"}),
                                         actor="A", source="trusted-fixture")
    normal = TransportDecisionCapture(sessions, lifecycle)
    normal.capture_initial(a, DecisionPosition(participant="A", position=Position.SUPPORT))
    normal.capture_initial(b, DecisionPosition(participant="B", position=Position.CONCERN,
                                                category="factual", rationale="private peer position"))
    yield sessions, lifecycle, normal, a, b
    for sock in (a, ca, b, cb):
        sock.close()


def _grant(**overrides):
    now = datetime.now(UTC)
    values = {"exception_id": "one", "decision_id": "d", "recipient": "A", "session_id": "a",
              "embodiment_id": "embodiment", "peers": ("B",), "reason": "bounded coordination",
              "issued_at": now - timedelta(seconds=1), "expires_at": now + timedelta(minutes=1)}
    return RevealException(**(values | overrides))


def test_early_reveal_is_specific_authenticated_recorded_and_single_use(partial):
    sessions, lifecycle, normal, a, b = partial
    adapter = TransportDecisionCapture(sessions, lifecycle, reveal_grant=_grant())
    with pytest.raises(ValueError, match="before all required"):
        normal.reveal_initial(a)
    with pytest.raises(ValueError, match="no reveal exception grant"):
        adapter.reveal_initial_exception(b)
    positions = adapter.reveal_initial_exception(a)
    assert [(position.participant, position.rationale) for position in positions] == [("B", "private peer position")]
    event = lifecycle.store.events()[-1]
    assert (event.actor, event.source, event.payload["operation"]) == ("A", "mtls-session:a", "reveal_exception")
    assert event.payload["reveal_exception"]["reason"] == "bounded coordination"
    assert materialize_decision(lifecycle.store.events(), "d") == lifecycle.record
    with pytest.raises(ValueError, match="already used"):
        adapter.reveal_initial_exception(a)
    copied = event.model_copy(update={"id": str(uuid4())}, deep=True)
    with pytest.raises(ValueError, match="already used"):
        materialize_decision([*lifecycle.store.events(), copied], "d")
    with pytest.raises(ValueError, match="already captured"):
        normal.capture_initial(a, DecisionPosition(participant="A", position=Position.CONSENT))


def test_expired_or_unavailable_peer_never_disclosed_or_recorded(partial):
    sessions, lifecycle, _normal, a, _b = partial
    before = lifecycle.store.events()
    now = datetime.now(UTC)
    expired = _grant(issued_at=now - timedelta(minutes=2), expires_at=now - timedelta(minutes=1))
    with pytest.raises(ValueError, match="not currently valid"):
        TransportDecisionCapture(sessions, lifecycle, reveal_grant=expired).reveal_initial_exception(a)
    with pytest.raises(ValueError, match="current capture"):
        TransportDecisionCapture(sessions, lifecycle, reveal_grant=_grant(peers=("C",))).reveal_initial_exception(a)
    assert lifecycle.store.events() == before


def test_session_expiry_before_commit_writes_no_exception(partial, monkeypatch):
    sessions, lifecycle, _normal, a, _b = partial
    adapter = TransportDecisionCapture(sessions, lifecycle, reveal_grant=_grant())
    original = sessions.authenticate
    calls = []
    def expire(connection):
        calls.append(connection)
        if len(calls) == 3:
            raise ValueError("session expired before commit")
        return original(connection)
    before = lifecycle.store.events()
    monkeypatch.setattr(sessions, "authenticate", expire)
    with pytest.raises(ValueError, match="expired before commit"):
        adapter.reveal_initial_exception(a)
    assert lifecycle.store.events() == before


# A fixed pair keeps the six-minute interval intact even in a long suite.
@pytest.mark.parametrize("changes", [{"peers": ("A",)}, {"peers": ("B", "B")}, {"reason": "  "},
                                      {"issued_at": datetime(2026, 1, 1, tzinfo=UTC),
                                       "expires_at": datetime(2026, 1, 1, 0, 6, tzinfo=UTC)}])
def test_exception_grants_are_bounded(changes):
    with pytest.raises(ValueError):
        _grant(**changes)
