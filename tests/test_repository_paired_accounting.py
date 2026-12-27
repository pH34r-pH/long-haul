"""Synthetic accounting labels only. These do not implement #64 arm treatments."""
import json
from dataclasses import replace
from functools import partial

import pytest
import repository_evaluator_fixture as fixture
from repository_evaluator_fixture import PROGRAM, README, contract, profile, reference
from test_repository_attempt import PUBLIC_ONLY, ArithmeticFixture, _scripted_harness

from long_haul.experiments.repository_accounting import (
    Assignment,
    AttemptEvidence,
    roster_fingerprint,
)
from long_haul.experiments.repository_accounting import (
    account_repository_attempts as account,
)
from long_haul.work import WorkSession
from long_haul.work.contracts import work_contract_fingerprint
from long_haul.work.harness import HarnessCleanup, HarnessResult, harness_attempt
from long_haul.work.repository_candidate import CandidateSnapshot
from long_haul.work.repository_evaluation_models import (
    CandidateFile,
    FrozenRepositoryCandidate,
)
from long_haul.work.repository_evaluator import RepositoryEvaluationRunner
from long_haul.work.repository_models import (
    DigestReference,
    RepositoryIdentity,
    content_digest,
)
from long_haul.work.repository_sandbox import SandboxResult

ARMS = ("A", "B", "E")
KEYS = tuple(("arithmetic", rep, arm) for rep in ("1", "2") for arm in ARMS)
ASSIGNMENTS = tuple(Assignment(key[1], key[2], ":".join(key)) for key in KEYS)
ROSTER_PIN = roster_fingerprint(ASSIGNMENTS)
account_repository_attempts = partial(account, expected_roster_fingerprint=ROSTER_PIN)


class TimeoutFixture(ArithmeticFixture):
    def execute(self, target, command):
        return SandboxResult("timeout")


def make_work(monkeypatch):
    source = RepositoryIdentity(repository_id="fixture/repository", visibility="public", data_class="public",
                                commit="a" * 40, tree="b" * 40)
    monkeypatch.setattr(fixture, "git_repository_identity", lambda *args, **kwargs: source)
    evaluator = profile(ArithmeticFixture.identity)
    return source, contract(None, source.commit, evaluator), evaluator


def make_row(work, evaluator, key, program, cost, *, evidence_kind="normal", coordination_cost=None):
    source = work.repository_work.source
    session = WorkSession(contract_id=work.contract_id, crew_id="fixture", session_id=":".join(key))
    template, _ = _scripted_harness(work, session)
    attempt = harness_attempt(work, session, template.harness, ":".join(key))
    contents = {"program.py": program, "README.md": README}
    candidate = FrozenRepositoryCandidate(
        base=source, source=source.model_copy(update={"commit": "c" * 40, "tree": "d" * 40}),
        files=tuple(CandidateFile(path=k, digest=content_digest(v), size_bytes=len(v)) for k, v in contents.items()),
        contract_fingerprint=work_contract_fingerprint(work), changed_paths=("program.py",),
    )
    result = HarnessResult(
        attempt=attempt, terminal="settled", event_count=0, trace=reference("empty-trace", b""),
        cleanup=HarnessCleanup(attempt_id=attempt.attempt_id, session_id=session.session_id, boundary="fixture",
                               process_tree_stopped=True, evidence=reference("cleanup")),
        candidate=DigestReference(reference="artifact:frozen-worker-candidate", digest=candidate.fingerprint),
        candidate_disposition="frozen",
    )
    if evidence_kind == "no_packet":
        return AttemptEvidence(attempt.attempt_id, result, None, result.fingerprint, None, cost, coordination_cost)
    sandbox = (TimeoutFixture if evidence_kind == "timeout" else ArithmeticFixture)(evaluator.environment)
    evidence, _ = RepositoryEvaluationRunner(sandbox).evaluate(
        work, CandidateSnapshot(candidate, contents), evaluator, attempt_id=attempt.attempt_id,
        packet_id="packet:" + ":".join(key),
    )
    return AttemptEvidence(attempt.attempt_id, result, evidence, result.fingerprint, evidence.fingerprint,
                           cost, coordination_cost)


@pytest.fixture
def paired(monkeypatch):
    _, work, evaluator = make_work(monkeypatch)
    observations = [
        make_row(work, evaluator, KEYS[0], PROGRAM, 1.5),
        make_row(work, evaluator, KEYS[1], PUBLIC_ONLY, 0.25),
        make_row(work, evaluator, KEYS[2], PROGRAM, 0.5, evidence_kind="timeout", coordination_cost=0.1),
        make_row(work, evaluator, KEYS[3], PROGRAM, 1.5, evidence_kind="no_packet"),
        AttemptEvidence(ASSIGNMENTS[4].attempt_id, None, None, None, None, None),
        make_row(work, evaluator, KEYS[5], PROGRAM, None, coordination_cost=None),
    ]
    return work, evaluator, observations


def test_accounting_preserves_evidence_and_unknowns(paired):
    work, evaluator, observations = paired
    report = account_repository_attempts(work, evaluator, ASSIGNMENTS, observations)
    assert [row.attempt_id for row in report.rows] == [a.attempt_id for a in ASSIGNMENTS]
    assert [row.state for row in report.rows] == ["accepted", "rejected", "invalid", "incomplete", "missing", "accepted"]
    assert report.rows[0].terminal == "settled"
    assert report.rows[0].result_pin == observations[0].result_pin
    assert report.rows[0].packet_pin == observations[0].packet_pin
    assert report.rows[4].terminal is None and report.rows[4].result_pin is None
    assert report.rows[2].cost == 0.5 and report.rows[2].coordination_cost == 0.1
    a, b, e = (report.arm(arm) for arm in ARMS)
    assert a.assigned == 2 and a.states == {"accepted": 1, "incomplete": 1}
    assert a.observed_cost == 3.0 and a.unknown_costs == 0 and a.cost == 3.0 and a.net_value is None
    assert b.states == {"rejected": 1, "missing": 1} and b.cost is None and b.net_value is None
    assert e.states == {"invalid": 1, "accepted": 1} and e.cost is None and e.net_value is None
    assert report.paired_net_value is None


def test_complete_paired_value_uses_task_means_not_per_replicate_oracle(paired):
    work, evaluator, _ = paired
    programs = (PROGRAM, PUBLIC_ONLY, PROGRAM, PUBLIC_ONLY, PROGRAM, PROGRAM)
    observations = [make_row(work, evaluator, key, program, 0.0,
                             coordination_cost=0.1 if key[2] == "E" else None)
                    for key, program in zip(KEYS, programs, strict=True)]
    report = account_repository_attempts(work, evaluator, ASSIGNMENTS, observations)
    assert report.arm("A").net_value == 1.0
    assert report.arm("B").net_value == 1.0
    assert report.arm("E").coordination_cost == pytest.approx(0.2)
    assert report.arm("E").net_value == pytest.approx(1.8)
    # max(mean(A), mean(B)) is .5; mean(max(A, B)) would be 1.
    assert report.paired_net_value == pytest.approx(0.4)
    priced = [replace(row, cost=0.2 if key[2] == "E" else 0.1,
                      coordination_cost=0.9 if key[2] == "E" else None)
              for key, row in zip(KEYS, observations, strict=True)]
    charged = account_repository_attempts(work, evaluator, ASSIGNMENTS, priced)
    assert charged.report()["arms"]["E"]["net_value_sum"] == pytest.approx(-0.2)
    assert charged.report()["paired_net_value_mean"] == pytest.approx(-0.5)
    observations[2] = replace(observations[2], coordination_cost=None)
    report = account_repository_attempts(work, evaluator, ASSIGNMENTS, observations)
    assert report.arm("E").net_value is None and report.paired_net_value is None


def test_complete_negative_net_value_is_preserved(paired):
    work, evaluator, observations = paired
    observations[3] = make_row(work, evaluator, KEYS[3], PUBLIC_ONLY, 1.5)
    assert account_repository_attempts(work, evaluator, ASSIGNMENTS, observations).arm("A").net_value == -2.0


def test_roster_and_evidence_identity_mismatches_are_rejected(paired):
    work, evaluator, observations = paired
    bad_rosters = (ASSIGNMENTS[:-1], ASSIGNMENTS + (ASSIGNMENTS[0],),
                   (replace(ASSIGNMENTS[0], arm="B"), *ASSIGNMENTS[1:]))
    for roster in bad_rosters:
        with pytest.raises(ValueError):
            account_repository_attempts(work, evaluator, roster, observations)
    for evidence in (observations[:-1], observations + [observations[0]],
                     [replace(observations[0], attempt_id=ASSIGNMENTS[1].attempt_id), *observations[1:]],
                     [replace(observations[0], result_pin="bad"), *observations[1:]],
                     [replace(observations[0], packet_pin="bad"), *observations[1:]],
                     [replace(observations[0], packet=observations[1].packet,
                              packet_pin=observations[1].packet_pin), *observations[1:]]):
        with pytest.raises(ValueError):
            account_repository_attempts(work, evaluator, ASSIGNMENTS, evidence)


@pytest.mark.parametrize("cost", [-1, float("nan"), float("inf"), True, "unknown", 10**400])
def test_invalid_costs_are_rejected(paired, cost):
    work, evaluator, observations = paired
    for changes in ({"cost": cost}, {"coordination_cost": cost}):
        with pytest.raises(ValueError):
            changed = [replace(observations[2], **changes), *observations[:2], *observations[3:]]
            account_repository_attempts(work, evaluator, ASSIGNMENTS, changed)


def test_contract_evaluator_and_baseline_coordination_must_match(paired):
    work, evaluator, observations = paired
    altered = work.model_copy(deep=True)
    altered.objective = "Different task"
    other = evaluator.model_copy(update={"evaluator_version": "different"})
    for contract_arg, profile_arg, evidence in (
        (altered, evaluator, observations), (work, other, observations),
        (work, evaluator, [replace(observations[0], coordination_cost=0.0), *observations[1:]]),
    ):
        with pytest.raises(ValueError):
            account_repository_attempts(contract_arg, profile_arg, ASSIGNMENTS, evidence)


def test_failed_attempt_and_unknown_cost_remain_visible(paired):
    work, evaluator, observations = paired
    original = observations[0]
    failed = original.result.model_copy(update={"terminal": "provider_failure", "candidate": None,
                                                "candidate_disposition": "none"})
    observations[0] = AttemptEvidence(original.attempt_id, failed, None, failed.fingerprint, None, None)
    report = account_repository_attempts(work, evaluator, ASSIGNMENTS, observations)
    assert report.rows[0].state == "failed" and report.rows[0].terminal == "provider_failure"
    assert report.arm("A").unknown_costs == 1
    assert report.arm("A").cost is None and report.arm("A").net_value is None
    assert report.paired_net_value is None


def test_missing_attempt_can_still_be_costed_and_reported_in_plan_order(paired):
    work, evaluator, observations = paired
    observations[4] = replace(observations[4], cost=0.75)
    report = account_repository_attempts(work, evaluator, ASSIGNMENTS, reversed(observations))
    received = json.loads(json.dumps(report.report(), allow_nan=False))
    assert received["roster_fingerprint"] == ROSTER_PIN
    assert received["contract_fingerprint"] == work_contract_fingerprint(work)
    assert received["evaluator_fingerprint"] == evaluator.fingerprint
    assert [r["attempt_id"] for r in received["assignments"]] == [a.attempt_id for a in ASSIGNMENTS]
    assert received["arms"]["B"]["execution_cost"] == 1
    assert received["arms"]["B"]["net_value_sum"] is None
    crew = received["arms"]["E"]
    assert crew["observed_execution_cost"] == 0.5 and crew["unknown_execution_costs"] == 1
    assert crew["observed_coordination_cost"] == 0.1 and crew["coordination_cost"] is None
    assert received["paired_net_value_mean"] is None


def test_aggregate_cost_overflow_is_not_a_value(paired):
    work, evaluator, observations = paired
    for index in (0, 3):
        observations[index] = replace(observations[index], cost=1e308)
    with pytest.raises(ValueError, match="overflow"):
        account_repository_attempts(work, evaluator, ASSIGNMENTS, observations)


def test_assignment_plan_cannot_be_relabelled_after_observation(paired):
    work, evaluator, observations = paired
    a, b, *rest = ASSIGNMENTS
    swapped = (replace(a, arm="B"), replace(b, arm="A"), *rest)
    assert roster_fingerprint(swapped) != ROSTER_PIN
    with pytest.raises(ValueError, match="retained plan"):
        account_repository_attempts(work, evaluator, swapped, observations)
    with pytest.raises(ValueError):
        roster_fingerprint(())
    with pytest.raises(ValueError):
        roster_fingerprint(tuple(replace(item, replicate=" ") for item in ASSIGNMENTS[:3]))


def test_orphaned_evidence_and_attempt_substitution_fail_closed(paired):
    work, evaluator, observations = paired
    first, second, _, incomplete, missing, _ = observations
    for index, changed in (
        (4, replace(missing, result_pin=first.result_pin)),
        (4, replace(missing, packet=first.packet, packet_pin=first.packet_pin)),
        (3, replace(incomplete, packet_pin=first.packet_pin)),
        (0, replace(first, result=second.result, result_pin=second.result_pin)),
    ):
        rows = observations.copy()
        rows[index] = changed
        with pytest.raises(ValueError):
            account_repository_attempts(work, evaluator, ASSIGNMENTS, rows)


def test_untyped_returns_are_not_evidence(paired):
    work, evaluator, observations = paired
    first, *rest = observations
    for changed in (replace(first, result={}), replace(first, packet={})):
        with pytest.raises(TypeError):
            account_repository_attempts(work, evaluator, ASSIGNMENTS, [changed, *rest])
