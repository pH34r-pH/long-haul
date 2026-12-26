"""After evaluation, count verified submissions without disclosing the inputs."""
import json
from dataclasses import replace

import pytest
from repository_evaluator_fixture import PROGRAM, contract
from test_repository_attempt import PUBLIC_ONLY
from test_repository_paired_accounting import (
    ASSIGNMENTS,
    KEYS,
    ROSTER_PIN,
    make_row,
    make_work,
)

from long_haul.experiments.repository_accounting import (
    AttemptEvidence,
    account_repository_attempts,
    roster_fingerprint,
    summarize_repository_verification,
)
from long_haul.work.repository_models import content_digest


def summarize(work, evaluator, observations, assignments=ASSIGNMENTS):
    return summarize_repository_verification(
        work, evaluator, assignments, observations, expected_roster_fingerprint=ROSTER_PIN,
    )


@pytest.fixture
def attempts(monkeypatch):
    _, work, evaluator = make_work(monkeypatch)
    rows = [make_row(work, evaluator, key, program, 0.25, coordination_cost=0.1 if key[2] == "E" else None)
            for key, program in zip(KEYS, (PROGRAM, PUBLIC_ONLY, PROGRAM, PUBLIC_ONLY, PROGRAM, PROGRAM), strict=True)]
    return work, evaluator, rows


def test_same_submission_and_all_assignments_have_different_denominators(attempts):
    work, evaluator, rows = attempts
    rows[3] = make_row(work, evaluator, KEYS[3], PROGRAM, 1, evidence_kind="no_packet")
    rows[4] = AttemptEvidence(ASSIGNMENTS[4].attempt_id, None, None, None, None, None)
    rows[5] = make_row(work, evaluator, KEYS[5], PROGRAM, 1, evidence_kind="timeout", coordination_cost=0)
    data = summarize(work, evaluator, reversed(rows), iter(ASSIGNMENTS))
    assert data["public_configured"] and data["sealed_configured"]
    assert not data["paired_value_available"]
    a, b, e = (data["arms"][arm] for arm in "ABE")
    assert [item["assigned"] for item in (a, b, e)] == [2, 2, 2]
    assert [item["settled"] for item in (a, b, e)] == [2, 1, 2]
    assert a["outcomes"] == {"accepted": 1, "incomplete": 1}
    assert b["outcomes"] == {"rejected": 1, "missing": 1}
    assert e["outcomes"] == {"accepted": 1, "invalid": 1}
    for arm in (a, b, e):
        assert arm["public_passed"] == arm["comparable"] == 1
    assert a["paired"] == e["paired"] == [{"public": "pass", "sealed": "pass", "accepted": 1, "rejected": 0}]
    assert b["paired"] == [{"public": "pass", "sealed": "fail", "accepted": 0, "rejected": 1}]


def test_unpriced_work_retains_verdicts_and_failure_is_not_a_failed_check(attempts):
    work, evaluator, rows = attempts
    complete = summarize(work, evaluator, rows)
    assert complete["paired_value_available"]
    crew = complete["arms"]["E"]
    assert crew["paired"] == [{"public": "pass", "sealed": "pass", "accepted": 2, "rejected": 0}]
    rows[2] = replace(rows[2], coordination_cost=None)
    unpriced = summarize(work, evaluator, rows)
    assert not unpriced["paired_value_available"] and unpriced["arms"] == complete["arms"]
    first = rows[0]
    failed = first.result.model_copy(update={"terminal": "provider_failure", "candidate": None,
                                             "candidate_disposition": "none"})
    rows[0] = AttemptEvidence(first.attempt_id, failed, None, failed.fingerprint, None, 0.25)
    a = summarize(work, evaluator, rows)["arms"]["A"]
    assert a["outcomes"] == {"failed": 1, "rejected": 1}
    assert a["assigned"] == 2 and a["comparable"] == a["settled"] == 1


def test_control_only_summary_withholds_identifiers_and_preserves_accounting(attempts):
    work, evaluator, rows = attempts
    original = account_repository_attempts(
        work, evaluator, ASSIGNMENTS, rows, expected_roster_fingerprint=ROSTER_PIN,
    ).report()
    assert original["scope"] == "single-repository-task-accounting-v1"
    assert "paired" not in original["arms"]["E"] and "assignments" in original
    summary = summarize(work, evaluator, rows)
    assert set(summary) == {"scope", "public_configured", "sealed_configured", "paired_value_available", "arms"}
    assert set(summary["arms"]) == set("ABE")
    assert all(set(a) == {"assigned", "settled", "outcomes", "public_passed", "comparable", "paired"}
               for a in summary["arms"].values())
    encoded = json.dumps(summary, allow_nan=False, sort_keys=True)
    for secret in (ROSTER_PIN, evaluator.fingerprint, work.contract_id, "program.py", "sha256:", "predicate_id",
                   "stdout", "stderr", "[-5, 2]", *(row.attempt_id for row in rows)):
        assert secret not in encoded
    assert summarize(work, evaluator, reversed(rows)) == summary


def test_rebound_packet_wrong_pin_or_relabelled_assignment_cannot_supply_counts(attempts):
    work, evaluator, rows = attempts
    other = rows[1]
    for altered in (replace(rows[0], packet=other.packet, packet_pin=other.packet_pin),
                    replace(rows[0], packet_pin="bad"), replace(rows[0], result_pin="bad")):
        with pytest.raises(ValueError):
            summarize(work, evaluator, [altered, *rows[1:]])
    with pytest.raises(ValueError):
        summarize(work, evaluator, rows, reversed(ASSIGNMENTS))
    with pytest.raises(ValueError):
        summarize(work, evaluator, rows[:-1])


def test_invalid_packet_with_all_passing_checks_cannot_supply_a_pair(attempts):
    work, evaluator, rows = attempts
    original = rows[0]
    invalid = original.packet.model_copy(update={"validity": "invalid", "invalid_reasons": ("untrusted run",)})
    rows[0] = replace(original, packet=invalid, packet_pin=invalid.fingerprint)
    data = summarize(work, evaluator, rows)
    assert not data["paired_value_available"]
    arm = data["arms"]["A"]
    assert arm["outcomes"] == {"rejected": 1, "invalid": 1}
    assert arm["assigned"] == arm["settled"] == 2
    assert arm["public_passed"] == arm["comparable"] == 1
    assert arm["paired"] == [{"public": "pass", "sealed": "fail", "accepted": 0, "rejected": 1}]


def test_unobserved_arms_do_not_imply_settlement_or_disagreement(attempts):
    work, evaluator, _ = attempts
    rows = [AttemptEvidence(a.attempt_id, None, None, None, None, None) for a in ASSIGNMENTS]
    data = summarize(work, evaluator, rows)
    assert not data["paired_value_available"]
    for counts in data["arms"].values():
        assert counts == {"assigned": 2, "settled": 0, "outcomes": {"missing": 2},
                          "public_passed": 0, "comparable": 0, "paired": []}


def modified_profile(monkeypatch, transform):
    source, _, original = make_work(monkeypatch)
    profile_data = original.model_dump(mode="json")
    profile_data["checks"] = transform(profile_data["checks"])
    evaluator = type(original).model_validate(profile_data)
    work = contract(None, source.commit, evaluator)
    observations = [make_row(work, evaluator, key, PROGRAM, 0.0,
                             coordination_cost=0.0 if key[2] == "E" else None)
                    for key in KEYS[:3]]
    result = summarize_repository_verification(
        work, evaluator, ASSIGNMENTS[:3], observations,
        expected_roster_fingerprint=roster_fingerprint(ASSIGNMENTS[:3]),
    )
    return result["arms"]["A"], observations[0].packet


def test_rejected_by_inspection_still_records_public_and_sealed_pass(monkeypatch):
    def mismatched_inspection(checks):
        inspection = next(c for c in checks if c["kind"] == "artifact")
        inspection["artifact_digest"] = content_digest(b"different synthetic inspection")
        return checks

    arm, packet = modified_profile(monkeypatch, mismatched_inspection)
    assert packet.validity == "valid"
    assert [c.outcome for c in packet.checks] == ["pass", "pass", "pass", "fail"]
    assert arm["assigned"] == arm["settled"] == 1
    assert arm["outcomes"] == {"rejected": 1}
    assert arm["public_passed"] == arm["comparable"] == 1
    assert arm["paired"] == [{"public": "pass", "sealed": "pass", "accepted": 0, "rejected": 1}]


@pytest.mark.parametrize("excluded", ["PUBLIC", "SEALED"])
def test_absent_command_class_is_not_a_comparable_pair(monkeypatch, excluded):
    arm, packet = modified_profile(monkeypatch, lambda checks: [
        check for check in checks if check["requirement"]["classification"] != excluded
    ])
    assert packet.validity == "valid"
    assert all(c.classification != excluded for c in packet.checks)
    assert arm["assigned"] == arm["settled"] == 1
    assert arm["public_passed"] == (None if excluded == "PUBLIC" else 1)
    assert arm["outcomes"] == {"accepted": 1}
    assert arm["comparable"] == 0 and arm["paired"] == []


def test_any_failed_public_predicate_makes_public_result_fail(monkeypatch):
    def extra_public(checks):
        public = next(c for c in checks if c["requirement"]["classification"] == "PUBLIC")
        extra = {**public, "requirement": {**public["requirement"], "predicate_id": "public-second"},
                 "command": {**public["command"], "expected_stdout_digest": content_digest(b"4\n")}}
        return [public, extra, *checks[1:]]

    arm, packet = modified_profile(monkeypatch, extra_public)
    assert packet.validity == "valid"
    assert [c.outcome for c in packet.checks if c.classification == "PUBLIC"] == ["pass", "fail"]
    assert arm["assigned"] == arm["settled"] == arm["comparable"] == 1
    assert arm["outcomes"] == {"rejected": 1} and arm["public_passed"] == 0
    assert arm["paired"] == [{"public": "fail", "sealed": "pass", "accepted": 0, "rejected": 1}]
