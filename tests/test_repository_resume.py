"""Portable synthetic evidence for a failed attempt followed by resumed evaluation."""

from dataclasses import replace

import pytest
from repository_evaluator_fixture import PROGRAM, README, reference
from test_harness_trajectory import retained_fixture_trace
from test_repository_attempt import ArithmeticFixture, _scripted_harness
from test_repository_paired_accounting import KEYS, make_row, make_work

from long_haul.events import EventStore, ReplayError
from long_haul.events.store import Event
from long_haul.work import WorkSession
from long_haul.work.checkpoints import materialize_checkpoint, render_digest
from long_haul.work.harness import (
    HarnessCleanup,
    HarnessResult,
    harness_attempt,
    resume_harness_attempt,
    semantic_trace_bytes,
)
from long_haul.work.repository_attempt import readback_repository_attempt
from long_haul.work.repository_candidate import CandidateSnapshot
from long_haul.work.repository_evaluator import RepositoryEvaluationRunner
from long_haul.work.repository_models import (
    DigestReference,
    RepositoryContextSummary,
    content_digest,
)
from long_haul.work.repository_resume import (
    RetainedTrace,
    interruption_event,
    verify_interrupted_resume,
)


@pytest.fixture
def history(tmp_path, monkeypatch):
    """Return joined synthetic records without running a model or candidate code."""

    _, work, evaluator = make_work(monkeypatch)
    work.budget.max_attempts = 2
    first_session = WorkSession(contract_id=work.contract_id, crew_id="fixture", session_id="resume:1")
    first_template, _ = _scripted_harness(work, first_session)
    first = harness_attempt(work, first_session, first_template.harness, "resume-attempt-1")
    trace = DigestReference(reference="artifact:semantic-trace-v1", digest=content_digest(b""))
    previous = HarnessResult(
        attempt=first, terminal="provider_failure", event_count=0, trace=trace,
        cleanup=HarnessCleanup(attempt_id=first.attempt_id, session_id=first.session_id, boundary="fixture",
                               process_tree_stopped=True, evidence=reference("resume-cleanup-1")),
    )

    context = RepositoryContextSummary(
        manifest=work.repository_work.context_manifest,
        source_fingerprint=work.repository_work.source.fingerprint,
        omissions=0, truncated_items=0,
    )
    store = EventStore(tmp_path / "resume-events.jsonl")
    store.append(Event(event_type="work_repository_context", payload={
        "contract_id": work.contract_id, "repository_context": context.model_dump(mode="json"),
    }))
    store.append(interruption_event(previous))
    anchor = store.checkpoint()

    checkpoint = materialize_checkpoint(work.contract_id, store.events())
    digest = render_digest(checkpoint)
    resumed_attempt, resumed_session = resume_harness_attempt(
        previous, first_session, checkpoint, digest, work, first.harness, "resume-attempt-2",
    )

    exemplar = make_row(work, evaluator, KEYS[0], PROGRAM, 0.0)
    candidate = exemplar.packet.candidate
    contents = {"program.py": PROGRAM, "README.md": README}
    snapshot = CandidateSnapshot(candidate, contents)
    packet, _ = RepositoryEvaluationRunner(ArithmeticFixture(evaluator.environment)).evaluate(
        work, snapshot, evaluator, attempt_id=resumed_attempt.attempt_id, packet_id="packet:resume-attempt-2",
    )
    candidate_ref = DigestReference(reference="artifact:frozen-worker-candidate", digest=candidate.fingerprint)
    resumed_result = HarnessResult(
        attempt=resumed_attempt, terminal="settled", event_count=0, trace=trace,
        cleanup=HarnessCleanup(attempt_id=resumed_attempt.attempt_id, session_id=resumed_session.session_id,
                               boundary="fixture", process_tree_stopped=True,
                               evidence=reference("resume-cleanup-2")),
        candidate=candidate_ref, candidate_disposition="frozen",
    )
    return work, evaluator, store, anchor, previous, resumed_result, packet


def trace(result):
    return RetainedTrace(result.model_dump_json().encode(), b"", result.fingerprint)


def replay(history, **overrides):
    work, _, store, anchor, first, second, _ = history
    args = {"contract": work, "store": store, "anchor": anchor, "previous": trace(first),
            "resumed": trace(second), "max_bytes": 65536}
    return verify_interrupted_resume(**(args | overrides))


def test_anchor_limits_projection_to_the_handoff_and_acceptance_is_independent(history):
    work, profile, store, _, first, second, packet = history
    store.append(Event(event_type="work_fact", payload={"contract_id": work.contract_id,
                                                        "text": "arrived after the handoff"}))
    retained = replay(history, store=EventStore(store.path))
    assert retained == second and retained.acceptance == "not_evaluated"
    assert retained.attempt.session_id != first.attempt.session_id
    assert first.candidate is None and retained.candidate_disposition == "frozen"
    evaluation = readback_repository_attempt(
        work, profile, retained, packet,
        expected_result_fingerprint=second.fingerprint, expected_packet_fingerprint=packet.fingerprint,
    )
    assert evaluation.disposition.value == "ACCEPTED"
    stale = packet.model_copy(update={"evidence": packet.evidence.model_copy(
        update={"attempt_id": first.attempt.attempt_id})})
    with pytest.raises(ValueError):
        readback_repository_attempt(
            work, profile, retained, stale,
            expected_result_fingerprint=second.fingerprint, expected_packet_fingerprint=stale.fingerprint,
        )


def test_wrong_anchor_or_event_cutoff_cannot_supply_a_checkpoint(history):
    _, _, store, anchor, *_ = history
    events = store.events()
    for invalid in (None, replace(anchor, event_count=0), replace(anchor, event_count=True),
                    replace(anchor, head_hash="a" * 64), replace(anchor, log_id="other"),
                    replace(anchor, head_hash=events[0].event_hash, event_count=1, seq=1)):
        with pytest.raises((ValueError, ReplayError)):
            replay(history, anchor=invalid)
    store.path.write_bytes(store.path.read_bytes().splitlines(keepends=True)[0])
    with pytest.raises((ValueError, ReplayError)):
        replay(history)


@pytest.mark.parametrize("field", ["previous_attempt", "checkpoint", "digest"])
def test_repinning_new_result_cannot_replace_one_link(history, field):
    second = history[5]
    other = second.attempt.model_copy(update={field: reference("other-checkpoint")})
    with pytest.raises(ValueError):
        replay(history, resumed=trace(second.model_copy(update={"attempt": other})))


def test_reused_session_or_different_crew_is_not_a_resumption(history):
    _, _, _, _, first, second, _ = history
    for change in ({"crew_id": "different"}, {"session_id": first.attempt.session_id},
                   {"attempt_id": first.attempt.attempt_id}, {"attempt_number": 1}):
        wrong = second.attempt.model_copy(update=change)
        cleanup = second.cleanup.model_copy(update={"attempt_id": wrong.attempt_id, "session_id": wrong.session_id})
        with pytest.raises(ValueError):
            replay(history, resumed=trace(second.model_copy(update={"attempt": wrong, "cleanup": cleanup})))


def test_wrong_result_pins_trace_bytes_or_combined_budget_are_rejected(history):
    first, second = map(trace, history[4:6])
    for which, item in (("previous", first), ("resumed", second)):
        for changed in (replace(item, fingerprint="bad"), replace(item, trace=b"bad")):
            with pytest.raises(ValueError):
                replay(history, **{which: changed})
    limit = len(first.result) + len(second.result)
    assert replay(history, max_bytes=limit) == history[5]
    for invalid in (limit - 1, 0, True):
        with pytest.raises(ValueError):
            replay(history, max_bytes=invalid)


def test_terminal_and_derived_digest_are_checked_independently(history):
    *_, first, second, _ = history
    for terminal in ("settled", "protocol_error", "policy_denied"):
        with pytest.raises(ValueError):
            interruption_event(first.model_copy(update={"terminal": terminal}))
    with pytest.raises(ValueError):
        interruption_event(first.model_copy(update={"candidate": second.candidate, "candidate_disposition": "discarded"}))
    with pytest.raises(ValueError):
        replay(history, previous=trace(first.model_copy(update={"terminal": "timed_out"})))
    with pytest.raises(ValueError):
        replay(history, max_chars=10)


@pytest.mark.parametrize("change", ["unaltered", "missing", "changed", "duplicate", "reordered"])
def test_even_a_new_log_anchor_cannot_substitute_actions_for_the_retained_trace(history, tmp_path, change):
    work, _, source, _, first, second, _ = history
    _, actions = retained_fixture_trace()
    actions = tuple(action.model_copy(update={
        "attempt_id": first.attempt.attempt_id, "contract_id": work.contract_id,
        "session_id": first.attempt.session_id, "harness_digest": first.attempt.harness.fingerprint,
    }) for action in actions[:2])
    raw = semantic_trace_bytes(actions)
    first = first.model_copy(update={
        "trace": first.trace.model_copy(update={"digest": content_digest(raw)}), "event_count": len(actions),
    })
    pinned = RetainedTrace(first.model_dump_json().encode(), raw, first.fingerprint)
    store = EventStore(tmp_path / "other.jsonl")
    store.append(Event(event_type="work_repository_context", payload=source.events()[0].payload))
    records = [item.event() for item in actions]
    if change == "missing":
        records.pop()
    elif change == "changed":
        records[-1].payload["semantic_action"]["summary"] = "completed"
    elif change == "duplicate":
        records.append(records[0])
    elif change == "reordered":
        records.reverse()
    for record in records:
        store.append(record)
    store.append(interruption_event(first))
    checkpoint = materialize_checkpoint(work.contract_id, store.events())
    old = WorkSession(contract_id=work.contract_id, crew_id=first.attempt.crew_id,
                      session_id=first.attempt.session_id)
    retry, _ = resume_harness_attempt(first, old, checkpoint, render_digest(checkpoint),
                                      work, second.attempt.harness, second.attempt.attempt_id)
    cleanup = second.cleanup.model_copy(update={"session_id": retry.session_id})
    result = second.model_copy(update={"attempt": retry, "cleanup": cleanup})
    args = {"store": store, "anchor": store.checkpoint(), "previous": pinned, "resumed": trace(result)}
    if change == "unaltered":
        assert replay(history, **args) == result
    else:
        with pytest.raises(ValueError):
            replay(history, **args)


def test_untrusted_rewritten_history_is_rejected_even_if_the_last_event_is_unchanged(history):
    store = history[2]
    original = store.path.read_bytes()
    changed = original.replace(b"work_repository_context", b"work_repository_contexT")
    assert changed != original
    store.path.write_bytes(changed)
    with pytest.raises((ReplayError, ValueError)):
        replay(history)
