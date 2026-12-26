"""Exercise the prototype through real local TLS handshakes, not fake principals."""
import hashlib
import shutil
import socket
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event as ThreadEvent
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from long_haul.decisions import (
    DecisionLifecycle,
    DecisionRecord,
    NarrowObjectionCommand,
    RaiseObjectionCommand,
)
from long_haul.decisions.repository_evidence import (
    RepositoryEvidenceBinding,
    RepositoryResolutionGrant,
)
from long_haul.decisions.transport import (
    DecisionResolutionGrant,
    TransportDecisionCapture,
)
from long_haul.events import EventStore
from long_haul.mcp.mtls_sessions import MutualTLSSessions, SessionIdentity
from long_haul.models import DecisionPosition, Position
from long_haul.work.contracts import EvidenceState, WorkDisposition


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("real mTLS fixture requires openssl")
    root = tmp_path_factory.mktemp("mtls")

    def run(*args):
        subprocess.run(["openssl", *args], cwd=root, check=True, timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=fixture-ca",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash",
        "-keyout", "ca.key", "-out", "ca.pem")
    (root / "newcerts").mkdir()
    (root / "index.txt").write_text("")
    (root / "serial").write_text("1000\n")
    (root / "ca.cnf").write_text("""[ca]
default_ca = local
[local]
database = index.txt
new_certs_dir = newcerts
certificate = ca.pem
private_key = ca.key
serial = serial
default_md = sha256
policy = policy_any
unique_subject = no
[policy_any]
commonName = supplied
[server_cert]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
[client_cert]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
""")
    start = datetime.now(UTC) - timedelta(minutes=1)
    for name, subject in (("server", "localhost"), ("a", "client-a"), ("b", "client-b"),
                          ("next", "client-next"), ("long", "client-long")):
        run("req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={subject}",
            "-keyout", f"{name}.key", "-out", f"{name}.csr")
        end = start + (timedelta(days=1) if name == "long" else timedelta(minutes=11))
        run("ca", "-batch", "-notext", "-config", "ca.cnf", "-in", f"{name}.csr",
            "-extensions", "server_cert" if name == "server" else "client_cert",
            "-startdate", start.strftime("%y%m%d%H%M%SZ"), "-enddate", end.strftime("%y%m%d%H%M%SZ"),
            "-out", f"{name}.pem")
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=rogue",
        "-keyout", "rogue.key", "-out", "rogue.pem")
    return root


def fingerprint(root: Path, name: str) -> str:
    der = ssl.PEM_cert_to_DER_cert((root / f"{name}.pem").read_text())
    return hashlib.sha256(der).hexdigest()


def contexts(root: Path, client: str):
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(root / "server.pem", root / "server.key")
    server.load_verify_locations(root / "ca.pem")
    server.verify_mode = ssl.CERT_REQUIRED
    server.verify_flags |= ssl.VERIFY_X509_STRICT
    peer = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(root / "ca.pem"))
    peer.verify_flags |= ssl.VERIFY_X509_STRICT
    peer.load_cert_chain(root / f"{client}.pem", root / f"{client}.key")
    return server, peer


def connect(server, client):
    first, second = socket.socketpair()
    first.settimeout(5)
    second.settimeout(5)
    server_sock = server.wrap_socket(first, server_side=True, do_handshake_on_connect=False)
    client_sock = client.wrap_socket(second, server_hostname="localhost", do_handshake_on_connect=False)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(server_sock.do_handshake), executor.submit(client_sock.do_handshake)]
        for future in futures:
            future.result(timeout=10)
    return server_sock, client_sock


def test_transport_capture_uses_live_session_and_does_not_reveal_other_positions(certificates, tmp_path):
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    sessions.activate(SessionIdentity("crew-a", "session-a", "embodiment-a", now + timedelta(minutes=5)),
                      fingerprint(certificates, "a"), now - timedelta(seconds=1))
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"crew-a", "crew-b"}),
                                         actor="crew-a", source="trusted-fixture")
    adapter = TransportDecisionCapture(sessions, lifecycle)
    server_sock, client_sock = connect(server, client)
    try:
        with pytest.raises(ValueError, match="does not match authenticated"):
            adapter.capture_initial(server_sock, DecisionPosition(participant="crew-b", position=Position.SUPPORT))
        assert len(store.events()) == 1
        assert adapter.capture_initial(server_sock, DecisionPosition(participant="crew-a", position=Position.SUPPORT)) is None
        assert store.events()[-1].actor == "crew-a"
        assert store.events()[-1].source == "mtls-session:session-a"
        sessions.revoke("session-a")
        with pytest.raises(ValueError, match="revoked"):
            adapter.capture_initial(server_sock, DecisionPosition(participant="crew-a", position=Position.SUPPORT))
        assert len(store.events()) == 2
    finally:
        server_sock.close()
        client_sock.close()


def test_revocation_is_serialized_with_authenticated_operation(certificates):
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    sessions.activate(SessionIdentity("crew-a", "session-a", "embodiment-a", now + timedelta(minutes=5)),
                      fingerprint(certificates, "a"), now - timedelta(seconds=1))
    server_sock, client_sock = connect(server, client)
    entered, release, revoking = ThreadEvent(), ThreadEvent(), ThreadEvent()
    def operation(identity):
        entered.set()
        assert release.wait(5)
        return identity.crew_id
    def revoke():
        revoking.set()
        sessions.revoke("session-a")
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            work = executor.submit(sessions.run_authenticated, server_sock, operation)
            assert entered.wait(5)
            removal = executor.submit(revoke)
            assert revoking.wait(5)
            assert not removal.done()
            release.set()
            assert work.result(timeout=5) == "crew-a"
            removal.result(timeout=5)
        with pytest.raises(ValueError, match="revoked"):
            sessions.run_authenticated(server_sock, operation)
    finally:
        release.set()
        server_sock.close()
        client_sock.close()


def test_capture_rechecks_session_inside_append_validation(certificates, tmp_path):
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    sessions.activate(SessionIdentity("crew-a", "session-a", "embodiment-a", now + timedelta(minutes=5)),
                      fingerprint(certificates, "a"), now - timedelta(seconds=1))
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"crew-a"}),
                                         actor="crew-a", source="trusted-fixture")
    adapter = TransportDecisionCapture(sessions, lifecycle)
    server_sock, client_sock = connect(server, client)
    authenticate = sessions.authenticate
    calls = []
    def expiring(connection):
        calls.append(connection)
        if len(calls) == 2:
            raise ValueError("session expired during write")
        return authenticate(connection)
    try:
        with patch.object(sessions, "authenticate", side_effect=expiring), pytest.raises(ValueError, match="expired during write"):
            adapter.capture_initial(server_sock, DecisionPosition(participant="crew-a", position=Position.SUPPORT))
        assert len(calls) == 2
        assert len(store.events()) == 1
    finally:
        server_sock.close()
        client_sock.close()


@pytest.mark.parametrize("operation", ["final", "raise", "narrow"])
def test_other_writes_recheck_session_before_commit(certificates, tmp_path, operation):
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    sessions.activate(SessionIdentity("A", "a", "embodiment", now + timedelta(minutes=5)),
                      fingerprint(certificates, "a"), now - timedelta(seconds=1))
    store = EventStore(tmp_path / "events.jsonl")
    record = DecisionRecord(id="d", proposal="p", participants={"A"}, authority_scopes={"A": {"runtime"}})
    lifecycle = DecisionLifecycle.create(store, record, actor="A", source="fixture")
    adapter = TransportDecisionCapture(sessions, lifecycle)
    server_sock, client_sock = connect(server, client)
    objection = RaiseObjectionCommand(objection_id="o", category="factual", claim="unverified",
                                      scope="runtime", authority_scope="runtime", resolution_predicate_id="verified")
    try:
        adapter.capture_initial(server_sock, DecisionPosition(participant="A", position=Position.SUPPORT))
        if operation == "narrow":
            adapter.raise_objection(server_sock, objection)
        before = store.events()
        authenticate = sessions.authenticate
        calls = []
        def expiring(connection):
            calls.append(connection)
            if len(calls) == 2:
                raise ValueError("session expired during write")
            return authenticate(connection)
        with patch.object(sessions, "authenticate", side_effect=expiring), pytest.raises(ValueError, match="expired during write"):
            if operation == "final":
                adapter.capture_final(server_sock, DecisionPosition(participant="A", position=Position.SUPPORT))
            elif operation == "raise":
                adapter.raise_objection(server_sock, objection)
            else:
                adapter.narrow_own_objection(server_sock, NarrowObjectionCommand(
                    objection_id="o", expected_revision=1, scope="bounded", reason="clarification", evidence_refs=("evidence:1",)))
        assert len(calls) == 2
        assert store.events() == before
    finally:
        server_sock.close()
        client_sock.close()


def test_reveal_rechecks_session_after_reading_history(certificates, tmp_path):
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    sessions.activate(SessionIdentity("A", "a", "embodiment", now + timedelta(minutes=5)),
                      fingerprint(certificates, "a"), now - timedelta(seconds=1))
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"A"}),
                                         actor="A", source="fixture")
    adapter = TransportDecisionCapture(sessions, lifecycle)
    server_sock, client_sock = connect(server, client)
    authenticate = sessions.authenticate
    calls = []
    def expiring(connection):
        calls.append(connection)
        if len(calls) == 2:
            raise ValueError("session expired during read")
        return authenticate(connection)
    try:
        adapter.capture_initial(server_sock, DecisionPosition(participant="A", position=Position.SUPPORT))
        with patch.object(sessions, "authenticate", side_effect=expiring), pytest.raises(ValueError, match="expired during read"):
            adapter.reveal_initial(server_sock)
        assert len(calls) == 2
    finally:
        server_sock.close()
        client_sock.close()


def _check_initial_view(adapter, a, b, other):
    view = adapter.initial_capture_view(b)
    assert (view.decision_id, view.proposal, view.participant) == ("d", "p", "B")
    assert "private-peer-canary" not in repr(view)
    with pytest.raises(ValueError, match="no longer available"):
        adapter.initial_capture_view(a)
    with pytest.raises(ValueError, match="not a decision participant"):
        adapter.initial_capture_view(other)


def test_transport_reveal_requires_complete_capture_and_authenticated_participant(certificates, tmp_path):
    server, client_a = contexts(certificates, "a")
    _, client_b = contexts(certificates, "b")
    _, client_other = contexts(certificates, "next")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    for crew, session, cert in (("A", "a", "a"), ("B", "b", "b"), ("other", "other", "next")):
        sessions.activate(SessionIdentity(crew, session, "embodiment", now + timedelta(minutes=5)),
                          fingerprint(certificates, cert), now - timedelta(seconds=1))
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"A", "B"},
                                                                authority_scopes={"A": {"runtime"}}),
                                         actor="A", source="trusted-fixture")
    adapter = TransportDecisionCapture(sessions, lifecycle)
    connections = [connect(server, peer) for peer in (client_a, client_b, client_other)]
    try:
        a, b, other = (pair[0] for pair in connections)
        adapter.capture_initial(a, DecisionPosition(participant="A", position=Position.CONCERN,
                                                    category="factual", rationale="private-peer-canary"))
        _check_initial_view(adapter, a, b, other)
        with pytest.raises(ValueError, match="before all required"):
            adapter.reveal_initial(a)
        with pytest.raises(ValueError, match="not a decision participant"):
            adapter.reveal_initial(other)
        with pytest.raises(ValueError, match="does not match authenticated"):
            adapter.capture_final(a, DecisionPosition(participant="B", position=Position.SUPPORT))
        adapter.capture_initial(b, DecisionPosition(participant="B", position=Position.CONSENT))
        assert {position.participant for position in adapter.reveal_initial(a)} == {"A", "B"}
        objection = RaiseObjectionCommand(objection_id="objection", category="factual", claim="unverified",
                                          scope="runtime", authority_scope="runtime", resolution_predicate_id="verified")
        with pytest.raises(ValueError, match="not a decision participant"):
            adapter.raise_objection(other, objection)
        assert adapter.raise_objection(b, objection) is None
        assert store.events()[-1].actor == "B"
        assert store.events()[-1].source == "mtls-session:b"
        narrow = NarrowObjectionCommand(objection_id="objection", expected_revision=1,
                                       scope="bounded runtime", reason="clarification", evidence_refs=("fixture:evidence",))
        with pytest.raises(ValueError, match="authenticated raiser"):
            adapter.narrow_own_objection(a, narrow)
        assert adapter.narrow_own_objection(b, narrow) is None
        with pytest.raises(ValueError, match="stale objection revision"):
            adapter.narrow_own_objection(b, narrow)
        assert adapter.capture_final(b, DecisionPosition(participant="B", position=Position.SUPPORT)) is None
        sessions.revoke("b")
        with pytest.raises(ValueError, match="revoked"):
            adapter.reveal_initial(b)
        with pytest.raises(ValueError, match="revoked"):
            adapter.raise_objection(b, objection)
        with pytest.raises(ValueError, match="revoked"):
            adapter.narrow_own_objection(b, narrow)
    finally:
        for pair in connections:
            for sock in pair:
                sock.close()


def test_transport_assessment_uses_only_host_grant_and_rechecks_readback(certificates, tmp_path):
    server, client_a = contexts(certificates, "a")
    _, client_b = contexts(certificates, "b")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    for crew, session, cert in (("A", "a", "a"), ("B", "b", "b")):
        sessions.activate(SessionIdentity(crew, session, "embodiment", now + timedelta(minutes=5)),
                          fingerprint(certificates, cert), now - timedelta(seconds=1))
    store = EventStore(tmp_path / "events.jsonl")
    record = DecisionRecord(id="d", proposal="p", participants={"A", "B"}, authority_scopes={"A": {"runtime"}})
    lifecycle = DecisionLifecycle.create(store, record, actor="A", source="trusted-fixture")
    binding = RepositoryEvidenceBinding(SimpleNamespace(success_predicates=[SimpleNamespace(predicate_id="verified")]),
                                        None, None, None, "result-pin", "packet-pin")
    grant = RepositoryResolutionGrant("d", "o", "A", "runtime", "verified", binding)
    resolution = DecisionResolutionGrant("d", "A", "consent", "approved-action")
    adapter = TransportDecisionCapture(sessions, lifecycle, repository_grant=grant, resolution_grant=resolution)
    a, ca = connect(server, client_a)
    b, cb = connect(server, client_b)
    evaluation = SimpleNamespace(disposition=WorkDisposition.ACCEPTED,
                                 evidence=[SimpleNamespace(predicate_id="verified", state=EvidenceState.PASS)])
    try:
        for sock, crew in ((a, "A"), (b, "B")):
            adapter.capture_initial(sock, DecisionPosition(participant=crew, position=Position.SUPPORT))
        adapter.raise_objection(b, RaiseObjectionCommand(objection_id="o", category="factual", claim="unverified",
                                  scope="runtime", authority_scope="runtime", resolution_predicate_id="verified"))
        before = store.events()
        with pytest.raises(ValueError, match="active objection"):
            adapter.resolve(a)
        assert store.events() == before
        with patch("long_haul.decisions.repository_evidence.readback_repository_attempt",
                   side_effect=[evaluation, ValueError("evidence pin changed")]), pytest.raises(ValueError, match="pin changed"):
            adapter.assess_repository_objection(a, 1)
        assert store.events() == before
        with patch("long_haul.decisions.repository_evidence.readback_repository_attempt", return_value=evaluation) as readback:
            with pytest.raises(ValueError, match="no repository resolution grant"):
                adapter.assess_repository_objection(b, 1)
            assert store.events() == before
            with pytest.raises(ValueError, match="stale"):
                adapter.assess_repository_objection(a, 2)
            assert store.events() == before
            adapter.assess_repository_objection(a, 1)
            assert readback.call_count == 3
        assert store.events()[-1].actor == "A"
        assert store.events()[-1].payload["assessment"] == "satisfied"
        assert store.events()[-1].payload["evidence_ref"] == "repository-evidence:packet-pin"
        adapter.resolve(a)
        assert lifecycle.record.resolution == "consent"
    finally:
        for sock in (a, ca, b, cb):
            sock.close()


def paired_sessions(certificates):
    server, client_a = contexts(certificates, "a")
    _, client_b = contexts(certificates, "b")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    for crew, cert in (("A", "a"), ("B", "b")):
        sessions.activate(SessionIdentity(crew, cert, "embodiment", now + timedelta(minutes=5)),
                          fingerprint(certificates, cert), now - timedelta(seconds=1))
    return server, sessions, client_a, client_b


def test_resolution_is_host_pinned_authenticated_and_rechecked(certificates, tmp_path):
    server, sessions, client_a, client_b = paired_sessions(certificates)
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"A", "B"}),
                                         actor="A", source="fixture")
    grant = DecisionResolutionGrant("d", "A", "consent", "approved-action")
    adapter = TransportDecisionCapture(sessions, lifecycle, resolution_grant=grant)
    a, ca = connect(server, client_a)
    b, cb = connect(server, client_b)
    try:
        adapter.capture_initial(a, DecisionPosition(participant="A", position=Position.SUPPORT))
        with pytest.raises(ValueError, match="no decision resolution grant"):
            adapter.resolve(b)
        with pytest.raises(ValueError, match="initial"):
            adapter.resolve(a)
        adapter.capture_initial(b, DecisionPosition(participant="B", position=Position.SUPPORT))
        before = store.events()
        authenticate = sessions.authenticate
        calls = []
        def expire(connection):
            calls.append(connection)
            if len(calls) == 2:
                raise ValueError("session expired before commit")
            return authenticate(connection)
        with patch.object(sessions, "authenticate", side_effect=expire), pytest.raises(ValueError, match="expired"):
            adapter.resolve(a)
        assert store.events() == before
        adapter.resolve(a)
        assert lifecycle.record.resolution == "consent"
        assert lifecycle.record.action == "approved-action"
        assert (store.events()[-1].actor, store.events()[-1].source) == ("A", "mtls-session:a")
        with pytest.raises(ValueError, match="resolution"):
            adapter.resolve(a)
    finally:
        for sock in (a, ca, b, cb):
            sock.close()


def test_real_tls_sessions_are_distinct_revocable_and_replaceable(certificates):
    server, client_a = contexts(certificates, "a")
    _, client_b = contexts(certificates, "b")
    _, client_next = contexts(certificates, "next")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    a = SessionIdentity("crew-a", "session-a", "embodiment-a", now + timedelta(minutes=5))
    b = SessionIdentity("crew-b", "session-b", "embodiment-b", now + timedelta(minutes=5))
    replacement = SessionIdentity("crew-a", "session-next", "embodiment-next", now + timedelta(minutes=5))
    sessions.activate(a, fingerprint(certificates, "a"), now - timedelta(seconds=1))
    sessions.activate(b, fingerprint(certificates, "b"), now - timedelta(seconds=1))
    sa, ca = connect(server, client_a)
    sb, cb = connect(server, client_b)
    sn, cn = connect(server, client_next)
    try:
        assert sessions.authenticate(sa) == a
        assert sessions.authenticate(sb) == b
        with pytest.raises(ValueError, match="unknown, revoked, or expired"):
            sessions.authenticate(sn)
        sessions.activate(replacement, fingerprint(certificates, "next"), now - timedelta(seconds=1), replaces="session-a")
        with pytest.raises(ValueError, match="unknown, revoked, or expired"):
            sessions.authenticate(sa)
        assert sessions.authenticate(sn) == replacement
        assert sessions.authenticate(sb) == b
        sessions.revoke("session-b")
        with pytest.raises(ValueError, match="unknown, revoked, or expired"):
            sessions.authenticate(sb)
        assert sessions.authenticate(sn) == replacement
        with pytest.raises(ValueError, match="cannot be reused"):
            sessions.activate(b, fingerprint(certificates, "b"), now - timedelta(seconds=1))
    finally:
        for sock in (sa, ca, sb, cb, sn, cn):
            sock.close()


def test_expiry_is_rechecked_for_existing_connection(certificates):
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    identity = SessionIdentity("crew", "session", "embodiment", now + timedelta(minutes=5))
    sessions.activate(identity, fingerprint(certificates, "a"), now - timedelta(seconds=1))
    server_sock, client_sock = connect(server, client)
    try:
        assert sessions.authenticate(server_sock) == identity
        with patch("long_haul.mcp.mtls_sessions.datetime", wraps=datetime) as mocked:
            mocked.now.return_value = now + timedelta(minutes=6)
            with pytest.raises(ValueError, match="expired"):
                sessions.authenticate(server_sock)
    finally:
        server_sock.close()
        client_sock.close()


def test_invalid_replacement_preserves_current_session_and_reused_ids_are_denied(certificates):
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    current = SessionIdentity("crew", "session-a", "old", now + timedelta(minutes=5))
    replacement = SessionIdentity("crew", "session-next", "new", now + timedelta(minutes=5))
    sessions.activate(current, fingerprint(certificates, "a"), now)
    server_sock, client_sock = connect(server, client)
    try:
        with pytest.raises(ValueError, match="current session"):
            sessions.activate(replacement, fingerprint(certificates, "next"), now, replaces="wrong")
        with pytest.raises(ValueError, match="cannot be reused"):
            sessions.activate(replacement, fingerprint(certificates, "a"), now, replaces="session-a")
        assert sessions.authenticate(server_sock) == current
        sessions.revoke("session-a")
        with pytest.raises(ValueError, match="cannot be reused"):
            sessions.activate(current, fingerprint(certificates, "next"), now)
    finally:
        server_sock.close()
        client_sock.close()


def test_long_lived_client_certificate_is_not_a_short_lived_workload_credential(certificates):
    server, client = contexts(certificates, "long")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    sessions.activate(SessionIdentity("crew", "session", "embodiment", now + timedelta(minutes=5)),
                      fingerprint(certificates, "long"), now - timedelta(seconds=1))
    server_sock, client_sock = connect(server, client)
    try:
        with pytest.raises(ValueError, match="certificate lifetime"):
            sessions.authenticate(server_sock)
    finally:
        server_sock.close()
        client_sock.close()


def test_requires_server_verified_connection_and_bounded_session(certificates):
    insecure = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with pytest.raises(ValueError, match="requiring client certificates"):
        MutualTLSSessions(insecure)
    server, client = contexts(certificates, "a")
    sessions = MutualTLSSessions(server)
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="bounded lifetime"):
        sessions.activate(SessionIdentity("crew", "session", "embodiment", now + timedelta(hours=1)),
                          fingerprint(certificates, "a"), now)
    with pytest.raises(ValueError, match="configured mTLS server"):
        sessions.authenticate(object())
    server_sock, client_sock = connect(server, client)
    try:
        with pytest.raises(ValueError, match="unknown, revoked, or expired"):
            sessions.authenticate(server_sock)
        with pytest.raises(ValueError, match="configured mTLS server"):
            sessions.authenticate(client_sock)
    finally:
        server_sock.close()
        client_sock.close()
    other_server, other_client = contexts(certificates, "a")
    other_sock, other_peer = connect(other_server, other_client)
    try:
        with pytest.raises(ValueError, match="configured mTLS server"):
            sessions.authenticate(other_sock)
    finally:
        other_sock.close()
        other_peer.close()


@pytest.mark.parametrize("client_name", [None, "rogue"])
def test_tls_handshake_rejects_missing_or_untrusted_client_certificate(certificates, client_name):
    server, _ = contexts(certificates, "a")
    client = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(certificates / "ca.pem"))
    if client_name:
        client.load_cert_chain(certificates / f"{client_name}.pem", certificates / f"{client_name}.key")
    first, second = socket.socketpair()
    first.settimeout(5)
    second.settimeout(5)
    server_sock = server.wrap_socket(first, server_side=True, do_handshake_on_connect=False)
    client_sock = client.wrap_socket(second, server_hostname="localhost", do_handshake_on_connect=False)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            server_future = executor.submit(server_sock.do_handshake)
            client_future = executor.submit(client_sock.do_handshake)
            with pytest.raises(ssl.SSLError):
                server_future.result(timeout=10)
            try:
                client_future.result(timeout=10)
            except ssl.SSLError:
                pass  # TLS 1.3 can report the server's rejection later on the client.
    finally:
        server_sock.close()
        client_sock.close()
