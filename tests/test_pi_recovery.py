"""Unconfirmed removal retains private recovery state and denies reuse."""
import json
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from pi_worker_fixture import admit_prompt
from test_harness_trajectory import reference
from test_pi_worker import setup_guard

from long_haul.adapters.harness_trace import TraceNormalizer
from long_haul.adapters.pi_harness import PiCodingHarness
from long_haul.adapters.pi_recovery import PiWorkerCleanupRequired, PiWorkerRecovery
from long_haul.adapters.pi_worker import DockerGVisorPiWorker, PiWorkerRequest
from long_haul.work.harness import harness_attempt


def fake_executor(tmp_path):
    from threading import Lock
    contract, _, old, _, registry, _ = setup_guard(tmp_path)
    contract.capabilities = ["read", "edit"]
    from long_haul.work import WorkSession
    session = WorkSession(contract_id=contract.contract_id, session_id=old.attempt.session_id, crew_id=old.attempt.crew_id)
    attempt = harness_attempt(contract, session, old.attempt.harness, "cleanup-negative")
    normalizer = TraceNormalizer(contract, attempt, old.policy, b"synthetic-recovery-external-key-256-bits", old.admission)
    worker = object.__new__(DockerGVisorPiWorker)
    worker.environment = SimpleNamespace(fingerprint=contract.repository_work.environment.digest,
                                         security_profile="repository-worker-v1", network="none",
                                         dependencies="offline-frozen")
    worker.identity = reference("fake-control")
    worker.assets = SimpleNamespace(verify=lambda: None, toolchain_reference=lambda: contract.repository_work.toolchain,
                                    fingerprint=reference("runtime").digest)
    worker.harness_identity = lambda _: attempt.harness
    worker._cleanup_pending, worker.recovery_path, worker._control_root = False, None, None
    worker._create_arguments = lambda _: ["create"]
    worker._verify_configuration = lambda *_: None
    worker._attached_process = lambda *_: nullcontext(SimpleNamespace())
    worker._exclusive = Lock()
    worker.workspace_root = tmp_path / "quota"
    worker.workspace_root.mkdir()
    worker._workspace_parent = lambda: worker.workspace_root
    worker.fail_removal = True
    worker.present = False
    worker.listing_failure = False
    worker.commands = []
    def control(*arguments):
        worker.commands.append(arguments)
        if arguments[0] == "create":
            worker.present = True
        if arguments[0] == "container":
            assert "id=" + "c" * 64 in arguments
            if worker.listing_failure:
                raise subprocess.TimeoutExpired(["docker", "container", "ls"], 15)
            return "c" * 64 if worker.present else ""
        if arguments[0] == "rm":
            if worker.fail_removal:
                raise subprocess.CalledProcessError(1, ["docker", "rm"])
            worker.present = getattr(worker, "still_present", False)
        return "c" * 64 if arguments[0] == "create" else json.dumps([{"State": {"Running": True}}])
    worker._control = control
    def drive(process, normalizer, registry, root, prompt, cancel):
        harness = PiCodingHarness(normalizer, registry, root, lambda _: None, lambda: None, prompt)
        assert not worker.lease_releasable
        harness.projector.state.settle("policy_denied")
        return harness
    worker._drive = drive
    base = SimpleNamespace(candidate=SimpleNamespace(base=contract.repository_work.source),
                           contents={"fixture/code.py": b"before\n"})
    request = PiWorkerRequest(tmp_path, base, normalizer, registry, lambda _: "task", {}, reference("template"),
                              admit_prompt(normalizer, "task"))
    return worker, request


def test_failed_removal_keeps_workspace_control_and_private_identity_until_recovery(tmp_path):
    worker, request = fake_executor(tmp_path)
    with pytest.raises(PiWorkerCleanupRequired) as failure:
        worker.run(request)
    path = failure.value.receipt_path
    receipt = PiWorkerRecovery.model_validate_json(path.read_bytes())
    assert receipt.container_id == "c" * 64 and receipt.attempt == request.normalizer.attempt
    assert receipt.control.exists() and receipt.workspace.exists()
    assert not receipt.lease_releasable and not receipt.workspace_reusable
    assert path.stat().st_mode & 0o777 == 0o600
    assert str(receipt.workspace) not in str(failure.value)
    with pytest.raises(PiWorkerCleanupRequired):
        worker.run(request)
    with pytest.raises(subprocess.CalledProcessError):
        worker.recover()
    assert receipt.workspace.exists() and worker._cleanup_pending
    worker.fail_removal = False
    cleanup = worker.recover()
    assert cleanup.process_tree_stopped and cleanup.attempt_id == receipt.attempt.attempt_id
    assert not receipt.workspace.exists() and not receipt.control.exists()
    assert path.exists() and (path.parent / "cleanup.json").exists()
    assert not worker._cleanup_pending and worker.recovery_path is None


@pytest.mark.parametrize("failure", ["still_present", "listing_failure"])
def test_remove_requires_positive_absence_and_recovery_rechecks_it(tmp_path, failure):
    worker, request = fake_executor(tmp_path)
    worker.fail_removal = False
    setattr(worker, failure, True)
    with pytest.raises(PiWorkerCleanupRequired):
        worker.run(request)
    assert not worker.lease_releasable
    pending = worker.pending_recovery
    assert pending.workspace.is_dir() and pending.control.is_dir()
    with pytest.raises((ValueError, subprocess.TimeoutExpired)):
        worker.recover()
    assert not worker.lease_releasable and pending.workspace.exists()
    setattr(worker, failure, False)
    assert worker.recover().process_tree_stopped
    assert worker.lease_releasable and not pending.workspace.exists()
    assert len([c for c in worker.commands if c[0] == "rm"]) == (3 if failure == "still_present" else 1)


def test_recovery_refuses_changed_private_receipt_before_docker_or_cleanup(tmp_path):
    worker, request = fake_executor(tmp_path)
    with pytest.raises(PiWorkerCleanupRequired):
        worker.run(request)
    before = worker.recovery_path.read_bytes()
    calls = list(worker.commands)
    worker.recovery_path.write_bytes(before.replace(b"c" * 64, b"d" * 64))
    worker.fail_removal = False
    with pytest.raises(ValueError, match="receipt"):
        worker.recover()
    assert worker.commands == calls and not worker.lease_releasable
    worker.recovery_path.write_bytes(before)
    assert worker.recover().process_tree_stopped


def test_profile_rejects_changed_tool_list_before_launch(tmp_path):
    worker, request = fake_executor(tmp_path)
    request.normalizer.tools = ("read", "bash")
    with pytest.raises(ValueError, match="worker attempt"):
        worker.run(request)
    assert not worker.commands and worker.lease_releasable


def test_partial_prelaunch_allocation_is_rolled_back_without_replacing_existing_tree(tmp_path):
    worker, request = fake_executor(tmp_path)
    other = worker.workspace_root / "workspace"
    other.mkdir()
    with pytest.raises(FileExistsError):
        worker.run(request)
    assert worker.lease_releasable and list(worker.workspace_root.iterdir()) == [other]
    assert not worker.commands


def test_cleanup_write_failure_keeps_hold_until_complete_receipt(tmp_path, monkeypatch):
    import os
    worker, request = fake_executor(tmp_path)
    with pytest.raises(PiWorkerCleanupRequired):
        worker.run(request)
    worker.fail_removal = False
    output = worker.recovery_path.parent / "cleanup.json"

    def unavailable(_fd):
        raise OSError("controlled persistence failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", unavailable)
        with pytest.raises(OSError, match="persistence"):
            worker.recover()
    assert not output.exists() and not worker.lease_releasable
    assert worker.recover().model_dump_json() == output.read_text()
    assert worker.lease_releasable


def test_profile_observation_is_bounded_to_safe_fields_after_cleanup(tmp_path):
    worker, request = fake_executor(tmp_path)
    worker.fail_removal = False
    result, _, candidate = worker.run(request)
    assert result.terminal == "policy_denied" and candidate is None
    receipt = worker.last_security_receipt
    assert receipt.profile == "repository-worker-v1" and receipt.network == "none"
    assert receipt.staging_removed and receipt.container_absent and receipt.process_tree_stopped
    assert receipt.acceptance == "not_evaluated" and not receipt.release_authorized
    assert worker.lease_releasable and not list(worker.workspace_root.iterdir())
    assert all(word not in receipt.model_dump_json() for word in (
        "before", "fixture/code.py", "cleanup-negative", "synthetic-recovery", str(tmp_path),
    ))


def test_failed_staging_teardown_withholds_result_and_allows_bounded_recovery(tmp_path, monkeypatch):
    from long_haul.adapters import pi_worker
    worker, request = fake_executor(tmp_path)
    worker.fail_removal = False

    def unavailable(receipt):
        assert not worker.lease_releasable
        raise OSError("controlled teardown failure")

    monkeypatch.setattr(pi_worker, "discard_staging", unavailable)
    with pytest.raises(PiWorkerCleanupRequired):
        worker.run(request)
    assert not worker.lease_releasable and worker.last_security_receipt is None
    assert worker.recover().process_tree_stopped
    assert worker.lease_releasable and not list(worker.workspace_root.iterdir())


def test_inconclusive_client_cleanup_keeps_lease_even_if_container_disappears(tmp_path):
    from long_haul.work.repository_sandbox import _ClientCleanupError
    worker, request = fake_executor(tmp_path)
    worker.fail_removal = False

    def attach_failed(*args):
        raise _ClientCleanupError("unknown host cleanup")

    worker._drive = attach_failed
    with pytest.raises(PiWorkerCleanupRequired):
        worker.run(request)
    assert not worker.present and not worker.lease_releasable
    with pytest.raises(ValueError, match="operator"):
        worker.recover()
    assert not worker.lease_releasable and worker.last_security_receipt is None


def test_unknown_create_outcome_cannot_release_or_be_recovered_by_guessing(tmp_path):
    worker, request = fake_executor(tmp_path)
    worker._control = lambda *args: "unconfirmed"
    with pytest.raises(PiWorkerCleanupRequired):
        worker.run(request)
    assert worker.pending_recovery.container_id is None
    with pytest.raises(ValueError, match="operator"):
        worker.recover()
    assert not worker.lease_releasable and worker.last_security_receipt is None
