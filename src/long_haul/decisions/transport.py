"""Trusted-host adapter for transport-bound local decision capture.

The host must isolate the event store and this adapter from untrusted workers.
This does not authorize consequential dispatch or establish durable identity.
"""
import ssl

from ..mcp.mtls_sessions import MutualTLSSessions, SessionIdentity
from ..models import DecisionPosition
from .engine import DecisionEngine
from .lifecycle import DecisionLifecycle
from .objections import (
    NarrowObjectionCommand,
    ObjectionLifecycle,
    RaiseObjectionCommand,
)


class TransportDecisionCapture:
    def __init__(self, sessions: MutualTLSSessions, lifecycle: DecisionLifecycle) -> None:
        self._sessions = sessions
        self._lifecycle = lifecycle

    def _recheck(self, connection: ssl.SSLSocket, identity: SessionIdentity) -> None:
        if self._sessions.authenticate(connection) != identity:
            raise ValueError("authenticated session changed before commit")

    def capture_initial(self, connection: ssl.SSLSocket, position: DecisionPosition) -> None:
        def capture(identity: SessionIdentity) -> None:
            if position.participant != identity.crew_id:
                raise ValueError("position participant does not match authenticated session")
            self._lifecycle.capture_initial(
                position, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}",
                precommit=lambda: self._recheck(connection, identity)
            )

        self._sessions.run_authenticated(connection, capture)

    def capture_final(self, connection: ssl.SSLSocket, position: DecisionPosition) -> None:
        def capture(identity: SessionIdentity) -> None:
            if position.participant != identity.crew_id:
                raise ValueError("position participant does not match authenticated session")
            self._lifecycle.capture_final(
                position, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}",
                precommit=lambda: self._recheck(connection, identity)
            )

        self._sessions.run_authenticated(connection, capture)

    def reveal_initial(self, connection: ssl.SSLSocket) -> tuple[DecisionPosition, ...]:
        def reveal(identity: SessionIdentity) -> tuple[DecisionPosition, ...]:
            record = self._lifecycle.record
            if identity.crew_id not in record.participants:
                raise ValueError("authenticated session is not a decision participant")
            positions = DecisionEngine().reveal_initial_positions(record)
            self._recheck(connection, identity)
            return positions

        return self._sessions.run_authenticated(connection, reveal)

    def raise_objection(self, connection: ssl.SSLSocket, command: RaiseObjectionCommand) -> None:
        def raise_for_session(identity: SessionIdentity) -> None:
            record = self._lifecycle.record
            if identity.crew_id not in record.participants:
                raise ValueError("authenticated session is not a decision participant")
            ObjectionLifecycle(self._lifecycle.store, record).raise_objection(
                command, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}",
                precommit=lambda: self._recheck(connection, identity)
            )

        self._sessions.run_authenticated(connection, raise_for_session)

    def narrow_own_objection(self, connection: ssl.SSLSocket, command: NarrowObjectionCommand) -> None:
        def narrow_for_session(identity: SessionIdentity) -> None:
            record = self._lifecycle.record
            if identity.crew_id not in record.participants:
                raise ValueError("authenticated session is not a decision participant")
            ledger = ObjectionLifecycle(self._lifecycle.store, record)
            if ledger.projection.get(command.objection_id).raised_by != identity.crew_id:
                raise ValueError("only the authenticated raiser may narrow an objection")
            ledger.narrow(command, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}",
                          precommit=lambda: self._recheck(connection, identity))

        self._sessions.run_authenticated(connection, narrow_for_session)
