"""Coordinator regressions; real containment is qualified by the gVisor job."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from long_haul.decisions import DecisionLifecycle, materialize_decision
from long_haul.decisions.engine import DecisionRecord
from long_haul.decisions.isolated_capture import (
    ContributorProgram,
    capture_isolated_initial,
    collect_isolated_initial,
)
from long_haul.events import Event, EventStore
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


def test_contributor_count_and_aggregate_program_size_are_bounded(monkeypatch):
    sandbox, seen = _sandbox(monkeypatch, lambda _task, _index: b'{"position":"support"}')
    names = [f"p{index}" for index in range(65)]
    record = DecisionRecord(id="d", proposal="p", participants=set(names))
    with pytest.raises(ValueError, match="exact participant coverage"):
        collect_isolated_initial(record, tuple(ContributorProgram(name, b"x") for name in names), sandbox)
    names = names[:5]
    record = DecisionRecord(id="d", proposal="p", participants=set(names))
    with pytest.raises(ValueError, match="bounded nonempty"):
        collect_isolated_initial(record, tuple(ContributorProgram(name, b"x" * 1048576) for name in names), sandbox)
    assert not seen


def test_oversized_position_writes_no_partial_batch(monkeypatch, tmp_path):
    sandbox, _seen = _sandbox(monkeypatch, lambda _task, _index: b"x" * 16385)
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"A"}),
                                         actor="A", source="fixture")
    before = store.events()
    with pytest.raises(ValueError, match="position exceeds"):
        capture_isolated_initial(lifecycle, (ContributorProgram("A", b"a"),), sandbox, actor="A")
    assert store.events() == before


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


def test_batch_is_one_event_and_replays_with_runtime_provenance(monkeypatch, tmp_path):
    sandbox, _ = _sandbox(monkeypatch, lambda task, _index: json.dumps(
        {"position": "support", "rationale": task["participant"]}).encode())
    store = EventStore(tmp_path / "events.jsonl")
    record = DecisionRecord(id="d", proposal="p", participants={"A", "B"})
    lifecycle = DecisionLifecycle.create(store, record, actor="A", source="fixture")
    captures = capture_isolated_initial(lifecycle, (ContributorProgram("A", b"a"), ContributorProgram("B", b"b")),
                                        sandbox, actor="A")
    events = store.events()
    assert len(events) == 2
    assert events[-1].payload["operation"] == "initial_batch_captured"
    assert len(events[-1].payload["batch"]) == 2
    assert events[-1].payload["batch"][0]["receipt"]["container_id"] == captures[0].receipt.container_id
    replayed = materialize_decision(EventStore(store.path).events(), "d")
    assert replayed.initial_positions == tuple(item.position for item in captures)
    assert replayed == lifecycle.record


@pytest.mark.parametrize("field", ["input_digest", "duplicate_participant", "cleanup", "position_size", "receipt_digest"])
def test_replay_rejects_forged_batch_provenance(monkeypatch, tmp_path, field):
    sandbox, _ = _sandbox(monkeypatch, lambda _task, _index: b'{"position":"support"}')
    store = EventStore(tmp_path / "events.jsonl")
    lifecycle = DecisionLifecycle.create(store, DecisionRecord(id="d", proposal="p", participants={"A", "B"}),
                                         actor="A", source="fixture")
    capture_isolated_initial(lifecycle, (ContributorProgram("A", b"a"), ContributorProgram("B", b"b")), sandbox, actor="A")
    events = store.events()
    bad = events[-1].model_copy(deep=True)
    batch = bad.payload["batch"]
    if field == "input_digest":
        batch[0]["input_digest"] = "sha256:" + "0" * 64
    elif field == "duplicate_participant":
        batch[1]["position"]["participant"] = "A"
    elif field == "cleanup":
        batch[0]["receipt"]["cleanup"] = "failed"
    elif field == "position_size":
        batch[0]["position"]["rationale"] = "x" * 16385
    else:
        batch[0]["receipt"]["stdout_digest"] = "not-a-digest"
    with pytest.raises(ValueError):
        materialize_decision([events[0], bad], "d")


def test_concurrent_history_change_rejects_whole_batch(monkeypatch, tmp_path):
    store = EventStore(tmp_path / "events.jsonl")
    record = DecisionRecord(id="d", proposal="p", participants={"A", "B"})
    lifecycle = DecisionLifecycle.create(store, record, actor="A", source="fixture")
    def respond(_task, index):
        if index == 2:
            EventStore(store.path).append(Event(event_type="observation", source="competing-writer"))
        return b'{"position":"support"}'
    sandbox, _ = _sandbox(monkeypatch, respond)
    with pytest.raises(ValueError, match="history changed"):
        capture_isolated_initial(lifecycle, (ContributorProgram("A", b"a"), ContributorProgram("B", b"b")),
                                 sandbox, actor="A")
    assert [event.event_type for event in store.events()] == ["decision_lifecycle", "observation"]
    assert lifecycle.record.initial_positions == ()
