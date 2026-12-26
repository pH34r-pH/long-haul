"""Hermetic wire/metadata fixtures; no Pi install, subprocess, network, or model."""
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from long_haul.__main__ import main
from long_haul.adapters.fixture_harness import FixtureCodingHarness
from long_haul.adapters.harness_trace import (
    TraceAdmissionDenied,
    TraceArgumentsInvalid,
    TraceNormalizationPolicy,
    TraceNormalizer,
    TraceUseAdmission,
    supported_pi_tools,
)
from long_haul.adapters.pi_trajectory import PiTrajectoryProjector
from long_haul.events.store import EventStore
from long_haul.resource_policy import (
    AuthorityClass,
    PolicyRule,
    ResourceAction,
    ResourceIdentity,
    ResourceLifecycle,
    ResourcePolicyProfile,
    ResourceUseRequest,
)
from long_haul.work import (
    ProgressMonitor,
    WorkCheckpoint,
    WorkContract,
    WorkSession,
    render_digest,
)
from long_haul.work.harness import (
    CodingHarnessAdapter,
    HarnessCleanup,
    HarnessIdentity,
    HarnessResult,
    HarnessState,
    SemanticActionEventV1,
    harness_attempt,
    progress_event,
    resume_harness_attempt,
    semantic_trace_bytes,
    verify_semantic_trace,
)
from long_haul.work.progress import ProgressKind, ProgressPolicy
from long_haul.work.repository_models import DigestReference, content_digest
from long_haul.work.trace_replay import replay_trajectory

NOW = datetime(2026, 11, 11, tzinfo=UTC)
KEY = b"hermetic-fixture-external-key-material-256-bits"


def reference(name):
    return DigestReference(reference="urn:fixture:" + name, digest=content_digest(name.encode()))


def core(*, disclose_paths=False, disclose_native_ids=False, harness="fixture"):
    extension = {"source": {"repository_id": "fixture/repository", "visibility": "public",
                            "data_class": "public", "commit": "a" * 40, "tree": "b" * 40},
                 "task": reference("task"), "environment": reference("environment"),
                 "toolchain": reference("toolchain"), "context_manifest": reference("context"),
                 "public_evaluation": reference("evaluator")}
    contract = WorkContract(
        contract_id="contract", mission_id="mission", objective="repair fixture", allowed_paths=["fixture"],
        forbidden_paths=["fixture/private"], capabilities=["read", "edit", "search"],
        budget={"wall_seconds": 30, "max_attempts": 2}, repository_work=extension,
        success_predicates=[{"predicate_id": "tests", "kind": "test", "description": "external test",
                             "command": ["trusted-check"]}],
    )
    session = WorkSession(contract_id="contract", crew_id="crew", session_id="session")
    identity = HarnessIdentity(harness_id=harness, package_name="fixture" if harness == "fixture" else "pi",
                               package_version="1", protocol="pi-rpc-fixture-v1",
                               source=reference("source"), artifact=reference("artifact"),
                               configuration=reference("configuration"))
    attempt = harness_attempt(contract, session, identity, "attempt")
    profile = ResourcePolicyProfile(
        identity=ResourceIdentity(resource_id="urn:fixture:trace", resource_type="operational-trace"),
        authority_class=AuthorityClass.AUTHORITATIVE_CONTROL, lifecycle=ResourceLifecycle.ACTIVE,
        policy_id="urn:fixture:trace-policy", policy_assigner="urn:fixture:operator",
        permissions=[PolicyRule(rule_id="trace", actions=[ResourceAction.ANNOTATE],
                                purposes=["operational-trace"], crew_ids=["crew"], contract_ids=["contract"])],
    )
    request = ResourceUseRequest(request_id="trace-request", resource_id=profile.identity.resource_id,
                                 caller_id="session", crew_id="crew", contract_id="contract", mission_id="mission",
                                 repository_id="fixture/repository", action=ResourceAction.ANNOTATE,
                                 purpose="operational-trace", now=NOW)
    admission = TraceUseAdmission(profile, profile.fingerprint, request)
    policy = TraceNormalizationPolicy(key_reference=reference("key-reference"), disclose_paths=disclose_paths,
                                      disclose_native_ids=disclose_native_ids)
    normalizer = TraceNormalizer(contract, attempt, policy, KEY, admission)
    return contract, session, attempt, normalizer


def start(call="call-1", tool="read", args=None):
    return {"type": "tool_execution_start", "toolCallId": call, "toolName": tool,
            "args": {"path": "fixture/code.py"} if args is None else args}


def end(call="call-1", tool="read", *, error=False, result=None):
    return {"type": "tool_execution_end", "toolCallId": call, "toolName": tool,
            "isError": error, "result": {"content": [{"type": "text", "text": "private canary"}]}
            if result is None else result}


def feed(projector, records):
    for n, record in enumerate(records, 1):
        projector.feed(record, NOW + timedelta(milliseconds=n), n * 1000000)
    return projector.events


def cleanup(attempt, *, stopped=True, boundary="fixture"):
    return HarnessCleanup(attempt_id=attempt.attempt_id, session_id=attempt.session_id,
                          boundary=boundary, process_tree_stopped=stopped, evidence=reference("cleanup"))


def test_correlated_ordered_actions_preserve_ids_without_private_payloads(tmp_path):
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    events = feed(projector, [start(), end(), {"type": "agent_end", "messages": ["SECRET_REASONING"]},
                              {"type": "agent_settled", "aborted": False}])
    assert [e.phase for e in events] == ["start", "end", "lifecycle"]
    assert [e.sequence for e in events] == [1, 2, 3]
    assert events[1].native_id == normalizer.native_id("call-1")[0] and events[1].duration_seconds == .001
    assert events[1].arguments.target_fingerprint and events[1].arguments.argument_fingerprint
    assert events[1].arguments.path is None
    assert projector.state.terminal == "settled"
    store = EventStore(tmp_path / "events.jsonl")
    for event in events:
        store.append(event.event())
    history = store.export_jsonl()
    for canary in ["private canary", "SECRET_REASONING", "fixture/code.py", KEY.decode()]:
        assert canary not in history
    assert [e.payload["semantic_action"]["sequence"] for e in store.events()] == [1, 2, 3]


def retained_fixture_trace():
    _, _, attempt, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    records = [record for index in range(3)
               for record in (start(str(index)), end(str(index), error=True))]
    events = tuple(feed(projector, [*records, {"type": "agent_settled", "aborted": False}]))
    return projector.state.finish(events, cleanup(attempt)), events


def verify_fixture_trace(result, trace, *, expected=None, budget=64 * 1024):
    return verify_semantic_trace(
        result.model_dump_json().encode(), trace,
        expected_result_fingerprint=result.fingerprint if expected is None else expected,
        max_bytes=budget,
    )


def test_verified_trace_replays_progress_without_tool_payloads():
    result, events = retained_fixture_trace()
    trace = semantic_trace_bytes(events)
    assert result.trace.digest == content_digest(trace)
    assert b"private canary" not in trace and b"fixture/code.py" not in trace
    restored, readback = verify_fixture_trace(result, trace)
    assert restored == result and readback == events
    assert restored.acceptance == "not_evaluated"
    monitor = ProgressMonitor()
    repeated = [progress_event(monitor, event) for event in readback if event.phase == "end"]
    assert repeated[0] is None
    assert repeated[1].payload["reason"] == "repeated_failure_pair"


def test_replay_report_retains_observed_failures_for_both_policies():
    result, events = retained_fixture_trace()
    result_bytes, trace = result.model_dump_json().encode(), semantic_trace_bytes(events)
    settings = {"expected_result_fingerprint": result.fingerprint, "max_bytes": len(result_bytes) + len(trace)}
    baseline = replay_trajectory(result_bytes, trace, **settings)
    alternate = replay_trajectory(
        result_bytes, trace, **settings, policy=ProgressPolicy(
            repeated_failure_limit=3, consecutive_limit=4, repeated_call_limit=4, max_no_progress_steps=2,
        ),
    )
    assert baseline["trace"] == alternate["trace"] == result.trace.model_dump(mode="json")
    assert baseline["result_fingerprint"] == alternate["result_fingerprint"] == result.fingerprint
    assert baseline["terminal"] == "settled" and baseline["acceptance"] == "not_evaluated"
    assert baseline["event_phases"] == {"start": 3, "end": 3, "lifecycle": 1}
    summary = baseline["replay"]
    assert summary["completed_actions"] == 3 and summary["outcomes"] == {"failure": 3}
    assert summary["completion_durations"] == {"observed": 3, "missing": 0, "observed_sum_seconds": pytest.approx(0.003)}
    assert [(s["sequence"], s["reason"]) for s in summary["signals"]] == [
        (4, "repeated_failure_pair"), (6, "repeated_failure_pair"),
    ]
    assert summary["first_termination_signal"] is None
    assert alternate["replay"]["first_termination_signal"] == 4
    assert alternate["replay"]["completed_actions"] == 3
    assert alternate["replay"]["signals"][1]["sequence"] == 6
    assert baseline == replay_trajectory(result_bytes, trace, **settings)
    rendered = json.dumps(baseline)
    assert all(text not in rendered for text in ("fixture/code.py", "private canary", "hmac-sha256:", KEY.decode()))


def test_replay_preserves_credited_checks_and_flags_only_uncredited_repetitions():
    _, _, attempt, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    records = [record for i in range(4) for record in (start(str(i)), end(str(i)))]
    # A fixture classifies the readbacks as verification. The Pi observer alone cannot infer that.
    events = tuple(
        event.model_copy(update={"progress": ProgressKind.VERIFICATION}) if event.phase == "end" else event
        for event in feed(projector, [*records, {"type": "agent_settled", "aborted": False}])
    )
    result = projector.state.finish(events, cleanup(attempt))
    raw, trace = result.model_dump_json().encode(), semantic_trace_bytes(events)
    settings = {"expected_result_fingerprint": result.fingerprint, "max_bytes": len(raw) + len(trace)}
    strict = ProgressPolicy(consecutive_limit=2, repeated_call_limit=2, max_no_progress_steps=2)
    report = replay_trajectory(raw, trace, **settings, policy=strict)
    assert report["replay"]["progress_kinds"] == {"verification": 4}
    assert report["replay"]["outcomes"] == {"success": 4}
    assert [(s["sequence"], s["reason"]) for s in report["replay"]["signals"]] == [
        (8, "consecutive_repeated_action"),
    ]
    assert report["replay"]["first_termination_signal"] == 8
    alternate = replay_trajectory(raw, trace, **settings, policy=strict.model_copy(update={"verification_allowance": 3}))
    assert alternate["replay"]["signals"] == []
    assert report["result_fingerprint"] == alternate["result_fingerprint"] == result.fingerprint
    assert report["acceptance"] == alternate["acceptance"] == "not_evaluated"


def test_replay_rejects_mixed_normalization_even_for_exact_trace_bytes():
    result, events = retained_fixture_trace()
    changed = events[3].model_copy(update={"normalization": reference("different-normalizer")})
    trace = semantic_trace_bytes((*events[:3], changed, *events[4:]))
    result = result.model_copy(update={"trace": result.trace.model_copy(update={"digest": content_digest(trace)})})
    with pytest.raises(ValueError, match="different trace normalization"):
        replay_trajectory(
            result.model_dump_json().encode(), trace, expected_result_fingerprint=result.fingerprint,
            max_bytes=64 * 1024,
        )


def test_replay_cli_retains_empty_failure_and_checks_aggregate_read_budget(tmp_path, monkeypatch, capsys):
    _, _, attempt, _ = core()
    state = HarnessState(attempt)
    state.settle("provider_failure")
    result = state.finish((), cleanup(attempt))
    result_path, trace_path, policy_path = (tmp_path / name for name in ("result.json", "trace.jsonl", "policy.json"))
    result_bytes, policy = result.model_dump_json().encode(), b'{"repeated_failure_limit": 3}'
    result_path.write_bytes(result_bytes)
    trace_path.write_bytes(b"")
    policy_path.write_bytes(policy)
    budget = len(result_bytes) + len(policy)
    args = ["long_haul", "replay-trajectory", str(result_path), str(trace_path),
            "--expected-result-fingerprint", result.fingerprint, "--progress-policy", str(policy_path)]
    monkeypatch.setattr(sys, "argv", [*args, "--max-bytes", str(budget)])
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["terminal"] == "provider_failure"
    assert report["observed_events"] == report["replay"]["completed_actions"] == 0
    assert report["replay"]["completion_durations"]["observed_sum_seconds"] is None
    assert report["replay"]["signals"] == []
    assert report["policy"]["repeated_failure_limit"] == 3
    monkeypatch.setattr(sys, "argv", [*args, "--max-bytes", str(budget - 1)])
    with pytest.raises(SystemExit, match="byte budget"):
        main()
    duplicate = b'{"repeated_failure_limit": 2, "repeated_failure_limit": 3}'
    policy_path.write_bytes(duplicate)
    monkeypatch.setattr(sys, "argv", [*args, "--max-bytes", str(len(result_bytes) + len(duplicate))])
    with pytest.raises(SystemExit, match="invalid progress policy"):
        main()
    assert result_path.read_bytes() == result_bytes and trace_path.read_bytes() == b""


def test_trace_identity_and_local_read_budget_are_checked_before_decoding():
    result, events = retained_fixture_trace()
    trace = semantic_trace_bytes(events)
    with pytest.raises(ValueError, match="expected fingerprint"):
        verify_fixture_trace(result, trace, expected=reference("other").digest)
    with pytest.raises(ValueError, match="artifact identity"):
        verify_fixture_trace(result, trace[:-1])
    with pytest.raises(ValueError, match="byte budget"):
        verify_fixture_trace(result, trace, budget=len(result.model_dump_json().encode()) + len(trace) - 1)


@pytest.mark.parametrize("change", ["reordered", "different session", "wrong count"])
def test_trace_consistency_requires_exact_provenance_even_if_bytes_match_declared_hash(change):
    result, events = retained_fixture_trace()
    count = len(events)
    if change == "reordered":
        events = (events[1], events[0], *events[2:])
    elif change == "different session":
        events = (events[0].model_copy(update={"session_id": "unrelated"}), *events[1:])
    else:
        count += 1
    trace = semantic_trace_bytes(events)
    result = result.model_copy(update={
        "event_count": count, "trace": result.trace.model_copy(update={"digest": content_digest(trace)}),
    })
    with pytest.raises(ValueError, match="provenance or ordering|event count"):
        verify_fixture_trace(result, trace)


def test_trace_reader_reports_invalid_data_without_echoing_it():
    result, events = retained_fixture_trace()
    event = {**events[0].model_dump(mode="json"), "unexpected": "private test value"}
    trace = json.dumps(event).encode() + b"\n" + semantic_trace_bytes(events[1:])
    result = result.model_copy(update={"trace": result.trace.model_copy(update={"digest": content_digest(trace)})})
    with pytest.raises(ValueError, match="invalid semantic action record") as raised:
        verify_fixture_trace(result, trace)
    assert "private test value" not in str(raised.value)


def test_trace_reader_requires_canonical_result_bytes():
    result, events = retained_fixture_trace()
    with pytest.raises(ValueError, match="result record is not canonical"):
        verify_semantic_trace(
            result.model_dump_json(indent=2).encode(), semantic_trace_bytes(events),
            expected_result_fingerprint=result.fingerprint, max_bytes=64 * 1024,
        )


def test_trace_reader_retains_a_failed_attempt_with_zero_events():
    _, _, attempt, _ = core()
    state = HarnessState(attempt)
    state.settle("provider_failure")
    result = state.finish((), cleanup(attempt))
    restored, events = verify_fixture_trace(result, b"")
    assert not events and restored.terminal == "provider_failure"
    assert restored.acceptance == "not_evaluated"


def test_equivalent_target_and_default_arguments_have_same_keyed_signature():
    _, _, _, normalizer = core(disclose_paths=True)
    first = normalizer.normalize("read", {"path": "./fixture/code.py"}, NOW)[2]
    second = normalizer.normalize("read", {"path": "/workspace/fixture/code.py", "offset": 1}, NOW)[2]
    assert first == second and first.path == "fixture/code.py"
    _, _, attempt, other = core()
    changed = TraceNormalizer(other.contract, attempt, other.policy, b"another-fixture-key-material-32bytes", other.admission)
    assert changed.identity != other.identity
    assert changed.normalize("read", {"path": "fixture/code.py"}, NOW)[2].argument_fingerprint != first.argument_fingerprint


@pytest.mark.parametrize("path", ["../private", "/etc/passwd", "fixture/../other", ".git/config", "fixture/private/key"])
def test_scope_traversal_and_forbidden_targets_fail_without_retaining_them(path):
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    projector.feed(start(args={"path": path}), NOW, 1)
    assert projector.state.terminal == "protocol_error"
    assert len(projector.events) == 1 and projector.events[0].summary == "malformed_record"
    assert path not in projector.events[0].model_dump_json()


def test_content_query_and_result_fingerprints_are_not_raw_payloads():
    _, _, _, normalizer = core()
    secret = "Bearer SUPER_SECRET password=very-private https://private.invalid/token"
    write = normalizer.normalize("write", {"path": "fixture/code.py", "content": secret}, NOW)[2]
    grep = normalizer.normalize("grep", {"path": "fixture", "pattern": secret}, NOW)[2]
    assert write.content_fingerprint and grep.query_fingerprint
    assert secret not in write.model_dump_json() + grep.model_dump_json() + normalizer.result({"text": secret})
    with pytest.raises(TraceArgumentsInvalid):
        normalizer.normalize("read", {"path": "fixture/code.py", "environment": {"TOKEN": secret}}, NOW)
    with pytest.raises(TraceArgumentsInvalid):
        normalizer.normalize("read", {"path": "fixture/code.py", "offset": None}, NOW)


def test_repeated_equivalent_reads_and_failures_feed_existing_progress_monitor():
    _, _, _, normalizer = core()
    projector, monitor = PiTrajectoryProjector(normalizer), ProgressMonitor()
    interventions = []
    for n in range(3):
        projector.feed(start(str(n), args={"path": "./fixture/code.py", "offset": 1}), NOW, n * 2)
        ended = projector.feed(end(str(n), error=True), NOW, n * 2 + 1)[0]
        interventions.append(progress_event(monitor, ended))
    assert interventions[1].payload["reason"] == "repeated_failure_pair"
    assert "private canary" not in interventions[1].model_dump_json()


def test_only_measured_candidate_transition_can_count_as_mutation_progress():
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    projector.feed(start(tool="write", args={"path": "fixture/code.py", "content": "new"}), NOW, 1,
                   candidate_before=reference("before"))
    observed = projector.feed(end(tool="write", result={"details": {"fingerprint": "SELF_APPROVED"}}), NOW, 2)[0]
    assert observed.progress.value == "no_progress" and observed.candidate_after is None
    projector.feed(start("second", "write", {"path": "fixture/code.py", "content": "newer"}), NOW, 3,
                   candidate_before=reference("before"))
    measured = projector.feed(end("second", "write"), NOW, 4, candidate_after=reference("after"))[0]
    assert measured.progress.value == "state_change"
    assert "SELF_APPROVED" not in observed.model_dump_json()


@pytest.mark.parametrize("records", [
    [end()], [start(), start()], [start(), end(tool="write")],
    [start(), {**end(), "isError": "false"}],
    [start(call="https://private.invalid")],
])
def test_malformed_or_uncorrelated_events_terminate_explicitly(records):
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    feed(projector, records)
    assert projector.state.terminal == "protocol_error"


def test_unknown_tool_is_visible_and_never_classified_as_a_harmless_read():
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    feed(projector, [start(tool="bash", args={"command": "publish private canary"})])
    assert projector.state.terminal == "protocol_error"
    assert projector.events[0].action == "unknown" and projector.events[0].consequence == "unknown"
    assert "publish private canary" not in projector.events[0].model_dump_json()


@pytest.mark.parametrize("capabilities", [["test"], ["shell"], ["read", "test"], ["deploy"]])
def test_supported_profile_declines_shell_and_test_only_bash_projection(capabilities):
    contract, _, _, _ = core()
    contract.capabilities = capabilities
    with pytest.raises(ValueError, match="does not admit"):
        supported_pi_tools(contract)


def test_agent_end_is_not_terminal_and_recovery_does_not_copy_messages():
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    feed(projector, [{"type": "agent_end"}])
    assert projector.state.terminal is None
    projector.feed({"type": "auto_retry_start", "errorMessage": "private canary"}, NOW + timedelta(seconds=1), 2000000)
    projector.feed({"type": "auto_retry_end", "success": True}, NOW + timedelta(seconds=2), 3000000)
    projector.feed({"type": "agent_settled", "aborted": False}, NOW + timedelta(seconds=3), 4000000)
    assert projector.state.terminal == "settled"
    assert [e.summary for e in projector.events] == ["retry_started", "retry_completed", "settled"]
    assert "private canary" not in json.dumps([e.model_dump(mode="json") for e in projector.events])


@pytest.mark.parametrize("failure,terminal", [
    ({"type": "auto_retry_end", "success": False, "finalError": "secret"}, "provider_failure"),
    ({"type": "compaction_end", "reason": "overflow", "errorMessage": "secret"}, "context_exhausted"),
])
def test_provider_and_context_failures_remain_distinct(failure, terminal):
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer)
    feed(projector, [failure, {"type": "agent_settled", "aborted": False}])
    assert projector.state.terminal == terminal


def test_current_policy_expiry_revocation_and_scope_are_enforced_before_projection():
    _, _, attempt, normalizer = core()
    grant = normalizer.admission
    with pytest.raises(TraceAdmissionDenied):
        replace(grant, request=grant.request.model_copy(update={"crew_id": "other"})).authorize(attempt, NOW)
    grant.profile.privacy.retention_until = NOW + timedelta(seconds=1)
    pinned = replace(grant, expected_policy_fingerprint=grant.profile.fingerprint)
    assert pinned.authorize(attempt, NOW)
    with pytest.raises(TraceAdmissionDenied):
        pinned.authorize(attempt, NOW + timedelta(seconds=2))
    grant.profile.lifecycle = ResourceLifecycle.RETRACTED
    projector = PiTrajectoryProjector(normalizer)
    projector.feed(start(), NOW, 1)
    assert projector.state.terminal == "policy_denied" and not projector.events


def test_fixture_adapter_and_cleanup_before_freeze_are_not_real_qualification():
    _, _, attempt, normalizer = core()
    adapter = FixtureCodingHarness(normalizer, (start(), end(), {"type": "agent_settled", "aborted": False}))
    assert isinstance(adapter, CodingHarnessAdapter)
    adapter.start(attempt)
    with pytest.raises(ValueError, match="unfinished"):
        adapter.finish(cleanup(attempt), reference("candidate"))
    for n in range(3):
        adapter.poll(NOW, n)
    with pytest.raises(ValueError, match="cleanup"):
        adapter.finish(cleanup(attempt, stopped=False), reference("candidate"))
    result = adapter.finish(cleanup(attempt), reference("candidate"))
    assert result.acceptance == "not_evaluated" and result.candidate_disposition == "frozen"
    with pytest.raises(ValueError):
        adapter.finish(cleanup(attempt))
    _, _, _, real = core(harness="pi")
    with pytest.raises(ValueError, match="real harness"):
        FixtureCodingHarness(real, ())


def test_cancellation_pending_actions_and_crashes_retain_discarded_attempts():
    _, _, attempt, normalizer = core()
    adapter = FixtureCodingHarness(normalizer, (start(),))
    adapter.start(attempt)
    adapter.poll(NOW, 1)
    adapter.cancel()
    adapter.poll(NOW, 2)
    result = adapter.finish(cleanup(attempt), reference("discarded-candidate"))
    assert result.terminal == "cancelled" and result.candidate_disposition == "discarded"
    assert adapter.projector.events[-2].summary == "interrupted"
    assert adapter.projector.events[-1].summary == "settled"
    crashed = PiTrajectoryProjector(normalizer)
    crashed.eof(NOW, 1)
    assert crashed.state.terminal == "harness_crash"


def test_resume_is_fresh_and_retains_checkpoint_and_attempt_provenance():
    contract, session, attempt, _normalizer = core()
    state = HarnessState(attempt)
    state.settle("provider_failure")
    previous = state.finish((), cleanup(attempt), reference("discarded"))
    checkpoint = WorkCheckpoint(contract_id=contract.contract_id, through_event_id="event-1")
    digest = render_digest(checkpoint)
    digest.context_manifest = contract.repository_work.context_manifest
    resumed, new_session = resume_harness_attempt(previous, session, checkpoint, digest, contract,
                                                  attempt.harness, "attempt-2")
    assert new_session.session_id != session.session_id
    assert new_session.resumed_from_session_id == session.session_id
    assert resumed.previous_attempt.digest == previous.fingerprint
    assert resumed.checkpoint and resumed.digest and resumed.contract_digest == attempt.contract_digest


@pytest.mark.parametrize("change", [
    {"contract_id": "other-contract"},
    {"mission_id": "other-mission"},
    {"repository_id": "other/repository"},
    {"repository_extension_digest": content_digest(b"other-extension")},
    {"context_manifest": reference("other-context")},
    {"context_manifest": DigestReference(reference="artifact:alias", digest=reference("context").digest)},
])
def test_resume_rechecks_prior_attempt_against_frozen_contract(change):
    contract, session, attempt, _ = core()
    state = HarnessState(attempt)
    state.settle("provider_failure")
    previous = state.finish((), cleanup(attempt))
    changed = previous.model_copy(update={"attempt": attempt.model_copy(update=change)})
    checkpoint = WorkCheckpoint(contract_id=contract.contract_id)
    digest = render_digest(checkpoint)
    digest.context_manifest = contract.repository_work.context_manifest
    with pytest.raises(ValueError, match="frozen repository contract"):
        resume_harness_attempt(changed, session, checkpoint, digest, contract, attempt.harness, "attempt-2")


@pytest.mark.parametrize("change", [{"attempt_number": 3}, {"repository_id": "other/repository"}])
def test_reject_inconsistent_attempt_before_normalizing_or_admitting_tools(change):
    from long_haul.adapters.pi_admission import PiToolAdmission

    contract, _, attempt, normalizer = core(harness="pi")
    changed = attempt.model_copy(update=change)
    with pytest.raises(ValueError, match="retry budget|frozen repository contract"):
        TraceNormalizer(contract, changed, normalizer.policy, KEY, normalizer.admission)
    guard = PiToolAdmission(normalizer, {})
    normalizer.attempt = changed
    with pytest.raises(TraceAdmissionDenied):
        guard.start(start())


@pytest.mark.parametrize("number", [True, 1.0, "1", 0, -1])
def test_attempt_numbers_must_be_positive_integers_on_launch_and_import(number):
    contract, session, attempt, _ = core()
    with pytest.raises(ValueError, match="retry budget"):
        harness_attempt(contract, session, attempt.harness, "new", attempt_number=number)
    with pytest.raises(ValidationError):
        type(attempt).model_validate({**attempt.model_dump(), "attempt_number": number})


def test_bounded_streams_and_strict_models_fail_visibly():
    _, _, _, normalizer = core()
    projector = PiTrajectoryProjector(normalizer, max_records=1)
    feed(projector, [{"type": "message_update", "thinking": "never persist"}, {"type": "message_update"}])
    assert projector.state.terminal == "resource_exhausted" and not projector.events
    with pytest.raises(ValueError, match="256 bits"):
        TraceNormalizer(normalizer.contract, normalizer.attempt, normalizer.policy, b"weak", normalizer.admission)
    event = feed(PiTrajectoryProjector(normalizer), [start()])[0]
    with pytest.raises(ValidationError):
        SemanticActionEventV1.model_validate({**event.model_dump(), "raw_arguments": {"secret": "no"}})


def test_fixture_replay_is_deterministic_and_search_defaults_are_canonical():
    _, _, _, normalizer = core()
    first = feed(PiTrajectoryProjector(normalizer), [start(), end(), {"type": "agent_settled", "aborted": False}])
    second = feed(PiTrajectoryProjector(normalizer), [start(), end(), {"type": "agent_settled", "aborted": False}])
    assert first == second
    implicit = normalizer.normalize("grep", {"path": "./fixture", "pattern": "secret query"}, NOW)[2]
    explicit = normalizer.normalize("grep", {"pattern": "secret query", "path": "fixture", "context": 0,
                                               "literal": False, "ignoreCase": False, "limit": 100}, NOW)[2]
    assert implicit == explicit


def test_resume_budget_and_trace_provenance_cannot_be_bypassed():
    contract, session, attempt, normalizer = core()
    last = harness_attempt(contract, session, attempt.harness, "last-attempt", attempt_number=2)
    state = HarnessState(last)
    state.settle("settled")
    result = state.finish((), cleanup(last))
    checkpoint = WorkCheckpoint(contract_id=contract.contract_id)
    digest = render_digest(checkpoint)
    digest.context_manifest = contract.repository_work.context_manifest
    with pytest.raises(ValueError, match="retry budget"):
        resume_harness_attempt(result, session, checkpoint, digest, contract, attempt.harness, "third-attempt")
    event = feed(PiTrajectoryProjector(normalizer), [start()])[0]
    invalid = HarnessState(attempt)
    invalid.settle("settled")
    with pytest.raises(ValueError, match="provenance"):
        invalid.finish((event.model_copy(update={"attempt_id": "forged"}),), cleanup(attempt))
    with pytest.raises(ValidationError):
        HarnessCleanup(attempt_id="attempt", session_id="session", boundary="fixture",
                       process_tree_stopped="true", evidence=reference("cleanup"))


def test_deadlines_are_executor_observations_and_cancel_does_not_hide_protocol_failure():
    _, _, _, normalizer = core()
    timed = PiTrajectoryProjector(normalizer)
    timed.interrupt("timed_out", NOW, 1)
    assert timed.state.terminal == "timed_out"
    malformed = PiTrajectoryProjector(normalizer)
    malformed.state.cancel()
    malformed.feed(end(), NOW, 1)
    assert malformed.state.terminal == "protocol_error"


@pytest.mark.parametrize("mutation", [
    {"cleanup": {"attempt_id": "other-attempt"}},
    {"cleanup": {"session_id": "other-session"}},
    {"cleanup": {"boundary": "sandbox"}},
    {"cleanup": {"process_tree_stopped": False}},
    {"terminal": "cancelled", "candidate_disposition": "frozen"},
    {"terminal": "provider_failure", "candidate_disposition": "frozen"},
    {"candidate": None, "candidate_disposition": "frozen"},
    {"candidate_disposition": "none"},
])
def test_imported_attempt_result_cannot_mismatch_cleanup_or_candidate_state(mutation):
    _, _, attempt, _ = core()
    state = HarnessState(attempt)
    state.settle("settled")
    valid = state.finish((), cleanup(attempt), reference("candidate"))
    payload = valid.model_dump(mode="json")
    for key, value in mutation.items():
        if key == "cleanup":
            payload[key].update(value)
        else:
            payload[key] = value
    with pytest.raises(ValidationError):
        HarnessResult.model_validate(payload)


def test_model_copy_cannot_bypass_cleanup_validation_at_resume():
    contract, session, attempt, _ = core()
    state = HarnessState(attempt)
    state.settle("settled")
    previous = state.finish((), cleanup(attempt))
    forged = previous.model_copy(update={"cleanup": previous.cleanup.model_copy(update={"attempt_id": "wrong"})})
    checkpoint = WorkCheckpoint(contract_id=contract.contract_id)
    digest = render_digest(checkpoint)
    digest.context_manifest = contract.repository_work.context_manifest
    with pytest.raises(ValidationError):
        resume_harness_attempt(forged, session, checkpoint, digest, contract, attempt.harness, "attempt-2")


@pytest.mark.parametrize("change", ["expiry", "revocation"])
def test_annotation_denial_mid_call_preserves_history_without_new_argument_events(change):
    _, _, attempt, normalizer = core(disclose_paths=True)
    grant = normalizer.admission
    if change == "expiry":
        grant.profile.privacy.retention_until = NOW + timedelta(seconds=1)
        normalizer.admission = replace(grant, expected_policy_fingerprint=grant.profile.fingerprint)
    projector = PiTrajectoryProjector(normalizer)
    projector.feed(start(), NOW, 1)
    history = projector.events
    assert history[0].arguments.path == "fixture/code.py"
    if change == "revocation":
        grant.profile.lifecycle = ResourceLifecycle.RETRACTED
        normalizer.admission = replace(grant, expected_policy_fingerprint=grant.profile.fingerprint)
    added = projector.feed(end(), NOW + timedelta(seconds=2), 2)
    assert added == () and projector.events == history
    assert projector.state.terminal == "policy_denied"
    with pytest.raises(ValueError, match="cleanup"):
        projector.state.finish(projector.events, cleanup(attempt, stopped=False))


def test_native_call_id_secret_carrier_is_keyed_by_default():
    _, _, _, normalizer = core()
    private_id = "SYNTHETIC_PRIVATE_NATIVE_ID_0123456789"
    projector = PiTrajectoryProjector(normalizer)
    events = feed(projector, [start(private_id), end(private_id)])
    assert events[0].native_id == events[1].native_id
    assert events[0].native_id != private_id
    assert private_id not in json.dumps([event.model_dump(mode="json") for event in events])
    assert events[0].native_id_mode == "keyed"
    _, _, _, disclosed = core(disclose_native_ids=True)
    assert disclosed.native_id(private_id) == (private_id, "raw")
