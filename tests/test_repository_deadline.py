"""Offline deadline behavior using synthetic candidates and sandbox results."""
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import repository_evaluator_fixture as fixture
from test_repository_evaluator import FixtureSandbox
from test_repository_recovery import _fixture_candidate

from long_haul.work import repository_evaluator as evaluator
from long_haul.work import repository_recovery as recovery
from long_haul.work import repository_sandbox as sandbox_module
from long_haul.work.repository_sandbox import DockerGVisorSandbox, SandboxResult


@pytest.fixture
def inputs(monkeypatch):
    return _fixture_candidate(monkeypatch)


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(evaluator, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def run(inputs, sandbox):
    sandbox.identity = inputs[2].sandbox
    return evaluator.RepositoryEvaluationRunner(sandbox).evaluate(
        *inputs, attempt_id="attempt", packet_id="packet"
    )


def test_deadline_is_shared_by_all_deadline_aware_commands(inputs, clock):
    work, _, profile = inputs

    class Aware(FixtureSandbox):
        def execute_before(self, target, command, *, deadline, recovery_id=None):
            self.deadlines.append((deadline, recovery_id))
            clock.now += 1
            return super().execute(target, command)

    sandbox = Aware(profile.environment)
    sandbox.deadlines = []
    packet, _ = run(inputs, sandbox)
    assert packet.validity == "valid"
    assert sandbox.deadlines == [(10 + work.budget.wall_seconds, None)] * 2


def test_legacy_sandbox_stops_after_command_exhausts_budget(inputs, clock):
    work, _, profile = inputs

    class Legacy(FixtureSandbox):
        def execute(self, target, command):
            result = super().execute(target, command)
            clock.now = 10 + work.budget.wall_seconds
            return result

    sandbox = Legacy(profile.environment)
    with pytest.raises(TimeoutError):
        run(inputs, sandbox)
    assert len(sandbox.calls) == 1


def test_binding_time_counts_and_equal_deadline_stops_before_materialization(inputs, clock, monkeypatch):
    work, _, profile = inputs
    original = evaluator._validate_binding

    def binding(*args):
        original(*args)
        clock.now = 10 + work.budget.wall_seconds

    monkeypatch.setattr(evaluator, "_validate_binding", binding)
    sandbox = FixtureSandbox(profile.environment)
    with pytest.raises(TimeoutError):
        run(inputs, sandbox)
    assert sandbox.calls == []


def test_completed_checks_at_deadline_return_invalid_packet(inputs, clock, monkeypatch):
    work, _, profile = inputs
    original = evaluator._observe_check
    count = 0

    def observe(*args, **kwargs):
        nonlocal count
        result = original(*args, **kwargs)
        count += 1
        if count == len(profile.checks):
            clock.now = 10 + work.budget.wall_seconds
        return result

    monkeypatch.setattr(evaluator, "_observe_check", observe)
    packet, result = run(inputs, FixtureSandbox(profile.environment))
    assert len(packet.checks) == len(profile.checks)
    assert packet.validity == "invalid"
    assert "evaluator exceeded work-contract wall budget" in packet.invalid_reasons
    assert result.disposition.value == "INCOMPLETE"


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf"), -float("inf"), True, "5", 10**400])
def test_invalid_mutated_budget_is_rejected_at_entry(inputs, clock, bad):
    work, _, profile = inputs
    work.budget.wall_seconds = bad
    sandbox = FixtureSandbox(profile.environment)
    with pytest.raises(ValueError, match="(?i)(wall|budget)"):
        run(inputs, sandbox)
    assert not sandbox.calls


@pytest.mark.parametrize("confirmed", [True, False])
def test_expiration_preserves_cleanup_confirmation_and_hold(inputs, clock, monkeypatch, tmp_path, confirmed):
    work, _, profile = inputs
    root = fixture.evaluator_recovery_root(tmp_path)
    if os.name != "posix":
        monkeypatch.setattr(recovery, "_private_owner", lambda _: True)
    sandbox = DockerGVisorSandbox.__new__(DockerGVisorSandbox)
    sandbox.identity = profile.sandbox
    sandbox.environment = profile.environment
    sandbox.recovery_root = root
    calls = []

    def unexpected_execute(*args, **kwargs):
        pytest.fail("deadline-aware execution was not selected")

    monkeypatch.setattr(sandbox, "execute", unexpected_execute)

    def execute_before(target, command, *, deadline, recovery_id):
        calls.append((deadline, recovery_id))
        assert target.parent == root / "evaluation.pending"
        assert recovery_id
        clock.now = deadline
        if confirmed and os.name == "nt":
            # NTFS refuses removal of the read-only files in this simulated POSIX root.
            for name in ("program.py", "README.md"):
                (target / name).chmod(0o600)
        return sandbox._retained_result("a" * 64, SandboxResult("timeout", outputs_observed=False), confirmed)

    monkeypatch.setattr(sandbox, "execute_before", execute_before, raising=False)
    expected = TimeoutError if confirmed else recovery.EvaluatorCleanupRequired
    with pytest.raises(expected):
        run(inputs, sandbox)
    assert len(calls) == 1
    assert calls[0][0] == 10 + work.budget.wall_seconds
    pending = root / "evaluation.pending"
    if confirmed:
        assert not pending.exists()
    else:
        assert (pending / "intent.json").is_file()
        assert list(pending.glob("long-haul-evaluator-*"))
        with pytest.raises(recovery.EvaluatorCleanupRequired):
            run(inputs, sandbox)
        assert len(calls) == 1


def test_time_spent_materializing_prevents_later_observations(inputs, clock, monkeypatch):
    work, snapshot, profile = inputs
    original = type(snapshot).materialize

    @contextmanager
    def slow_materialize(self, *, hold=None):
        with original(self, hold=hold) as target:
            clock.now += work.budget.wall_seconds
            yield target

    monkeypatch.setattr(type(snapshot), "materialize", slow_materialize)
    sandbox = FixtureSandbox(profile.environment)
    with pytest.raises(TimeoutError):
        run(inputs, sandbox)
    assert not sandbox.calls


def test_complete_packet_cannot_pass_after_slow_readback(inputs, clock, monkeypatch):
    work, _, profile = inputs
    checked = evaluator.evaluate_repository_packet

    def delayed_readback(*args):
        result = checked(*args)
        clock.now = 10 + work.budget.wall_seconds
        return result

    monkeypatch.setattr(evaluator, "evaluate_repository_packet", delayed_readback)
    packet, result = run(inputs, FixtureSandbox(profile.environment))
    assert packet.validity == "invalid"
    assert result.disposition.value == "INCOMPLETE"
    assert "evaluator exceeded work-contract wall budget" in packet.invalid_reasons


def test_command_timeout_does_not_erase_observed_partial_failure(inputs, clock):
    _, _, profile = inputs

    class TimedCommand(FixtureSandbox):
        def execute_before(self, target, command, *, deadline):
            return self.execute(target, command)

    sandbox = TimedCommand(profile.environment, outcome="timeout")
    packet, result = run(inputs, sandbox)
    assert len(sandbox.calls) == 2
    assert sum(check.outcome == "timeout" for check in packet.checks) == 2
    assert result.disposition.value == "INCOMPLETE"


@pytest.mark.parametrize("remaining", [0.25, 300.0])
def test_startup_and_output_obey_the_same_earlier_limit(inputs, clock, monkeypatch, remaining):
    _, _, profile = inputs
    adapter = DockerGVisorSandbox.__new__(DockerGVisorSandbox)
    adapter.environment = profile.environment
    monkeypatch.setattr(sandbox_module, "time", evaluator.time)
    owner = object()
    limits = []

    @contextmanager
    def attached(_):
        yield owner

    def startup(process, deadline):
        assert process is owner
        limits.append(deadline)
        clock.now += 0.1
        return sandbox_module.START_MARKER

    def output(process, stdin, config, *, deadline):
        assert process is owner
        limits.append(deadline)
        return "completed", b"ok", b""

    monkeypatch.setattr(adapter, "_attached_process", attached)
    monkeypatch.setattr(adapter, "_control", lambda *args: '[{"State":{"ExitCode":0}}]')
    monkeypatch.setattr(sandbox_module, "_startup_receipt", startup)
    monkeypatch.setattr(sandbox_module, "_bounded_output", output)
    result = adapter._execute("c" * 64, SimpleNamespace(stdin="data"), deadline=clock.now + remaining)
    assert result.outcome == "completed"
    assert limits == [10 + min(remaining, profile.environment.limits.wall_seconds)] * 2


def test_no_attach_after_budget_exhaustion(inputs, clock, monkeypatch):
    _, _, profile = inputs
    adapter = DockerGVisorSandbox.__new__(DockerGVisorSandbox)
    adapter.environment = profile.environment
    monkeypatch.setattr(sandbox_module, "time", evaluator.time)
    monkeypatch.setattr(adapter, "_attached_process", lambda _: pytest.fail("late attach"))
    result = adapter._execute("c" * 64, SimpleNamespace(stdin="data"), deadline=clock.now)
    assert result.outcome == "timeout"
    assert not result.outputs_observed


@pytest.mark.parametrize("late", [False, True])
def test_startup_cannot_send_candidate_input_after_expiry_or_bad_marker(inputs, clock, monkeypatch, late):
    _, _, profile = inputs
    adapter = DockerGVisorSandbox.__new__(DockerGVisorSandbox)
    adapter.environment = profile.environment
    adapter.image_id = "sha256:" + "f" * 64
    monkeypatch.setattr(sandbox_module, "time", evaluator.time)

    @contextmanager
    def attached(_):
        yield object()

    def startup(process, deadline):
        if late:
            clock.now = deadline
            return sandbox_module.START_MARKER
        return b"unexpected"

    monkeypatch.setattr(adapter, "_attached_process", attached)
    monkeypatch.setattr(sandbox_module, "_startup_receipt", startup)
    monkeypatch.setattr(sandbox_module, "_bounded_output", lambda *a, **kw: pytest.fail("input sent"))
    result = adapter._execute("a" * 64, SimpleNamespace(stdin="data"), deadline=clock.now + 1)
    retained = adapter._retained_result("a" * 64, result, True)
    assert retained.outcome == ("timeout" if late else "invalid")
    # Both outcomes must survive the public check schema without a synthetic success.
    check = next(check for check in profile.checks if check.command is not None)
    reader = SimpleNamespace(execute=lambda target, command: retained)
    observed = evaluator._observe_check(check, inputs[1], None, reader, True, None, clock.now + 1)
    assert observed.outcome == retained.outcome
    assert retained.diagnostic == (None if late else "sandbox_invalid")


def test_create_control_obeys_remaining_budget_and_never_launches_at_zero(tmp_path, clock, monkeypatch):
    adapter = DockerGVisorSandbox.__new__(DockerGVisorSandbox)
    adapter.docker_path = tmp_path / "synthetic"
    monkeypatch.setattr(sandbox_module, "time", evaluator.time)
    durations = []

    def observe(argv, **options):
        durations.append(options["timeout"])
        return SimpleNamespace(status="completed", returncode=0, stdout=b"fake")

    monkeypatch.setattr(sandbox_module.bounded_process, "run_bounded", observe)
    for remaining in (0.25, 20):
        assert adapter._control("create", deadline=clock.now + remaining) == "fake"
    with pytest.raises(sandbox_module.BudgetExpiredBeforeLaunch):
        adapter._control("create", deadline=clock.now)
    assert durations == [0.25, 15]


def test_budget_end_before_create_cannot_be_mistaken_for_a_completed_check(inputs, clock):
    _, _, profile = inputs

    class NotLaunched(FixtureSandbox):
        def execute_before(self, target, command, *, deadline):
            clock.now = deadline
            raise sandbox_module.BudgetExpiredBeforeLaunch()

    sandbox = NotLaunched(profile.environment)
    with pytest.raises(TimeoutError):
        run(inputs, sandbox)
    assert not sandbox.calls
