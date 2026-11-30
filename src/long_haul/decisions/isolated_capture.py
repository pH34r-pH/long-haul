"""Collect initial positions in separate instances of the existing gVisor sandbox.

The host owns the task, participant/program bindings and executor. This helper
does not authenticate event writers or authorize dispatch. Its inputs must not
contain peer responses, and the event store must be inaccessible to workers.
"""
from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field, model_validator

from ..models import DecisionPosition
from ..work.repository_evaluation_models import (
    CandidateCommand,
    SandboxExecutionReceipt,
)
from ..work.repository_models import FrozenProjection, content_digest
from ..work.repository_sandbox import DockerGVisorSandbox, SandboxResult
from .engine import DecisionRecord

MAX_INITIAL_PARTICIPANTS = 64
MAX_PROGRAM_BYTES = 1048576
MAX_BATCH_PROGRAM_BYTES = 4194304
MAX_POSITION_BYTES = 16384


@dataclass(frozen=True)
class ContributorProgram:
    participant: str
    program: bytes


class IsolatedPosition(FrozenProjection):
    position: DecisionPosition
    program_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    input_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    receipt: SandboxExecutionReceipt

    @model_validator(mode="after")
    def bounded_provenance(self) -> IsolatedPosition:
        encoded = json.dumps(self.position.model_dump(mode="json"), ensure_ascii=True, sort_keys=True,
                             separators=(",", ":")).encode()
        if len(encoded) > MAX_POSITION_BYTES:
            raise ValueError("contributor position exceeds the byte limit")
        digests = (self.receipt.resolved_image_id, self.receipt.stdout_digest, self.receipt.stderr_digest)
        if any(not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value) for value in digests):
            raise ValueError("contributor receipt requires exact image and output digests")
        return self


def task_input(record: DecisionRecord, participant: str) -> str:
    return json.dumps({"decision_id": record.id, "proposal": record.proposal, "participant": participant},
                      ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate contributor output field")
        result[key] = value
    return result


def _position(participant: str, output: bytes) -> DecisionPosition:
    if len(output) > MAX_POSITION_BYTES:
        raise ValueError("contributor position exceeds the byte limit")
    try:
        data = json.loads(output.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid contributor output") from exc
    # Links are claims, not authority: resolution replays a separately raised
    # authenticated objection and checks its owner, scope and revision.
    allowed = {"position", "category", "rationale", "evidence", "objection_id", "authority_scope",
               "applicability_scope", "applicability_revision"}
    if not isinstance(data, dict) or "position" not in data or not data.keys() <= allowed:
        raise ValueError("contributor output contains unsupported fields")
    return DecisionPosition.model_validate({**data, "participant": participant})


def _receipt(sandbox: DockerGVisorSandbox, result: SandboxResult) -> SandboxExecutionReceipt:
    receipt = result.execution_receipt
    if (result.outcome != "completed" or result.exit_code != 0 or not result.outputs_observed
            or not result.startup_verified or receipt is None or result.receipt is None):
        raise ValueError("contributor sandbox did not complete safely")
    if not (_execution_matches(sandbox, receipt) and _output_matches(result, receipt)):
        raise ValueError("contributor sandbox receipt does not match execution")
    return receipt


def _execution_matches(sandbox: DockerGVisorSandbox, receipt: SandboxExecutionReceipt) -> bool:
    return (receipt.outcome == "completed" and receipt.exit_code == 0 and receipt.cleanup == "removed"
            and receipt.process_stopped is True and receipt.startup_verified
            and receipt.environment_fingerprint == sandbox.environment.fingerprint
            and receipt.resolved_image_id == sandbox.image_id and receipt.provenance == "runtime-observation")


def _output_matches(result: SandboxResult, receipt: SandboxExecutionReceipt) -> bool:
    assert result.receipt is not None
    return (receipt.stdout_digest == content_digest(result.stdout) and receipt.stderr_digest == content_digest(result.stderr)
            and result.receipt.digest == receipt.fingerprint
            and result.receipt.reference == "urn:long-haul:sandbox:" + receipt.container_id)


def _validate_batch_inputs(record: DecisionRecord, contributors: tuple[ContributorProgram, ...]) -> None:
    names = [item.participant for item in contributors]
    if (not 0 < len(names) <= MAX_INITIAL_PARTICIPANTS
            or record.resolution is not None or record.initial_positions or record.final_positions
            or len(names) != len(set(names)) or set(names) != record.participants):
        raise ValueError("initial capture needs an empty decision and exact participant coverage")
    if (any(not isinstance(item.program, bytes) or not 0 < len(item.program) <= MAX_PROGRAM_BYTES for item in contributors)
            or sum(len(item.program) for item in contributors) > MAX_BATCH_PROGRAM_BYTES):
        raise ValueError("contributor program must be bounded nonempty bytes")


def collect_isolated_initial(record: DecisionRecord, contributors: tuple[ContributorProgram, ...],
                             sandbox: DockerGVisorSandbox) -> tuple[IsolatedPosition, ...]:
    """Return no positions unless every separately contained contributor succeeds.

    Programs are host-admitted bytes, not peer outputs. Each receives only the
    same proposal and its assigned identity over stdin; no event log is mounted.
    """
    if type(sandbox) is not DockerGVisorSandbox:
        raise ValueError("initial capture requires the trusted gVisor executor")
    _validate_batch_inputs(record, contributors)
    frozen = tuple(ContributorProgram(item.participant, bytes(item.program)) for item in contributors)
    captures = []
    for item in frozen:
        task = task_input(record, item.participant)
        command = CandidateCommand(program="contributor.py", stdin=task, expected_stdout_digest=content_digest(b""))
        with tempfile.TemporaryDirectory(prefix="long-haul-initial-") as directory:
            root = Path(directory)
            root.chmod(0o755)
            program = root / "contributor.py"
            program.write_bytes(item.program)
            program.chmod(0o444)
            result = sandbox.execute(root, command)
        receipt = _receipt(sandbox, result)
        captures.append(IsolatedPosition(position=_position(item.participant, result.stdout),
                                         program_digest=content_digest(item.program),
                                         input_digest=content_digest(task.encode()), receipt=receipt))
    if len({item.receipt.container_id for item in captures}) != len(captures):
        raise ValueError("contributors must use distinct sandbox instances")
    return tuple(captures)


def capture_isolated_initial(lifecycle, contributors: tuple[ContributorProgram, ...],
                             sandbox: DockerGVisorSandbox, *, actor: str) -> tuple[IsolatedPosition, ...]:
    """Collect a batch and append it only if the original event head still holds.

    This entry point belongs to the trusted host; it neither authenticates
    event writers nor authorizes consequential dispatch.
    """
    from .lifecycle import materialize_decision

    replay = lifecycle.store.read_replay(strict=True)
    if replay.checkpoint is None or replay.quarantined:
        raise ValueError("isolated capture requires an intact chained decision history")
    record = materialize_decision(replay.events, lifecycle.decision_id)
    if actor not in record.participants:
        raise ValueError("isolated capture coordinator must be a participant")
    captures = collect_isolated_initial(record, contributors, sandbox)
    lifecycle.capture_initial_batch(captures, expected_head=replay.checkpoint.head_hash, actor=actor)
    return captures
