"""Synthetic equal-task accounting. No real arm treatment or independence claim."""
from dataclasses import replace
from math import sqrt

import pytest
from repository_evaluator_fixture import PROGRAM, contract, reference
from test_repository_paired_accounting import ARMS, PUBLIC_ONLY, make_row, make_work

from long_haul.experiments.repository_accounting import Assignment, AttemptEvidence
from long_haul.experiments.repository_comparison import (
    RepositoryTaskPlan,
    comparison_fingerprint,
    summarize_repository_comparison,
)

PROTOCOL = reference("protocol", b"synthetic-units-and-ceilings")


def task(monkeypatch, label, repeats, *, digest_bytes=None):
    source, _, original = make_work(monkeypatch)
    unit = reference(label, label.encode() if digest_bytes is None else digest_bytes)
    evaluator = original.model_copy(update={"task": unit})
    work = contract(None, source.commit, evaluator)
    roster = tuple(
        Assignment(str(rep), arm, f"{label}:{rep}:{arm}") for rep in range(len(repeats)) for arm in ARMS
    )
    rows = [
        make_row(work, evaluator, (label, str(rep), arm), program, cost,
                 coordination_cost=coordination if arm == "E" else None)
        for rep, (programs, cost, coordination) in enumerate(repeats)
        for arm, program in zip(ARMS, programs, strict=True)
    ]
    return RepositoryTaskPlan(work, evaluator, roster), rows


GOOD = (PUBLIC_ONLY, PUBLIC_ONLY, PROGRAM)
BAD = (PROGRAM, PUBLIC_ONLY, PUBLIC_ONLY)


@pytest.fixture
def study(monkeypatch):
    first, rows = task(monkeypatch, "first", [
        ((PROGRAM, PUBLIC_ONLY, PROGRAM), 0.125, 0.125),
        ((PUBLIC_ONLY, PROGRAM, PROGRAM), 0.125, 0.125),
    ])
    second, more = task(monkeypatch, "second", [(BAD, 0.25, 0.125)])
    return (first, second), rows + more


def summarize(plans, rows, *, expected=None, protocol=PROTOCOL):
    pin = expected or comparison_fingerprint(plans, protocol=protocol)
    return summarize_repository_comparison(plans, rows, protocol=protocol, expected_comparison_fingerprint=pin)


def test_task_weight_and_control_selection_precede_uncertainty(study):
    plans, observations = study
    report = summarize(plans, reversed(observations))
    assert report == summarize(plans, observations)
    assert report["protocol_digest"] == PROTOCOL.digest
    assert report["task_count"] == report["complete_tasks"] == 2
    first, second = report["tasks"]
    assert [row["task_digest"] for row in report["tasks"]] == [p.profile.task.digest for p in plans]
    assert first["evaluator_fingerprint"] != second["evaluator_fingerprint"]
    assert len(first["assignments"]) == 6 and len(second["assignments"]) == 3
    # First task's baselines alternate winners, so its best baseline scores 1/2.
    assert first["paired_net_value_mean"] == 0.375
    assert second["paired_net_value_mean"] == -1.125
    assert report["paired_net_value_mean"] == -0.375
    assert report["task_sample_sd"] == pytest.approx(1.5 / sqrt(2))
    assert report["leave_one_task_out"] == [
        {"omitted_task": first["task_digest"], "mean": -1.125},
        {"omitted_task": second["task_digest"], "mean": 0.375},
    ]
    assert report["tasks"][1]["arms"]["E"]["coordination_cost"] == 0.125
    assert report["tasks"][0]["weights"]["crew_coordination"] == -1


def test_one_task_has_no_between_task_precision(study):
    plans, observations = study
    pin = comparison_fingerprint(iter(plans[:1]), protocol=PROTOCOL)
    report = summarize(iter(plans[:1]), iter(observations[:6]), expected=pin)
    assert report["paired_net_value_mean"] == 0.375
    assert report["task_sample_sd"] is report["leave_one_task_out"] is None


def test_three_equal_tasks_preserve_zero_spread(monkeypatch):
    work = [task(monkeypatch, name, [(GOOD, 0, 0.125)]) for name in ("a", "b", "c")]
    plans, groups = zip(*work, strict=True)
    report = summarize(plans, [obs for group in groups for obs in group])
    assert report["paired_net_value_mean"] == 0.875
    assert report["task_sample_sd"] == 0
    assert [cell["mean"] for cell in report["leave_one_task_out"]] == [0.875] * 3


@pytest.mark.parametrize("kind", ["missing", "failed", "incomplete", "execution", "coordination", "invalid"])
def test_unknown_never_drops_a_task_or_hides_expense(study, kind):
    plans, rows = study
    current = rows[-1]
    if kind == "missing":
        rows[-1] = AttemptEvidence(current.attempt_id, None, None, None, None, 0.25, 0.125)
    elif kind == "failed":
        failed = current.result.model_copy(update={
            "terminal": "provider_failure", "candidate": None, "candidate_disposition": "none",
        })
        rows[-1] = AttemptEvidence(current.attempt_id, failed, None, failed.fingerprint, None, 0.25, 0.125)
    elif kind == "incomplete":
        rows[-1] = replace(current, packet=None, packet_pin=None)
    elif kind == "invalid":
        row = plans[-1]
        rows[-1] = make_row(row.contract, row.profile, ("second", "0", "E"), PROGRAM, 0.25,
                            evidence_kind="timeout", coordination_cost=0.125)
    elif kind == "execution":
        rows[-1] = replace(current, cost=None)
    else:
        rows[-1] = replace(current, coordination_cost=None)
    report = summarize(plans, rows)
    assert report["task_count"] == 2 and report["complete_tasks"] == 1
    assert report["paired_net_value_mean"] is report["task_sample_sd"] is report["leave_one_task_out"] is None
    assert report["tasks"][0]["paired_net_value_mean"] == 0.375
    crew = report["tasks"][1]["arms"]["E"]
    assert crew["execution_cost"] == (None if kind == "execution" else 0.25)
    assert crew["coordination_cost"] == (None if kind == "coordination" else 0.125)
    assert crew["assigned"] == 1
    if kind in ("invalid", "incomplete", "missing", "failed"):
        assert crew["states"] == {kind: 1}


def test_unreviewed_plan_is_rejected_before_consuming_results(study):
    plans, _ = study
    pin = comparison_fingerprint(plans, protocol=PROTOCOL)
    first, second = plans
    reordered = replace(second, assignments=second.assignments[::-1])
    changed = second.contract.model_copy(deep=True)
    changed.budget.wall_seconds += 1
    altered = replace(second, contract=changed)

    def unseen():
        raise AssertionError("observations accessed before validating plan")
        yield

    for substituted in (plans[::-1], plans[:1], (first, reordered), (first, altered)):
        with pytest.raises(ValueError, match="retained comparison"):
            summarize(substituted, unseen(), expected=pin)
    with pytest.raises(ValueError, match="retained comparison"):
        summarize(plans, unseen(), expected=pin, protocol=reference("protocol", b"new"))


def test_empty_duplicate_relabelled_or_mismatched_tasks_are_rejected(study, monkeypatch):
    plans, _ = study
    first, second = plans
    renamed, _ = task(monkeypatch, "renamed", [(BAD, 0, 0)], digest_bytes=b"first")
    with pytest.raises(ValueError, match="at least one"):
        comparison_fingerprint([], protocol=PROTOCOL)
    for duplicate in (first, renamed):
        with pytest.raises(ValueError, match="task digest"):
            comparison_fingerprint([first, duplicate], protocol=PROTOCOL)
    with pytest.raises(ValueError, match="evaluator mismatch"):
        comparison_fingerprint([replace(first, profile=second.profile)], protocol=PROTOCOL)
    with pytest.raises(ValueError, match="attempt"):
        comparison_fingerprint([first, replace(second, assignments=first.assignments)], protocol=PROTOCOL)


def test_observations_are_complete_and_evidence_pins_still_checked(study):
    plans, rows = study
    for altered in (rows[:-1], rows + [rows[0]], [replace(rows[0], packet_pin=rows[-1].packet_pin), *rows[1:]],
                    [replace(rows[0], cost=float("inf")), *rows[1:]]):
        with pytest.raises(ValueError):
            summarize(plans, altered)


def test_late_mutation_of_the_callers_plan_does_not_change_the_readback(study):
    plans, rows = study
    expected = summarize(plans, rows)

    def changed_during_iteration():
        plans[0].contract.budget.wall_seconds += 1
        yield from rows

    assert summarize(plans, changed_during_iteration()) == expected


def test_mutating_protocol_during_observation_cannot_relabel_study(study):
    plans, rows = study
    protocol = PROTOCOL.model_copy(deep=True)

    def changed():
        object.__setattr__(protocol, "digest", "0" * 64)
        yield from rows

    assert summarize(plans, changed(), protocol=protocol) == summarize(plans, rows)


def test_nonrepresentable_between_task_spread_is_rejected(monkeypatch):
    plans, samples = zip(*[task(monkeypatch, label, [(GOOD, 0, 0)]) for label in ("x", "y")], strict=True)
    rows = [replace(row, cost=1.4e308 if (index == 0) != (arm == "E") else 0)
            for index, group in enumerate(samples) for arm, row in zip(ARMS, group, strict=True)]
    with pytest.raises(ValueError, match="spread overflow"):
        summarize(plans, rows)
