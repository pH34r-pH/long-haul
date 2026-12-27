"""Private recovery receipt for an executor-owned worker that has not stopped."""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import Field

from ..work.harness import HarnessAttempt, HarnessCleanup
from ..work.repository_models import DigestReference, FrozenProjection, content_digest


class PiWorkerRecovery(FrozenProjection):
    attempt: HarnessAttempt
    container_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    operation: str = Field(pattern=r"^[0-9a-f]{32}$")
    client_uncertain: bool = False
    workspace_identity: tuple[int, int]
    control_identity: tuple[int, int]
    workspace: Path = Field(repr=False)
    control: Path = Field(repr=False)
    environment: DigestReference
    state: Literal["cleanup-required"] = "cleanup-required"
    lease_releasable: Literal[False] = False
    workspace_reusable: Literal[False] = False


class PiWorkerCleanupRequired(RuntimeError):
    def __init__(self, receipt_path: Path | None):
        super().__init__("worker removal is unconfirmed; retain recovery receipt and hold lease")
        self.receipt_path = receipt_path  # Private caller recovery, never ordinary logs.


def retain_recovery(receipt: PiWorkerRecovery):
    root = Path(tempfile.mkdtemp(prefix="long-haul-pi-recovery-"))
    path = root / "recovery.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        output.write(receipt.model_dump_json())
    return path


def directory_identity(path: Path) -> tuple[int, int]:
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("staging root must be a directory")
    return metadata.st_dev, metadata.st_ino


def discard_staging(receipt: PiWorkerRecovery):
    for root, expected in ((receipt.workspace, receipt.workspace_identity),
                           (receipt.control, receipt.control_identity)):
        try:
            actual = directory_identity(root)
        except FileNotFoundError:
            continue  # A previous attempt may already have removed this tree.
        if actual != expected:
            raise ValueError("worker staging ownership changed")
        root.chmod(0o700)
        shutil.rmtree(root)


def container_present(executor, container_id: str) -> bool:
    result = executor._control("container", "ls", "--all", "--no-trunc", "--filter",
                               "id=" + container_id, "--format", "{{.ID}}").strip()
    if result not in ("", container_id):
        raise ValueError("worker removal observation is ambiguous")
    return bool(result)


def recover_worker(executor, receipt_path: Path) -> HarnessCleanup:
    """Retry only the operation held by the trusted executor, never an imported path alone."""
    receipt = executor.pending_recovery
    if (receipt is None or not executor._cleanup_pending or receipt_path != executor.recovery_path
            or receipt.environment.digest != executor.environment.fingerprint
            or receipt_path.read_bytes() != receipt.model_dump_json().encode()):
        raise ValueError("unrecognized worker recovery receipt")
    if receipt.client_uncertain:
        raise ValueError("unconfirmed host control operation requires operator reconciliation")
    if receipt.container_id and container_present(executor, receipt.container_id):
        executor._remove(receipt.container_id, confirm=True)
    discard_staging(receipt)
    evidence = {"recovery": receipt.fingerprint, "container": receipt.container_id,
                "absent": True, "staging_removed": True, "environment": executor.environment.fingerprint}
    cleanup = HarnessCleanup(
        attempt_id=receipt.attempt.attempt_id, session_id=receipt.attempt.session_id,
        boundary="sandbox", process_tree_stopped=True,
        evidence=DigestReference(reference="artifact:pi-worker-recovered", digest=content_digest(
            json.dumps(evidence, sort_keys=True).encode(),
        )),
    )
    _publish_cleanup(receipt_path.parent, cleanup.model_dump_json().encode())
    executor.recovery_path = None
    return cleanup


def _publish_cleanup(root: Path, data: bytes):
    """Publish only complete proof bytes. A failed write must permit a fresh retry."""
    path = root / "cleanup.json"
    fd, temporary = tempfile.mkstemp(dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != data:
                raise ValueError("conflicting worker cleanup receipt") from None
    finally:
        os.unlink(temporary)
