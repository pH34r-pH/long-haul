import pytest

from long_haul.work import (
    AcceptancePredicate,
    EvaluationRunner,
    EvaluatorIdentity,
    EvidenceState,
    PredicateKind,
    WorkBudget,
    WorkContract,
    WorkDisposition,
    evaluate_packet,
    reopen_regressions,
)


class ReadOnlyTarget:
    def __init__(self, fingerprint="abc", outcomes=None):
        self._fingerprint = fingerprint
        self.outcomes = outcomes or {}

    @property
    def fingerprint(self):
        return self._fingerprint

    def inspect(self, path):
        if path == "missing":
            raise FileNotFoundError(path)
        return "present"

    def run_check(self, command):
        return self.outcomes.get(tuple(command), (EvidenceState.UNKNOWN, "not run"))


def contract():
    return WorkContract(
        contract_id="wc-1",
        mission_id="mission-1",
        objective="bounded repair",
        allowed_paths=["src"],
        budget=WorkBudget(wall_seconds=60),
        success_predicates=[
            AcceptancePredicate(
                predicate_id="tests",
                kind=PredicateKind.TEST,
                description="tests pass",
                command=["pytest"],
            )
        ],
    )


def evaluator():
    return EvaluatorIdentity(evaluator_id="qa-fixture", version="1", runtime="pytest-fixture")


def test_runner_exposes_no_mutation_interface():
    target = ReadOnlyTarget()
    assert not hasattr(target, "write")
    assert not hasattr(target, "edit")
    runner = EvaluationRunner(target, evaluator())
    assert not hasattr(runner.target, "write")


def test_pass_fail_and_unknown_are_external_evidence():
    for state, expected in [
        (EvidenceState.PASS, WorkDisposition.ACCEPTED),
        (EvidenceState.FAIL, WorkDisposition.REJECTED),
        (EvidenceState.UNKNOWN, WorkDisposition.INCOMPLETE),
    ]:
        runner = EvaluationRunner(ReadOnlyTarget(outcomes={("pytest",): (state, state.value)}), evaluator())
        packet, result = runner.evaluate(contract(), "attempt-1", f"packet-{state.value}", "commit:abc")
        assert packet.candidate.fingerprint == "abc"
        assert packet.attempt_id == "attempt-1"
        assert result.disposition is expected


def test_changed_candidate_invalidates_evidence():
    runner = EvaluationRunner(ReadOnlyTarget(outcomes={("pytest",): (EvidenceState.PASS, "ok")}), evaluator())
    packet, _ = runner.evaluate(contract(), "attempt-1", "packet-1", "commit:abc")
    result = evaluate_packet(contract(), packet, candidate_fingerprint="def")
    assert result.disposition is WorkDisposition.INCOMPLETE
    assert "stale evidence" in result.reasons[0]


def test_regression_reopens_previously_verified_predicate():
    passed, _ = EvaluationRunner(
        ReadOnlyTarget("abc", {("pytest",): (EvidenceState.PASS, "ok")}), evaluator()
    ).evaluate(contract(), "attempt-1", "packet-1", "commit:abc")
    failed, result = EvaluationRunner(
        ReadOnlyTarget("def", {("pytest",): (EvidenceState.FAIL, "regression")}), evaluator()
    ).evaluate(contract(), "attempt-2", "packet-2", "commit:def")
    reopen_regressions(passed, failed)
    assert failed.regressions == ["tests"]
    assert passed.verified == ["tests"]
    assert result.disposition is WorkDisposition.REJECTED


def test_packet_rejects_cross_contract_use():
    runner = EvaluationRunner(ReadOnlyTarget(outcomes={("pytest",): (EvidenceState.PASS, "ok")}), evaluator())
    packet, _ = runner.evaluate(contract(), "attempt-1", "packet-1", "commit:abc")
    other = contract().model_copy(update={"contract_id": "wc-2"})
    with pytest.raises(ValueError):
        evaluate_packet(other, packet, "abc")


@pytest.mark.parametrize('states', [('FAIL', 'PASS'), ('PASS', 'FAIL'), ('PASS', 'PASS')])
def test_packet_admission_rejects_duplicate_predicate_ids(states):
    from pydantic import ValidationError

    from long_haul.work.evaluator import EvidencePacket
    packet, _ = EvaluationRunner(ReadOnlyTarget(), evaluator()).evaluate(contract(), 'a', 'p', 'commit:abc')
    value = packet.model_dump()
    value['checks'] = [{'predicate_id': 'tests', 'state': state} for state in states]
    with pytest.raises(ValidationError, match='unique within an attempt'):
        EvidencePacket.model_validate(value)


@pytest.mark.parametrize('fingerprint', ['abc', 'changed'])
def test_packet_evaluation_guards_duplicate_checks_after_mutation(fingerprint):
    packet, _ = EvaluationRunner(ReadOnlyTarget(), evaluator()).evaluate(contract(), 'a', 'p', 'commit:abc')
    packet.checks.append(packet.checks[0])
    with pytest.raises(ValueError, match='unique within an attempt'):
        evaluate_packet(contract(), packet, fingerprint)


def passing_packet(work):
    target = ReadOnlyTarget(outcomes={("pytest",): (EvidenceState.PASS, "ok")})
    packet, result = EvaluationRunner(target, evaluator()).evaluate(work, "attempt", "packet", "commit:abc")
    assert result.disposition is WorkDisposition.ACCEPTED
    return packet


def replay(work, packet, **overrides):
    expected = {"expected_attempt_id": "attempt", "expected_evaluator": evaluator()}
    return evaluate_packet(work, packet, "abc", **(expected | overrides))


def test_changed_command_is_not_a_pass_under_the_same_predicate_id():
    work = contract()
    packet = passing_packet(work)
    work.success_predicates[0].command.append("tests/integration")
    assert evaluate_packet(work, packet, "abc").disposition is WorkDisposition.INCOMPLETE
    assert "contract" in replay(work, packet).reasons[0]
    assert packet.checks[0].command == ["pytest"]


@pytest.mark.parametrize("change", ["artifact", "scope", "failure", "budget", "objective"])
def test_same_candidate_under_changed_policy_needs_fresh_evidence(change):
    from long_haul.work import FailureKind, FailurePredicate

    work = contract()
    work.success_predicates.append(AcceptancePredicate(
        predicate_id="report", kind=PredicateKind.ARTIFACT, description="report exists", artifact_path="old",
    ))
    packet = passing_packet(work)
    if change == "artifact":
        work.success_predicates[-1].artifact_path = "missing"
    elif change == "scope":
        work.forbidden_paths.append("src/private")
    elif change == "failure":
        work.failure_predicates.append(FailurePredicate(kind=FailureKind.TIMEOUT, limit=5))
    elif change == "budget":
        work.budget.wall_seconds = 20
    else:
        work.objective = "another objective"
    assert replay(work, packet).disposition is WorkDisposition.INCOMPLETE


def test_acceptance_requires_independent_context_and_bound_evidence():
    import json

    from long_haul.work import EvidencePacket, EvidencePacketV2, read_evidence_packet

    work = contract()
    packet = passing_packet(work)
    restored = read_evidence_packet(json.loads(packet.model_dump_json()))
    assert isinstance(restored, EvidencePacketV2)
    assert replay(work, restored).disposition is WorkDisposition.ACCEPTED
    assert evaluate_packet(work, restored, "abc").disposition is WorkDisposition.INCOMPLETE
    assert replay(work, restored, expected_attempt_id="new").disposition is WorkDisposition.INCOMPLETE
    other = evaluator().model_copy(update={"version": "2"})
    assert replay(work, restored, expected_evaluator=other).disposition is WorkDisposition.INCOMPLETE
    original = packet.model_dump(exclude={"contract_fingerprint", "final_fingerprint"})
    original["schema_version"] = 1
    historical = read_evidence_packet(original)
    assert type(historical) is EvidencePacket
    assert historical.model_dump() == original
    assert replay(work, historical).disposition is WorkDisposition.INCOMPLETE
    restored.checks[0].command = ["true"]
    assert replay(work, restored).disposition is WorkDisposition.INCOMPLETE


def test_candidate_drift_during_execution_cannot_certify_either_snapshot():
    class MovingTarget(ReadOnlyTarget):
        def run_check(self, command):
            self._fingerprint = "def"
            command.append("ignored")
            return EvidenceState.PASS, "ok"

    work = contract()
    packet, result = EvaluationRunner(MovingTarget(), evaluator()).evaluate(work, "attempt", "packet", "ref")
    assert result.disposition is WorkDisposition.INCOMPLETE
    assert work.success_predicates[0].command == ["pytest"]
    assert packet.checks[0].command == ["pytest"]
    assert replay(work, packet).disposition is WorkDisposition.INCOMPLETE
    assert evaluate_packet(work, packet, "def", expected_attempt_id="attempt",
                           expected_evaluator=evaluator()).disposition is WorkDisposition.INCOMPLETE
