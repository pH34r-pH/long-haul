"""Hosted conformance for retrying an interrupted Pi task with a synthetic provider."""

import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pi_worker_fixture import PLAN, admit_prompt, worker_setup
from repository_evaluator_fixture import environment, evaluator_recovery_root
from repository_qualification_fixture import select_fixture_context
from test_pi_gvisor import _evaluate_and_read_back

from long_haul.adapters.harness_trace import TraceNormalizer
from long_haul.adapters.pi_rpc import pi_prompt
from long_haul.events import EventStore
from long_haul.work import WorkSession, render_digest
from long_haul.work.checkpoints import materialize_checkpoint
from long_haul.work.harness import resume_harness_attempt, semantic_trace_bytes
from long_haul.work.repository_context import repository_context_event
from long_haul.work.repository_git import GitContextProvider
from long_haul.work.repository_resume import (
    RetainedTrace,
    interruption_event,
    verify_interrupted_resume,
)
from long_haul.work.repository_sandbox import DockerGVisorSandbox

pytestmark = pytest.mark.skipif(os.environ.get("LONG_HAUL_REQUIRE_PI_GVISOR") != "1",
                                reason="actual Pi/gVisor qualification is mandatory in its hosted CI job")


def _base_context(request):
    # Reproduce the worker setup's original selection without modifying its frozen contract.
    initial = request.normalizer.attempt
    session = WorkSession(session_id=initial.session_id, crew_id=initial.crew_id, contract_id=initial.contract_id)
    contract = request.normalizer.contract
    source = GitContextProvider(request.source_root, contract.repository_work.source)
    view, _ = select_fixture_context(source, contract.model_copy(deep=True), session, tuple(request.registry))
    return repository_context_event(contract, view)


def _retry_context(worker, request, previous, checkpoint, digest, plan):
    old = previous.attempt
    session = WorkSession(session_id=old.session_id, crew_id=old.crew_id, contract_id=old.contract_id)
    contract = request.normalizer.contract
    attempt, fresh = resume_harness_attempt(previous, session, checkpoint, digest, contract,
                                            worker.harness_identity(plan), "resumed-real-pi")
    trace = request.normalizer.admission
    trace = replace(trace, request=trace.request.model_copy(update={"caller_id": fresh.session_id,
                                                                  "now": datetime.now(UTC)}))
    normalizer = TraceNormalizer(contract, attempt, request.normalizer.policy,
                                 b"synthetic-public-qualification-only-key-256-bits", trace)
    prompt = lambda now: pi_prompt(contract, digest, session=fresh, evaluation_time=now)
    return normalizer, prompt


def test_actual_pi_provider_failure_then_anchored_retry_has_independent_evidence(tmp_path):
    store = EventStore(tmp_path / "interrupted.jsonl")
    failure = {"mode": "provider_failure", "actions": []}
    worker, request, profile = worker_setup(tmp_path, failure, select_base=True)
    store.append(_base_context(request))
    contract = request.normalizer.contract
    request = replace(request, event_store=store)
    first, actions, discarded = worker.run(request)
    native = worker.last_native_session_tag
    assert first.terminal == "provider_failure" and first.candidate is discarded is None
    assert first.cleanup.process_tree_stopped and worker.lease_releasable
    prior = RetainedTrace(first.model_dump_json().encode(), semantic_trace_bytes(actions), first.fingerprint)
    store.append(interruption_event(first))
    anchor = store.checkpoint()
    checkpoint = materialize_checkpoint(contract.contract_id, store.events())
    assert checkpoint.artifact is None and checkpoint.repository_context is not None
    digest = render_digest(checkpoint)
    assert "provider_failure" in digest.text
    normalizer, prompt = _retry_context(worker, request, first, checkpoint, digest, PLAN)
    retry = replace(request, normalizer=normalizer, prompt=prompt, synthetic=PLAN,
                    prompt_admission=admit_prompt(normalizer, prompt(datetime.now(UTC))))
    assert retry.base == request.base
    resumed, events, candidate = worker.run(retry)
    assert resumed.terminal == "settled" and resumed.cleanup.process_tree_stopped
    assert worker.last_native_session_tag != native and candidate is not None
    retained = RetainedTrace(resumed.model_dump_json().encode(), semantic_trace_bytes(events), resumed.fingerprint)
    checked = verify_interrupted_resume(contract, EventStore(store.path), anchor, prior, retained, max_bytes=131072)
    assert checked.acceptance == "not_evaluated" and checked.attempt.previous_attempt.digest == first.fingerprint
    sandbox = DockerGVisorSandbox(environment(), Path(os.environ["LONG_HAUL_RUNSC"]),
                                 recovery_root=evaluator_recovery_root(tmp_path))
    packet, summary = _evaluate_and_read_back(contract, profile, sandbox, candidate, checked, events, retained.fingerprint)
    assert packet.evidence.attempt_id == checked.attempt.attempt_id != first.attempt.attempt_id
    assert summary["sealed_disposition"] == "ACCEPTED" and summary["progress"]["completed_actions"] == 2
    print(json.dumps({
        "qualification": "pi-interrupted-retry-v1", "real_model": False,
        "prior_terminal": first.terminal, "prior_candidate": first.candidate,
        "prior_result": prior.fingerprint, "prior_trace": first.trace.digest,
        "anchor_head": anchor.head_hash, "prefix_count": anchor.event_count,
        "previous_link": checked.attempt.previous_attempt.digest, "checkpoint": checked.attempt.checkpoint.digest,
        "task_digest": checked.attempt.digest.digest, "attempt_number": checked.attempt.attempt_number,
        "fresh_session": checked.attempt.session_id != first.attempt.session_id,
        "fresh_native": worker.last_native_session_tag != native,
        "retry_result": retained.fingerprint, "retry_trace": checked.trace.digest,
        "candidate": checked.candidate.digest, "packet": packet.fingerprint,
        "disposition": summary["sealed_disposition"],
    }))
