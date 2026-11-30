"""Trusted-host adapter for transport-bound local decision capture.

The host must isolate the event store and this adapter from untrusted workers.
This does not authorize consequential dispatch or establish durable identity.
"""
import ssl

from ..mcp.mtls_sessions import MutualTLSSessions, SessionIdentity
from ..models import DecisionPosition
from .lifecycle import DecisionLifecycle


class TransportDecisionCapture:
    def __init__(self, sessions: MutualTLSSessions, lifecycle: DecisionLifecycle) -> None:
        self._sessions = sessions
        self._lifecycle = lifecycle

    def capture_initial(self, connection: ssl.SSLSocket, position: DecisionPosition) -> None:
        def capture(identity: SessionIdentity) -> None:
            if position.participant != identity.crew_id:
                raise ValueError("position participant does not match authenticated session")
            self._lifecycle.capture_initial(
                position, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}"
            )

        self._sessions.run_authenticated(connection, capture)
