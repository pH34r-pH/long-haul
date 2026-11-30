"""Coordinator regressions; real containment is qualified by the gVisor job."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from long_haul.decisions.engine import DecisionRecord
from long_haul.decisions.isolated_capture import (
    ContributorProgram,
    collect_isolated_initial,
)
from long_haul.work.repository_evaluation_models import SandboxExecutionReceipt
from long_haul.work.repository_models import DigestReference, content_digest
from long_haul.work.repository_sandbox import DockerGVisorSandbox, SandboxResult


def _sandbox(monkeypatch, response):
    sandbox = object.__new__(DockerGVisorSandbox)
    sandbox.environment = SimpleNamespace(fingerprint="sha256:" + "e" * 64)
    sandbox.image_id = "sha256:" + "a" * 64
    seen = []

    def execute(root: Path, command):
        assert sorted(path.name for path in root.iterdir()) == ["contributor.py"]
        task = json.loads(command.stdin)
        seen.append((task, root, (root / command.program).read_bytes()))
        stdout = response(task, len(seen))
        receipt = SandboxExecutionReceipt(container_id=f"{len(seen):064x}",
                    environment_fingerprint=sandbox.environment.fingerprint, resolved_image_id=sandbox.image_id,
                    outcome="completed", cleanup="removed", process_stopped=True, startup_verified=True,
                    stdout_digest=content_digest(stdout), stderr_digest=content_digest(b""), exit_code=0)
        reference = DigestReference(reference="urn:long-haul:sandbox:" + receipt.container_id, digest=receipt.fingerprint)
        return SandboxResult("completed", stdout, b"", 0, reference, receipt, startup_verified=True)

    monkeypatch.setattr(sandbox, "execute", execute)
    return sandbox, seen


def test_independent_task_inputs_and_host_assigned_identities(monkeypatch):
    def respond(task, index):
        assert "private-peer-answer" not in json.dumps(task)
        return json.dumps({"position": "support", "rationale": "private-peer-answer" if index == 1 else "own"}).encode()
    sandbox, seen = _sandbox(monkeypatch, respond)
    record = DecisionRecord(id="d", proposal="bounded task", participants={"A", "B"})
    captures = collect_isolated_initial(record, (ContributorProgram("A", b"a"), ContributorProgram("B", b"b")), sandbox)
    assert [item.position.participant for item in captures] == ["A", "B"]
    assert [item[0]["participant"] for item in seen] == ["A", "B"]
    assert seen[0][1] != seen[1][1]
    assert all(not root.exists() for _, root, _ in seen)
    assert captures[0].receipt.container_id != captures[1].receipt.container_id


@pytest.mark.parametrize("output", [b'{"position":"support","participant":"B"}',
                                    b'{"position":"support","position":"block"}',
                                    b'{"position":"block","category":"preference","rationale":"x"}'])
def test_untrusted_identity_and_invalid_positions_rejected(monkeypatch, output):
    sandbox, _ = _sandbox(monkeypatch, lambda _task, _index: output)
    record = DecisionRecord(id="d", proposal="p", participants={"A"})
    with pytest.raises(ValueError):
        collect_isolated_initial(record, (ContributorProgram("A", b"program"),), sandbox)


def test_missing_duplicate_or_partial_participants_are_rejected_before_execution(monkeypatch):
    sandbox, seen = _sandbox(monkeypatch, lambda _task, _index: b'{"position":"support"}')
    record = DecisionRecord(id="d", proposal="p", participants={"A", "B"})
    for programs in ((ContributorProgram("A", b"a"),),
                     (ContributorProgram("A", b"a"), ContributorProgram("A", b"b"))):
        with pytest.raises(ValueError, match="exact participant coverage"):
            collect_isolated_initial(record, programs, sandbox)
    assert not seen


def test_invalid_receipt_cannot_return_a_partial_batch(monkeypatch):
    sandbox, seen = _sandbox(monkeypatch, lambda _task, _index: b'{"position":"support"}')
    execute = sandbox.execute

    def fail_second(root, command):
        result = execute(root, command)
        if len(seen) == 2:
            return SandboxResult("invalid", diagnostic="cleanup_failed", outputs_observed=False)
        return result

    monkeypatch.setattr(sandbox, "execute", fail_second)
    record = DecisionRecord(id="d", proposal="p", participants={"A", "B"})
    with pytest.raises(ValueError, match="did not complete safely"):
        collect_isolated_initial(record, (ContributorProgram("A", b"a"), ContributorProgram("B", b"b")), sandbox)
    assert len(seen) == 2
    assert all(not root.exists() for _, root, _ in seen)
