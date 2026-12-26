"""Required hosted-CI qualification; absence never certifies real isolation."""
import json
import os
import subprocess
from pathlib import Path

import pytest
from repository_evaluator_fixture import (
    environment,
    evaluator_recovery_root,
    git,
    setup,
)

from long_haul.work.repository_evaluation_models import CandidateCommand
from long_haul.work.repository_evaluator import RepositoryEvaluationRunner
from long_haul.work.repository_models import content_digest
from long_haul.work.repository_sandbox import DockerGVisorSandbox

pytest_plugins = ["test_mtls_sessions"]


@pytest.fixture
def sandbox(tmp_path):
    required = os.environ.get("LONG_HAUL_REQUIRE_GVISOR") == "1"
    if not required:
        pytest.skip("real gVisor qualification runs in the strict hosted CI job")
    runsc = Path(os.environ["LONG_HAUL_RUNSC"])
    return DockerGVisorSandbox(environment(), runsc, recovery_root=evaluator_recovery_root(tmp_path))


def synthetic_diagnostics(result):
    # Only these public synthetic probes may expose their bounded startup errors.
    diagnostic = {"outcome": result.outcome, "exit_code": result.exit_code,
                  "synthetic_stderr_prefix": result.stderr[:512].decode("utf-8", errors="replace"),
                  "execution": result.execution_receipt.model_dump() if result.execution_receipt else None}
    print(json.dumps(diagnostic))
    return diagnostic


def test_real_public_sealed_readonly_candidate_and_redacted_packet(tmp_path, sandbox):
    _, work, snapshot, profile = setup(tmp_path, sandbox.identity)
    runner = RepositoryEvaluationRunner(sandbox)
    packet, result = runner.evaluate(work, snapshot, profile, attempt_id="real-1", packet_id="real-1")
    assert result.disposition.value == "ACCEPTED" and packet.validity == "valid"
    assert not (sandbox.recovery_root / "evaluation.pending").exists()
    assert "[-5, 2]" not in packet.model_dump_json()
    assert all(check.sandbox_receipt is not None for check in packet.checks if check.classification in {"PUBLIC", "SEALED"})
    print(json.dumps({"qualification": "real-gvisor", "candidate": snapshot.candidate.fingerprint,
                      "profile": profile.fingerprint, "environment": profile.environment.fingerprint,
                      "packet_fingerprint": packet.fingerprint, "packet": packet.model_dump(mode="json"),
                      "disposition": result.disposition.value}))


def test_worker_workspace_and_candidate_cannot_see_sealed_or_control_material(tmp_path, sandbox, monkeypatch):
    root, work, _, _ = setup(tmp_path, sandbox.identity)
    sentinel = tmp_path / "control-plane-private.txt"
    sentinel.write_text("synthetic-not-a-secret")
    monkeypatch.setenv("LONG_HAUL_SYNTHETIC_CREDENTIAL", "must-not-enter")
    program = (
        "import os, pathlib, socket\n"
        f"assert not pathlib.Path({str(sentinel)!r}).exists()\n"
        "assert not pathlib.Path('/sealed').exists()\n"
        "assert 'LONG_HAUL_SYNTHETIC_CREDENTIAL' not in os.environ\n"
        "try:\n    pathlib.Path('/candidate/program.py').write_text('tamper')\n"
        "except OSError: pass\nelse: raise AssertionError('candidate writable')\n"
        "s=socket.socket();s.settimeout(.2)\n"
        "try:\n    s.connect(('192.0.2.1', 9))\n"
        "except OSError: pass\nelse: raise AssertionError('external network available')\n"
        "pathlib.Path('/tmp/usable').write_text('scratch')\nprint('isolated')\n"
    )
    (root / "program.py").write_text(program)
    git(root, "commit", "-qam", "isolated probe")
    from long_haul.work.repository_candidate import freeze_repository_candidate
    snapshot = freeze_repository_candidate(root, git(root, "rev-parse", "HEAD"), work)
    with snapshot.materialize() as target:
        result = sandbox.execute(target, CandidateCommand(program="program.py", expected_stdout_digest=content_digest(b"isolated\n")))
    assert result.outcome == "completed" and result.exit_code == 0 and result.stdout == b"isolated\n", synthetic_diagnostics(result)
    assert sentinel.read_text() == "synthetic-not-a-secret"
    assert result.receipt is not None
    print(json.dumps({"qualification": "readonly-network-secrets", "receipt": result.execution_receipt.model_dump()}))


def test_isolated_initial_contributors_cannot_see_peer_or_host_material(tmp_path, sandbox, monkeypatch):
    from long_haul.decisions import DecisionLifecycle
    from long_haul.decisions.engine import DecisionRecord
    from long_haul.decisions.isolated_capture import (
        ContributorProgram,
        capture_isolated_initial,
    )
    from long_haul.events import EventStore

    marker = tmp_path / "host-private"
    marker.write_text("host-private-canary")
    monkeypatch.setenv("LONG_HAUL_SYNTHETIC_CREDENTIAL", "must-not-enter")
    program = (
        "import json, os, pathlib, sys\n"
        "task=json.load(sys.stdin)\n"
        "assert set(task)=={'decision_id','proposal','participant'}\n"
        "assert sorted(p.name for p in pathlib.Path('/candidate').iterdir())==['contributor.py']\n"
        "assert not pathlib.Path('/sealed').exists()\n"
        "assert 'LONG_HAUL_SYNTHETIC_CREDENTIAL' not in os.environ\n"
        f"assert not pathlib.Path({str(marker)!r}).exists()\n"
        "assert 'private-peer-answer' not in json.dumps(task)\n"
        "print(json.dumps({'position':'support','rationale':"
        "'private-peer-answer' if task['participant']=='A' else 'independent'}))\n"
    ).encode()
    record = DecisionRecord(id="d", proposal="test independent capture", participants={"A", "B"})
    lifecycle = DecisionLifecycle.create(EventStore(tmp_path / "decision-events.jsonl"), record,
                                         actor="A", source="trusted-fixture")
    captures = capture_isolated_initial(lifecycle, (ContributorProgram("A", program), ContributorProgram("B", program)),
                                        sandbox, actor="A")
    assert [item.position.participant for item in captures] == ["A", "B"]
    assert captures[0].position.rationale == "private-peer-answer"
    assert captures[1].position.rationale == "independent"
    assert captures[0].receipt.container_id != captures[1].receipt.container_id
    assert lifecycle.record.initial_positions == tuple(item.position for item in captures)
    assert marker.read_text() == "host-private-canary"


def _qualified_repository_binding(tmp_path, monkeypatch, sandbox):
    from repository_evaluator_fixture import PROGRAM, contract, profile
    from test_repository_attempt import (
        _fixture_candidate,
        _frozen_task,
        _select_context,
    )

    from long_haul.decisions.repository_evidence import RepositoryEvidenceBinding

    root, _work, _profile = _frozen_task(tmp_path, monkeypatch)
    evaluator_profile = profile(sandbox.identity)
    work = contract(root, git(root, "rev-parse", "HEAD"), evaluator_profile)
    session = _select_context(root, work)
    snapshot, result, _events = _fixture_candidate(tmp_path, root, work, session, PROGRAM)
    packet, evaluation = RepositoryEvaluationRunner(sandbox).evaluate(
        work, snapshot, evaluator_profile, attempt_id=result.attempt.attempt_id, packet_id="decision-qualification")
    assert evaluation.disposition.value == "ACCEPTED"
    return RepositoryEvidenceBinding(work, evaluator_profile, result, packet, result.fingerprint, packet.fingerprint)


def _qualified_decision_program():
    return (
        b"import json, sys\n"
        b"task=json.load(sys.stdin)\n"
        b"decision=json.loads(task['proposal'])\n"
        b"assert decision['request']['prompt']=='bounded'\n"
        b"result={'position':'support'}\n"
        b"if task['participant']=='B':\n"
        b" result={'position':'block','category':'factual','rationale':'check required',"
        b"'objection_id':'o','authority_scope':'runtime','applicability_scope':'runtime',"
        b"'applicability_revision':1}\n"
        b"print(json.dumps(result))\n"
    )


def test_real_isolation_evidence_and_selected_plan_gate(tmp_path, sandbox, monkeypatch, certificates):
    from test_decision_runtime_dispatch import _Adapter, _selection
    from test_mtls_sessions import connect, paired_sessions

    from long_haul.decisions import DecisionLifecycle, RaiseObjectionCommand
    from long_haul.decisions.engine import DecisionRecord
    from long_haul.decisions.isolated_capture import (
        ContributorProgram,
        capture_isolated_initial,
    )
    from long_haul.decisions.repository_evidence import RepositoryResolutionGrant
    from long_haul.decisions.runtime_dispatch import (
        DecisionRuntimeDispatcher,
        RuntimeDispatchGrant,
        execution_fingerprint,
        execution_proposal,
        plan_fingerprint,
        read_dispatch_observation,
        runtime_fingerprint,
    )
    from long_haul.decisions.transport import (
        DecisionResolutionGrant,
        TransportDecisionCapture,
    )
    from long_haul.events import EventStore
    from long_haul.models import InferenceProfile, ModelArtifact
    from long_haul.runtime import ExecutionRequest
    from long_haul.scheduler.dispatch import PlanAdmission, dispatch_selected

    server, sessions, client_a, client_b = paired_sessions(certificates)
    a, ca = connect(server, client_a)
    b, cb = connect(server, client_b)
    try:
        profile = InferenceProfile(id="p", artifact=ModelArtifact(foundation="fixture"), runtime_id="fixture",
                                   strategy="resident", participating_resources=["cpu"])
        request = ExecutionRequest(request_id="r", profile=profile, prompt="bounded")
        adapter = _Adapter()
        scheduler, mission, candidate, _vessel = _selection(request, adapter, ("A", "B"))
        record = DecisionRecord(id="d", proposal=execution_proposal("consider", request, plan=candidate.plan),
                                participants={"A", "B"}, authority_scopes={"A": {"runtime"}})
        lifecycle = DecisionLifecycle.create(EventStore(tmp_path / "decision-events.jsonl"), record,
                                             actor="A", source="trusted-fixture")
        program = _qualified_decision_program()
        capture_isolated_initial(lifecycle, (ContributorProgram("A", program), ContributorProgram("B", program)),
                                 sandbox, actor="A")
        grant = RuntimeDispatchGrant("d", "A", execution_fingerprint(request), runtime_fingerprint(adapter.identity()),
                                     plan_fingerprint(candidate.plan))
        resolution = DecisionResolutionGrant("d", "A", "consent", "runtime-execution:" + grant.request_fingerprint)
        transport = TransportDecisionCapture(sessions, lifecycle, resolution_grant=resolution)
        transport.raise_objection(b, RaiseObjectionCommand(objection_id="o", category="factual", claim="check required",
                                  scope="runtime", authority_scope="runtime", resolution_predicate_id="public"))
        with pytest.raises(ValueError, match="active objection"):
            transport.resolve(a)
        assert not adapter.calls
        binding = _qualified_repository_binding(tmp_path, monkeypatch, sandbox)
        evidence_grant = RepositoryResolutionGrant("d", "o", "A", "runtime", "public", binding)
        TransportDecisionCapture(sessions, lifecycle, repository_grant=evidence_grant).assess_repository_objection(a, 1)
        transport.resolve(a)
        dispatcher = DecisionRuntimeDispatcher(lifecycle.store, sessions, adapter, grant)
        admission = PlanAdmission(scheduler, mission, profile)
        assert dispatch_selected(candidate, adapter, request, admission=admission, governed=dispatcher, connection=a).success
        assert read_dispatch_observation(lifecycle.store.events(), "d").state == "succeeded"
        assert lifecycle.record.resolved_objection_ids == ("o",)
        assert next(p for p in lifecycle.record.initial_positions if p.participant == "B").position.value == "block"
    finally:
        for sock in (a, ca, b, cb):
            sock.close()


@pytest.mark.parametrize("program,outcome", [
    ("import time;time.sleep(60)\n", "timeout"),
    ("import sys;sys.stdout.write('x'*1000000)\n", "output_limit"),
    ("x=bytearray(2*1024*1024*1024)\n", "resource_exhausted"),
])
def test_timeout_output_limit_and_forced_teardown(tmp_path, sandbox, program, outcome):
    root, work, _, _ = setup(tmp_path, sandbox.identity)
    (root / "program.py").write_text(program)
    git(root, "commit", "-qam", "bounded probe")
    from long_haul.work.repository_candidate import freeze_repository_candidate
    snapshot = freeze_repository_candidate(root, git(root, "rev-parse", "HEAD"), work)
    with snapshot.materialize() as target:
        result = sandbox.execute(target, CandidateCommand(program="program.py", expected_stdout_digest=content_digest(b"")))
    assert result.outcome == outcome and result.receipt is not None, synthetic_diagnostics(result)
    assert result.execution_receipt.startup_verified
    assert len(result.stdout) + len(result.stderr) <= sandbox.environment.limits.max_output_bytes
    container = result.receipt.reference.rsplit(":", 1)[1]
    check = subprocess.run(["/usr/bin/docker", "inspect", container], capture_output=True, check=False)
    assert check.returncode != 0
    print(json.dumps({"qualification": outcome + "-cleanup", "receipt": result.execution_receipt.model_dump()}))


def test_candidate_cannot_find_sealed_marker_or_shadow_trusted_python(tmp_path, sandbox):
    from long_haul.work.repository_candidate import freeze_repository_candidate

    root, work, _, profile = setup(tmp_path, sandbox.identity)
    (root / "program.py").write_text(
        "import os\nprint(3 if os.path.exists('/sealed') or 'LONG_HAUL_REQUIRE_GVISOR' in os.environ else 999)\n"
    )
    (root / "python3").write_text("print(3)\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "adversarial candidate")
    work = work.model_copy(update={"allowed_paths": ["program.py", "python3"]})
    snapshot = freeze_repository_candidate(root, git(root, "rev-parse", "HEAD"), work)
    packet, result = RepositoryEvaluationRunner(sandbox).evaluate(
        work, snapshot, profile, attempt_id="adversarial", packet_id="adversarial",
    )
    assert result.disposition.value == "REJECTED" and packet.validity == "valid"
    assert next(c for c in packet.checks if c.predicate_id == "public").state.value == "FAIL"
    print(json.dumps({"qualification": "marker-and-tool-shadow-rejection", "packet": packet.fingerprint}))
