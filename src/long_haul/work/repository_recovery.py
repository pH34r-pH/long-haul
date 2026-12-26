"""Single pending repository evaluation per private, local owner directory.

The holder is a stop signal, never authority to delete containers or release a
scheduler lease. Trusted control supplies the same stable directory on restart.
"""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ..events.anchors import _fsync_directory
from ..resource_policy_models import canonical_json
from .repository_models import content_digest


class EvaluatorCleanupRequired(RuntimeError):
    lease_releasable = False
    workspace_reusable = False

    def __init__(self):
        super().__init__("repository evaluation cleanup is unconfirmed; hold the workspace and lease")


def _private_owner(metadata):
    return os.name == "posix" and metadata.st_uid == os.geteuid() and not metadata.st_mode & 0o077


def _write_once(directory: Path, name: str, payload: bytes) -> None:
    if len(payload) > 16384:
        raise EvaluatorCleanupRequired()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(directory / name, flags, 0o600), "wb") as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())
    _fsync_directory(directory)


@dataclass(frozen=True)
class EvaluationHold:
    directory: Path
    token: str
    environment: str
    _owner: os.stat_result
    _identity: os.stat_result
    _intent: bytes

    def assert_current(self):
        owner = self.directory.parent.lstat()
        metadata = self.directory.lstat()
        path = self.directory / "intent.json"
        record = path.lstat()
        if (not os.path.samestat(self._owner, owner) or not _private_owner(owner)
                or not os.path.samestat(self._identity, metadata) or not _private_owner(metadata)
                or not stat.S_ISREG(record.st_mode) or record.st_nlink != 1 or not _private_owner(record)
                or record.st_size != len(self._intent)):
            raise EvaluatorCleanupRequired()
        with path.open("rb") as source:
            if source.read(len(self._intent) + 1) != self._intent:
                raise EvaluatorCleanupRequired()

    def confirm(self, result):
        self.assert_current()
        receipt = result.execution_receipt
        if (receipt is not None and receipt.provenance == "runtime-observation"
                and receipt.environment_fingerprint == self.environment
                and receipt.cleanup == "removed" and receipt.process_stopped is True
                and result.diagnostic != "cleanup_failed"):
            return
        diagnostic = {
            "diagnostic": "cleanup_failed" if result.diagnostic == "cleanup_failed" else "sandbox_invalid",
            "execution": receipt.model_dump(mode="json") if receipt is not None else None,
        }
        _write_once(self.directory, "unconfirmed.json", canonical_json(diagnostic).encode())
        raise EvaluatorCleanupRequired()


@contextmanager
def hold_evaluation(root: Path, candidate, profile, attempt_id: str):
    """Reserve before materialization. Any interrupted or indeterminate run stays held."""
    if not isinstance(root, Path) or not root.is_absolute():
        raise ValueError("repository evaluation requires an owner-selected private recovery directory")
    try:
        owner = root.lstat()
        if not stat.S_ISDIR(owner.st_mode) or not _private_owner(owner) or root.resolve(strict=True) != root:
            raise ValueError("repository evaluation recovery requires a private local POSIX directory")
        token = uuid4().hex
        intent = canonical_json({
            "version": 1, "token": token, "attempt": content_digest(attempt_id.encode()),
            "contract": candidate.contract_fingerprint, "candidate": candidate.fingerprint,
            "profile": profile.fingerprint, "environment": profile.environment.fingerprint,
        }).encode()
        pending = root / "evaluation.pending"
        pending.mkdir(mode=0o700)  # Exclusive even for a different attempt or process.
        hold = EvaluationHold(pending, token, profile.environment.fingerprint, owner, pending.lstat(), intent)
        _write_once(pending, "intent.json", intent)
        _fsync_directory(root)
        yield hold
        hold.assert_current()
        if any(entry.name != "intent.json" for entry in pending.iterdir()):
            raise EvaluatorCleanupRequired()
        (pending / "intent.json").unlink()
        pending.rmdir()
        _fsync_directory(root)
    except OSError:
        raise EvaluatorCleanupRequired() from None
