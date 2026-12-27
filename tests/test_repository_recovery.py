"""Offline controller tests. No daemon, process isolation or lease authority is qualified."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
import repository_evaluator_fixture as fixture

from long_haul.work import repository_recovery as recovery
from long_haul.work.contracts import work_contract_fingerprint
from long_haul.work.repository_candidate import CandidateSnapshot
from long_haul.work.repository_evaluation_models import (
    CandidateFile,
    FrozenRepositoryCandidate,
    SandboxExecutionReceipt,
)
from long_haul.work.repository_evaluator import RepositoryEvaluationRunner
from long_haul.work.repository_models import RepositoryIdentity, content_digest
from long_haul.work.repository_sandbox import (
    DockerGVisorSandbox,
    SandboxResult,
    _ClientCleanupError,
)

CONTAINER = "c" * 64
CLEANUP_CASES = ("create", "identity", "rm", "container", "still-present", "client", "interruption")


def _fixture_candidate(monkeypatch):
    source = RepositoryIdentity(repository_id="fixture/repository", visibility="public", data_class="public",
                                commit="a" * 40, tree="b" * 40)
    monkeypatch.setattr(fixture, "git_repository_identity", lambda *args, **kwargs: source)
    profile = fixture.profile(fixture.reference("offline-evaluator-control"))
    work = fixture.contract(None, source.commit, profile)
    contents = {"program.py": fixture.PROGRAM, "README.md": fixture.README}
    candidate = FrozenRepositoryCandidate(
        base=source, source=source.model_copy(update={"commit": "c" * 40, "tree": "d" * 40}),
        files=tuple(CandidateFile(path=k, digest=content_digest(v), size_bytes=len(v)) for k, v in contents.items()),
        contract_fingerprint=work_contract_fingerprint(work), changed_paths=("program.py",),
    )
    return work, CandidateSnapshot(candidate, contents), profile


class Controller:
    """Simulate only Docker's replies so the real cleanup and readback paths run."""

    def __init__(self, root, inputs):
        self.root, self.inputs = root, inputs
        self.pending = root / "evaluation.pending"
        self.failure = None
        self.calls = []

    def control(self, *args, deadline=None):
        self.calls.append(args[0])
        assert (deadline is not None) == (args[0] == "create")
        if self.failure == args[0]:
            raise OSError("private diagnostic")
        if args[0] == "create":
            intent = json.loads((self.pending / "intent.json").read_bytes())
            assert "--label=dev.ph34r.long-haul.evaluation=" + intent["token"] in args
            return "unknown" if self.failure == "identity" else CONTAINER
        if args[0] == "rm":
            assert args == ("rm", "--force", "--volumes", CONTAINER)
            return CONTAINER
        assert args == ("container", "ls", "--all", "--no-trunc", "--filter", "id=" + CONTAINER, "--format", "{{.ID}}")
        if self.failure == "interruption":
            raise KeyboardInterrupt
        return CONTAINER if self.failure == "still-present" else ""

    def command(self, container, command, *, deadline):
        assert deadline is not None
        if self.failure == "client":
            raise _ClientCleanupError("private client error")
        return SandboxResult("completed", b"wrong\n", b"", 0, startup_verified=True)

    def inspect(self, container, candidate):
        assert candidate.parent == self.pending
        token = json.loads((self.pending / "intent.json").read_bytes())["token"]
        labels = {"dev.ph34r.long-haul.evaluation": token}
        if self.failure == "other-container":
            container = "d" * 64
        elif self.failure == "wrong-operation":
            labels["dev.ph34r.long-haul.evaluation"] = "0" * 32
        elif self.failure == "unlabelled":
            labels = None
        return {"Id": container, "Config": {"Labels": labels}}

    def evaluate(self, attempt_id="first-private-name"):
        adapter = DockerGVisorSandbox.__new__(DockerGVisorSandbox)
        adapter.identity = self.inputs[2].sandbox
        adapter.environment = self.inputs[2].environment
        adapter.image_id = "sha256:" + "f" * 64
        adapter.recovery_root = self.root
        adapter._control = self.control
        adapter._verify_configuration = self.inspect
        adapter._execute = self.command
        return RepositoryEvaluationRunner(adapter).evaluate(*self.inputs, attempt_id=attempt_id, packet_id="private-packet")


@pytest.fixture
def controller(tmp_path, monkeypatch):
    root = fixture.evaluator_recovery_root(tmp_path)
    return Controller(root, _fixture_candidate(monkeypatch))


@pytest.fixture
def local_controller(controller, monkeypatch):
    if os.name != "posix":
        # Exercise the state machine on NTFS with a simulated owner. Real recovery refuses non-POSIX roots.
        monkeypatch.setattr(recovery, "_private_owner", lambda _: True)
    return controller


def test_recovery_requires_explicit_private_owner(controller):
    root = controller.root
    controller.root = None
    with pytest.raises(ValueError, match="owner-selected"):
        controller.evaluate()
    controller.root = root
    root.chmod(0o755)
    with pytest.raises(ValueError, match="private local POSIX"):
        controller.evaluate()
    assert not controller.calls


@pytest.mark.parametrize("failure", CLEANUP_CASES)
def test_cleanup_uncertainty_keeps_candidate_and_blocks_fresh_runner(local_controller, failure):
    _assert_held(local_controller, failure)


def _assert_held(owner, failure):
    owner.failure = failure
    expected = KeyboardInterrupt if failure == "interruption" else recovery.EvaluatorCleanupRequired
    with pytest.raises(expected) as exc:
        owner.evaluate()
    assert "private" not in str(exc.value)
    assert owner.calls.count("create") == 1
    intent = (owner.pending / "intent.json").read_bytes()
    workspace, = owner.pending.glob("long-haul-evaluator-*")
    assert (workspace / "program.py").read_bytes() == fixture.PROGRAM
    if os.name == "posix":
        assert not workspace.stat().st_mode & 0o077
    assert b"private" not in intent and b"program.py" not in intent
    assert json.loads(intent)["candidate"] == owner.inputs[1].candidate.fingerprint
    category = cleanup = stopped = "unknown"
    if failure != "interruption":
        diagnostic = json.loads((owner.pending / "unconfirmed.json").read_bytes())
        assert diagnostic["diagnostic"] == ("sandbox_invalid" if failure in {"create", "identity"} else "cleanup_failed")
        category = diagnostic["diagnostic"]
        if failure in {"create", "identity"}:
            assert diagnostic["execution"] is None
    if failure in {"rm", "container", "still-present", "client"}:
        receipt = SandboxExecutionReceipt.model_validate(diagnostic["execution"])
        assert receipt.container_id == CONTAINER
        assert receipt.cleanup == ("removed" if failure == "client" else "failed")
        cleanup = receipt.cleanup
        stopped = {True: "yes", False: "no", None: "unknown"}[receipt.process_stopped]
    retry = Controller(owner.root, owner.inputs)
    with pytest.raises(recovery.EvaluatorCleanupRequired) as blocked:
        retry.evaluate("fresh-controller")
    assert not blocked.value.lease_releasable and not blocked.value.workspace_reusable
    assert not retry.calls and (owner.pending / "intent.json").read_bytes() == intent
    assert list(owner.pending.glob("long-haul-evaluator-*")) == [workspace]
    return {"case": failure, "outcome": "held", "diagnostic": category,
            "container_cleanup": cleanup, "container_process_stopped": stopped,
            "lease_releasable": blocked.value.lease_releasable,
            "workspace_reusable": blocked.value.workspace_reusable,
            "fresh_evaluation": "blocked"}


def _confirmed_control(root, inputs):
    owner = Controller(root, inputs)
    first, result = owner.evaluate("first")
    assert first.validity == "valid" and result.disposition.value == "REJECTED"
    assert not owner.pending.exists()
    second, again = Controller(root, inputs).evaluate("second")
    assert second.validity == "valid" and again.disposition.value == "REJECTED"
    receipts = [check.sandbox_execution for packet in (first, second) for check in packet.checks
                if check.sandbox_execution is not None]
    assert len(receipts) == 4 and all(r.cleanup == "removed" and r.process_stopped is True for r in receipts)
    assert not owner.pending.exists()
    return {"case": "confirmed_then_fresh", "outcome": "confirmed_clean", "diagnostic": "none",
            "container_cleanup": "removed", "container_process_stopped": "yes",
            "lease_releasable": None, "workspace_reusable": None, "fresh_evaluation": "returned"}


def test_synthetic_cleanup_qualification(tmp_path, monkeypatch):
    # Simulate ownership only for the portable state-machine checks.
    if os.name != "posix":
        monkeypatch.setattr(recovery, "_private_owner", lambda _: True)
    inputs = _fixture_candidate(monkeypatch)
    cases = []
    for case in CLEANUP_CASES:
        directory = tmp_path / case
        directory.mkdir()
        owner = Controller(fixture.evaluator_recovery_root(directory), inputs)
        cases.append(_assert_held(owner, case))
    directory = tmp_path / "control"
    directory.mkdir()
    if os.name == "posix":
        cases.append(_confirmed_control(fixture.evaluator_recovery_root(directory), inputs))
    else:
        cases.append({"case": "confirmed_then_fresh", "outcome": "not_run", "diagnostic": "unknown",
                      "container_cleanup": "unknown", "container_process_stopped": "unknown",
                      "lease_releasable": None, "workspace_reusable": None, "fresh_evaluation": "unknown"})
    by_case = {case["case"]: case for case in cases}
    assert all(item["lease_releasable"] is False and item["workspace_reusable"] is False for item in cases[:-1])
    assert by_case["client"]["container_cleanup"] == "removed"
    assert by_case["client"]["diagnostic"] == "cleanup_failed"
    assert by_case["interruption"]["diagnostic"] == "unknown"
    report = {"qualification": "synthetic-cleanup-accounting-v1", "provenance": "synthetic-controller",
              "runtime_qualified": False, "cases": cases}
    raw = json.dumps(report, sort_keys=True)
    for forbidden in ("private", "program.py", "token", "container_id", "intent", "unconfirmed", str(tmp_path)):
        assert forbidden not in raw
    assert len(raw.encode()) < 4096
    print(raw)


@pytest.mark.parametrize("failure", ["other-container", "wrong-operation", "unlabelled"])
def test_unbound_container_cannot_be_started_or_removed(local_controller, failure, monkeypatch):
    def unexpected_start(*args):
        pytest.fail("must verify the operation label and full ID before attaching")

    local_controller.failure = failure
    monkeypatch.setattr(local_controller, "command", unexpected_start)
    with pytest.raises(recovery.EvaluatorCleanupRequired):
        local_controller.evaluate()
    assert local_controller.calls == ["create"]
    assert (local_controller.pending / "intent.json").is_file()
    assert next(local_controller.pending.glob("long-haul-evaluator-*")).is_dir()


def test_sync_failure_never_allocates_or_replaces_an_intent(local_controller, monkeypatch):
    def failed_sync(_):
        raise OSError("private path")

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "_fsync_directory", failed_sync)
        with pytest.raises(recovery.EvaluatorCleanupRequired):
            local_controller.evaluate()
    assert local_controller.pending.is_dir()
    with pytest.raises(recovery.EvaluatorCleanupRequired):
        local_controller.evaluate()
    assert not local_controller.calls


def test_preexisting_partial_marker_is_never_overwritten(local_controller):
    local_controller.pending.write_bytes(b"interrupted")
    with pytest.raises(recovery.EvaluatorCleanupRequired):
        local_controller.evaluate()
    assert local_controller.pending.read_bytes() == b"interrupted"
    assert not local_controller.calls


def test_changed_intent_stops_before_another_check(local_controller, monkeypatch):
    run = local_controller.command

    def change_intent(container, command, *, deadline):
        result = run(container, command, deadline=deadline)
        intent = local_controller.pending / "intent.json"
        intent.write_bytes(b" " * intent.stat().st_size)
        return result

    monkeypatch.setattr(local_controller, "command", change_intent)
    with pytest.raises(recovery.EvaluatorCleanupRequired):
        local_controller.evaluate()
    assert local_controller.calls == ["create", "rm", "container"]
    assert local_controller.pending.exists()


def test_owner_cannot_reenter_pending_evaluation(local_controller):
    _, snapshot, profile = local_controller.inputs
    with recovery.hold_evaluation(local_controller.root, snapshot.candidate, profile, "busy"):
        with pytest.raises(recovery.EvaluatorCleanupRequired):
            local_controller.evaluate("different-attempt")
        assert not local_controller.calls
    assert not local_controller.pending.exists()


def test_candidate_teardown_failure_retains_reservation(local_controller, monkeypatch):
    def failed_teardown(path):
        assert path.parent == local_controller.pending
        raise OSError("uncertain teardown")

    with monkeypatch.context() as patch:
        patch.setattr("long_haul.work.repository_candidate.shutil.rmtree", failed_teardown)
        with pytest.raises(recovery.EvaluatorCleanupRequired):
            local_controller.evaluate()
    assert local_controller.calls == ["create", "rm", "container"] * 2
    assert (local_controller.pending / "intent.json").is_file()
    with pytest.raises(recovery.EvaluatorCleanupRequired):
        local_controller.evaluate()
    assert local_controller.calls.count("create") == 2


@pytest.mark.posix_only(reason="real POSIX file permissions and directory sync")
def test_confirmed_cleanup_allows_later_evaluation(controller):
    for attempt in ("first", "second"):
        packet, evaluation = controller.evaluate(attempt)
        assert packet.validity == "valid" and evaluation.disposition.value == "REJECTED"
        assert [c.sandbox_execution.cleanup for c in packet.checks if c.sandbox_execution] == ["removed", "removed"]
        assert not list(controller.root.iterdir())
    assert controller.calls == ["create", "rm", "container"] * 4


@pytest.mark.posix_only(reason="crash test requires a POSIX private directory")
def test_process_exit_after_intent_blocks_another_controller(controller):
    program = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
from long_haul.work.repository_recovery import hold_evaluation
identity = SimpleNamespace(fingerprint='sha256:' + '1' * 64, contract_fingerprint='sha256:' + '2' * 64)
profile = SimpleNamespace(fingerprint='sha256:' + '3' * 64, environment=identity)
with hold_evaluation(Path(sys.argv[1]), identity, profile, 'prior'):
    os._exit(17)
"""
    process = subprocess.run([sys.executable, "-c", program, str(controller.root)], timeout=10, check=False,
                             env={"PYTHONPATH": os.pathsep.join(sys.path), "PYTHONDONTWRITEBYTECODE": "1"})
    assert process.returncode == 17
    with pytest.raises(recovery.EvaluatorCleanupRequired):
        controller.evaluate()
    assert not controller.calls
