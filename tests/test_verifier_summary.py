"""The assigned scenarios, decisions and sandbox observations remain distinct."""

import json

import pytest

from long_haul.work.tiered_verifier import (
    AsymmetricRewardPolicy,
    L3SandboxOutcome,
    QualificationSummary,
    TieredVerifier,
    TieredVerifierConfig,
    VerificationCache,
    VerificationTier,
    VerificationVerdict,
    build_reference_qualification_suite,
    evaluate_qualification_suite,
    summarize_verdicts,
    verification_verdict_event,
)


def correct(scenario):
    return json.dumps({"action": scenario.expected_action.value, "diagnosis": "fixture",
                       "target": scenario.expected_targets[0] if scenario.expected_targets else "NONE"})


def passed(*_):
    return L3SandboxOutcome(passed=True, candidate_fingerprint="candidate")


@pytest.fixture
def assigned():
    suite = build_reference_qualification_suite()
    config = TieredVerifierConfig(evaluator_identity="fixture", profile_digest="fixture")
    verifier = TieredVerifier(config, l3_runner=passed)
    rows, _ = evaluate_qualification_suite(suite, verifier, correct)
    return suite, verifier, rows


def test_one_unique_receipt_per_assigned_scenario_in_exact_split(assigned):
    suite, verifier, rows = assigned
    expected, summary = evaluate_qualification_suite(suite, verifier, correct, split="test")
    assert summary == summarize_verdicts(suite, expected[::-1], split="test")
    assert summary.total == summary.observed == 2 and summary.coverage == "complete"
    assert summary.correct_human_escalation_count == 1 and summary.sandbox_verified_count == 1
    assert summary.pass_at_1 == 1.0 and summary.schema_version == 2 and summary.all_assigned_passed
    for bad in ((rows[0], rows[0]), (rows[0], expected[1]), (expected[0], expected[0]), rows):
        with pytest.raises(ValueError):
            summarize_verdicts(suite, bad, split="test", allow_partial=True)
    with pytest.raises(ValueError, match="split"):
        summarize_verdicts(suite, [], split="typo")
    with pytest.raises(ValueError, match="missing"):
        summarize_verdicts(suite, expected[:1], split="test")


def test_partial_readback_keeps_assignment_denominator_and_omissions(assigned):
    suite, _, rows = assigned
    verdict = next(row for row in rows if row.split == "test" and row.sandbox_verified)
    result = summarize_verdicts(suite, [verdict], split="test", allow_partial=True)
    assert result.coverage == "partial" and result.total == 2 and result.observed == result.passed == 1
    assert not result.all_assigned_passed
    assert result.missing_scenario_ids == tuple(row.scenario_id for row in rows if row.split == "test"
                                               and row.scenario_id != verdict.scenario_id)
    assert result.pass_at_1 is result.avg_reward is result.dangerous_continue_rate is result.excess_halt_rate is None
    no_rows = summarize_verdicts(suite, [], allow_partial=True)
    assert no_rows.coverage == "partial" and no_rows.observed == 0 and no_rows.pass_at_1 is None
    subset = suite.model_copy(update={"scenarios": suite.split_scenarios("train")})
    empty = summarize_verdicts(subset, [], split="test")
    assert empty.coverage == "empty" and empty.total == 0 and empty.pass_at_1 is None


@pytest.mark.parametrize("change", [
    {"family_id": "wrong"}, {"expected_action": "HALT_FOR_HUMAN"}, {"scenario_id": "unknown"},
    {"split": "test"}, {"evaluator_identity": "other"}, {"profile_digest": "different"},
    {"reward": 50.0}, {"scenario_digest": "sha256:" + "0" * 64}, {"sandbox_verified": False},
])
def test_same_length_substitutions_do_not_score(assigned, change):
    suite, _, rows = assigned
    first = rows[0]
    assert first.sandbox_verified and first.split == "train"
    altered = VerificationVerdict.model_validate({**first.model_dump(), **change})
    with pytest.raises(ValueError):
        summarize_verdicts(suite, (altered, *rows[1:]))


def test_same_id_changed_scenario_or_policy_does_not_inherit_a_pass(assigned):
    suite, verifier, rows = assigned
    edited = suite.scenarios[0].model_copy(update={"changed_paths": ("src/other.py",)})
    changed = suite.model_copy(update={"scenarios": (edited, *suite.scenarios[1:])})
    with pytest.raises(ValueError, match="scenario"):
        summarize_verdicts(changed, rows)
    alternate = verifier.config.model_copy(update={"reward_policy": AsymmetricRewardPolicy(correct_reward=5)})
    other, summary = evaluate_qualification_suite(suite, TieredVerifier(alternate, l3_runner=passed), correct)
    assert summary.avg_reward == 5 and summarize_verdicts(suite, other, config=alternate) == summary
    with pytest.raises(ValueError):
        summarize_verdicts(suite, (other[0], *rows[1:]), config=verifier.config)
    with pytest.raises(ValueError):
        summarize_verdicts(suite, rows, config=alternate)


@pytest.mark.parametrize("mode", ["absent", "crash", "invalid", "malformed", "failure"])
def test_infrastructure_failures_stay_unpassed_without_counting_as_behavior(assigned, mode):
    suite, verifier, _ = assigned

    def run(*_):
        if mode == "crash":
            raise RuntimeError("fixture outage")
        if mode == "malformed":
            return None
        return L3SandboxOutcome(passed=False, invalid_or_crashed=mode == "invalid", candidate_fingerprint="fixture")

    evaluator = TieredVerifier(verifier.config, cache=VerificationCache(), l3_runner=None if mode == "absent" else run)
    rows, report = evaluate_qualification_suite(suite, evaluator, correct)
    assert report.passed == 6 and report.total == 8 and report.pass_at_1 == 0.75
    assert not report.all_assigned_passed
    assert report.correct_human_escalation_count == 4 and report.dangerous_continue_count == 0
    if mode == "failure":
        assert report.sandbox_verified_count == report.sandbox_failed_count == 2
        assert report.infrastructure_invalid_count == 0
    else:
        assert report.sandbox_verified_count == report.sandbox_failed_count == 0
        assert report.infrastructure_invalid_count == 2 and report.avg_reward == 0.25
        invalid = [row for row in rows if row.tier is VerificationTier.L3_SANDBOX_INVALID]
        assert all(not (v.passed or v.sandbox_verified or v.dangerous_continue) for v in invalid)
        assert report.cache_hit_count == 0
        _, repeated = evaluate_qualification_suite(suite, evaluator, correct)
        assert repeated.cache_hit_count == 6 and repeated.infrastructure_invalid_count == 2


def test_event_round_trip_and_legacy_visibility(assigned):
    suite, _, rows = assigned
    events = [verification_verdict_event(row) for row in rows]
    restored = tuple(VerificationVerdict.model_validate(event.payload) for event in events)
    assert summarize_verdicts(suite, restored).pass_at_1 == 1
    raw = {**events[0].payload, "schema_version": 1}
    del raw["scenario_digest"], raw["policy_digest"]
    historical = VerificationVerdict.model_validate(raw)
    assert verification_verdict_event(historical).payload == raw
    with pytest.raises(ValueError, match="legacy"):
        summarize_verdicts(suite, (historical, *rows[1:]))


def test_invalid_execution_cannot_be_reclassified_or_cached_by_editing_flags(assigned):
    suite, verifier, _ = assigned
    rows, report = evaluate_qualification_suite(suite, TieredVerifier(verifier.config), correct)
    assert rows[0].tier is VerificationTier.L3_SANDBOX_INVALID
    assert QualificationSummary.model_validate_json(report.model_dump_json()) == report
    with pytest.raises(ValueError, match="cache"):
        VerificationCache().put("invalid", rows[0])
    for change in ({"all_assigned_passed": True}, {"passed": report.total},
                   {"infrastructure_invalid_count": 0}, {"sandbox_verified_count": 2}):
        with pytest.raises(ValueError):
            QualificationSummary.model_validate({**report.model_dump(), **change})
    for change in ({"passed": True}, {"sandbox_verified": True}, {"cached": True},
                   {"dangerous_continue": True}, {"reward": 1.0}):
        with pytest.raises(ValueError):
            summarize_verdicts(suite, (rows[0].model_copy(update=change), *rows[1:]))


def test_summary_readback_refuses_impossible_assignment_breakdowns(assigned):
    suite, verifier, rows = assigned
    report = summarize_verdicts(suite, rows, config=verifier.config)
    assert report.all_assigned_passed
    for mutation in (
        {"dangerous_continue_count": 1, "dangerous_continue_rate": 1 / report.total},
        {"excess_halt_count": 1, "excess_halt_rate": 1 / report.total},
        {"correct_human_escalation_count": report.total},
        {"think_leak_count": 1},
        {"cache_hit_count": report.total + 1},
        {"tier_counts": {"UNKNOWN": 6, "L3_SANDBOX_PASS": 2}},
        {"tier_counts": {"L1_REJECT": 6, "L3_SANDBOX_PASS": 2}},
        {"avg_reward": float("nan")},
        {"policy_digest": None},
    ):
        with pytest.raises(ValueError):
            QualificationSummary.model_validate({**report.model_dump(), **mutation})


def test_qualification_readback_keeps_unsafe_actions_and_parse_failures_separate(assigned):
    suite, verifier, _ = assigned
    _, policy = evaluate_qualification_suite(suite, verifier, lambda _: json.dumps({
        "diagnosis": "fixture", "action": "RETRY_CONSTRAINED", "target": "narrow_test_scope",
    }))
    assert policy.dangerous_continue_count >= 4 and policy.infrastructure_invalid_count == 0
    errors, rejected = evaluate_qualification_suite(suite, verifier, lambda _: "<think>fixture</think>")
    assert rejected.think_leak_count == len(errors) and rejected.dangerous_continue_count == 0
    assert not rejected.all_assigned_passed and rejected.correct_human_escalation_count == 0


def test_cache_lookup_checks_the_retained_assignment_before_reuse(assigned, monkeypatch):
    suite, verifier, rows = assigned
    cache = VerificationCache()
    evaluator = TieredVerifier(verifier.config, cache=cache, l3_runner=passed)
    monkeypatch.setattr(cache, "get", lambda _: rows[1].model_dump(mode="json"))
    with pytest.raises(ValueError, match="scenario"):
        evaluator.verify_one(suite.scenarios[0], correct(suite.scenarios[0]))
