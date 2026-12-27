"""Allowlisted observations from the repository worker. No publish or release authority."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from ..work.harness import HarnessTerminal
from ..work.repository_models import FrozenProjection

Pin = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Tag = Annotated[str, Field(pattern=r"^hmac-sha256:[0-9a-f]{64}$")]


class WorkerDecision(FrozenProjection):
    request: Tag
    stage: Literal["tool_execution_start", "extension_ui_request"]
    decision: Literal["authorized", "policy_denied", "invalid_request"]
    admission: Tag | None = None


class WorkerSecurityReceipt(FrozenProjection):
    profile: Literal["repository-worker-v1"]
    dependencies: Literal["offline-frozen"]
    network: Literal["none"]
    environment: Pin
    implementation: Pin
    runtime_tree: Pin
    attempt: Tag
    decisions: tuple[WorkerDecision, ...]
    terminal: HarnessTerminal
    cleanup: Tag
    process_tree_stopped: Literal[True]
    container_absent: Literal[True]
    staging_removed: Literal[True]
    acceptance: Literal["not_evaluated"]
    release_authorized: Literal[False] = False


def record_decision(harness, record, decision, admission=None):
    normalizer = harness.projector.normalizer
    try:
        tag = normalizer.fingerprint("worker-action", record)
    except (TypeError, ValueError, RecursionError):
        if decision == "authorized":
            raise
        # Malformed wire data such as non-finite numbers has no canonical identity.
        tag = normalizer.fingerprint("worker-action-malformed", record["type"])
    harness.worker_decisions.append(WorkerDecision(
        request=tag,
        stage=record["type"], decision=decision,
        admission=normalizer.fingerprint("worker-allow", admission.fingerprint) if admission else None,
    ))


def security_receipt(worker, harness, result):
    """Called only after checked removal and complete disposal of both private trees."""
    if worker._cleanup_pending or not worker._container_absent or worker.pending_recovery is not None:
        raise ValueError("worker still owns staging or runtime resources")
    normalizer = harness.projector.normalizer
    return WorkerSecurityReceipt(
        profile=worker.environment.security_profile, dependencies=worker.environment.dependencies,
        network=worker.environment.network, environment=worker.environment.fingerprint,
        implementation=worker.identity.digest, runtime_tree=worker.assets.fingerprint,
        attempt=normalizer.fingerprint("worker-attempt", result.attempt.fingerprint),
        decisions=tuple(harness.worker_decisions), terminal=result.terminal,
        cleanup=normalizer.fingerprint("worker-cleanup", result.cleanup.fingerprint),
        process_tree_stopped=result.cleanup.process_tree_stopped, container_absent=worker._container_absent,
        staging_removed=True, acceptance=result.acceptance,
    )
