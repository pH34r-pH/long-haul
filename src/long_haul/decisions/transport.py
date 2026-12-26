"""Trusted-host adapter for transport-bound local decision capture.

The host must isolate the event store and this adapter from untrusted workers.
This does not authorize consequential dispatch or establish durable identity.
"""
import ssl
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime

from ..mcp.mtls_sessions import MutualTLSSessions, SessionIdentity
from ..models import DecisionPosition
from .engine import DecisionEngine, Resolution
from .lifecycle import DecisionLifecycle, DecisionLifecycleEvent, RevealException
from .objections import (
    NarrowObjectionCommand,
    ObjectionLifecycle,
    RaiseObjectionCommand,
)
from .repository_evidence import RepositoryResolutionGrant, repository_assessment


@dataclass(frozen=True)
class InitialCaptureView:
    decision_id: str
    proposal: str
    participant: str


@dataclass(frozen=True)
class DecisionResolutionGrant:
    """Exact resolution admitted by trusted host configuration, not worker input."""
    decision_id: str
    resolver_crew_id: str
    resolution: Resolution
    action: str
    authority_holder: str | None = None


class TransportDecisionCapture:
    def __init__(self, sessions: MutualTLSSessions, lifecycle: DecisionLifecycle,
                 *, repository_grant: RepositoryResolutionGrant | None = None,
                 resolution_grant: DecisionResolutionGrant | None = None,
                 reveal_grant: RevealException | None = None) -> None:
        self._sessions = sessions
        self._lifecycle = lifecycle
        self._repository_grant = deepcopy(repository_grant)
        self._resolution_grant = deepcopy(resolution_grant)
        self._reveal_grant = deepcopy(reveal_grant)

    def _recheck(self, connection: ssl.SSLSocket, identity: SessionIdentity) -> None:
        if self._sessions.authenticate(connection) != identity:
            raise ValueError("authenticated session changed before commit")

    def initial_capture_view(self, connection: ssl.SSLSocket) -> InitialCaptureView:
        """Return only a participant's task view, never another participant's capture."""
        def view(identity: SessionIdentity) -> InitialCaptureView:
            record = self._lifecycle.record
            if identity.crew_id not in record.participants:
                raise ValueError("authenticated session is not a decision participant")
            if record.resolution is not None or any(p.participant == identity.crew_id for p in record.initial_positions):
                raise ValueError("initial capture is no longer available for this participant")
            self._recheck(connection, identity)
            return InitialCaptureView(record.id, record.proposal, identity.crew_id)

        return self._sessions.run_authenticated(connection, view)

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

    def reveal_initial_exception(self, connection: ssl.SSLSocket) -> tuple[DecisionPosition, ...]:
        """Record one host-granted early disclosure before returning its peer positions."""
        def reveal(identity: SessionIdentity) -> tuple[DecisionPosition, ...]:
            grant = self._reveal_grant
            if (grant is None or grant.recipient != identity.crew_id or grant.session_id != identity.session_id
                    or grant.embodiment_id != identity.embodiment_id or grant.decision_id != self._lifecycle.decision_id):
                raise ValueError("no reveal exception grant for authenticated session")

            def recheck() -> None:
                self._recheck(connection, identity)
                if not grant.issued_at <= datetime.now(UTC) < grant.expires_at:
                    raise ValueError("reveal exception is not currently valid")

            recheck()
            record = self._lifecycle.record_reveal_exception(
                grant, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}", precommit=recheck)
            recheck()
            positions = {position.participant: position for position in record.initial_positions}
            return tuple(positions[peer] for peer in grant.peers)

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

    def assess_repository_objection(self, connection: ssl.SSLSocket, expected_revision: int) -> None:
        """Use only the host-configured evidence and resolver; callers cannot choose pins."""
        def assess(identity: SessionIdentity) -> None:
            grant = self._repository_grant
            if grant is None or grant.resolver_crew_id != identity.crew_id:
                raise ValueError("no repository resolution grant for authenticated session")
            record = self._lifecycle.record
            if record.id != grant.decision_id or grant.authority_scope not in record.scopes_for(identity.crew_id):
                raise ValueError("repository resolution grant does not match decision authority")
            ledger = ObjectionLifecycle(self._lifecycle.store, record)
            objection = ledger.projection.get(grant.objection_id)
            if (objection.authority_scope != grant.authority_scope or
                    objection.resolution_predicate_id != grant.predicate_id):
                raise ValueError("repository resolution grant does not match objection")
            def assessment():
                return repository_assessment(grant.evidence, objection_id=grant.objection_id,
                                             expected_revision=expected_revision, predicate_id=grant.predicate_id)
            command = assessment()
            def precommit() -> None:
                self._recheck(connection, identity)
                if assessment() != command:
                    raise ValueError("repository assessment changed before commit")
            ledger.assess_evidence(command, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}",
                                   precommit=precommit)

        self._sessions.run_authenticated(connection, assess)

    def resolve(self, connection: ssl.SSLSocket) -> None:
        """Commit only the host-pinned resolution after replaying current history."""
        def resolve_for_session(identity: SessionIdentity) -> None:
            grant = self._resolution_grant
            if grant is None or grant.resolver_crew_id != identity.crew_id:
                raise ValueError("no decision resolution grant for authenticated session")
            if self._lifecycle.decision_id != grant.decision_id:
                raise ValueError("decision resolution grant does not match decision")
            transition = DecisionLifecycleEvent(operation="resolved", decision_id=grant.decision_id,
                                                resolution=grant.resolution, action=grant.action,
                                                authority_holder=grant.authority_holder)
            self._lifecycle.resolve_guarded(
                transition, actor=identity.crew_id, source=f"mtls-session:{identity.session_id}",
                precommit=lambda: self._recheck(connection, identity),
            )

        self._sessions.run_authenticated(connection, resolve_for_session)
