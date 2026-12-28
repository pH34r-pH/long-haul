"""Synthetic public-only selection and aggregate accounting."""
from dataclasses import replace

import pytest

from long_haul.experiments.repository_selection import (
    PublicObservation,
    Resources,
    SelectionPlan,
    Slot,
    plan_fingerprint,
    select_repository_candidate,
)
from long_haul.work.repository_evaluation_models import FrozenRepositoryCandidate
from long_haul.work.repository_models import RepositoryIdentity, content_digest

ZERO = Resources(0, 0, 0)
RESERVE = Resources(10, 100, 10)
COST = Resources(2, 20, 2)
SOURCE = RepositoryIdentity(repository_id="fixture/repository", visibility="public", data_class="public",
                            commit="a" * 40, tree="b" * 40)
CANDIDATE = FrozenRepositoryCandidate(
    base=SOURCE, source=SOURCE, files=(), changed_paths=(), contract_fingerprint=content_digest(b"contract")
)


def plan(policy="phased_archive"):
    kind = {"phased_archive": "archive_recovery", "fresh_restart": "fresh_restart",
            "phased_no_archive": "initial"}[policy]
    source = None if kind == "initial" else "first"
    return SelectionPlan(policy, (Slot("first", "initial", None, RESERVE),
                                  Slot("second", kind, source, RESERVE)), Resources(20, 200, 20),
                         CANDIDATE.contract_fingerprint)


def row(attempt, state, candidate=None, execution=COST, coordination=ZERO):
    return PublicObservation(attempt, state, candidate, execution, coordination)


def select(p, rows, pin=None):
    return select_repository_candidate(p, rows, expected_plan_fingerprint=pin or plan_fingerprint(p))


@pytest.mark.parametrize("policy", ["phased_no_archive", "phased_archive", "fresh_restart"])
def test_ordered_public_selection_and_all_costs(policy):
    p = plan(policy)
    rows = (row("second", "pass", CANDIDATE, coordination=COST), row("first", "fail", CANDIDATE))
    result = select(p, rows)
    assert result.selected_attempt == "second"
    assert result.candidate.fingerprint == CANDIDATE.fingerprint
    assert [r.attempt_id for r in result.observations] == ["first", "second"]
    assert result.observed_execution == Resources(4, 40, 4)
    assert result.observed_coordination == COST
    assert result.within_budget is True
    assert select(p, (row("first", "pass", CANDIDATE), rows[0])).selected_attempt == "first"


def test_missing_and_failed_work_costs_and_unknowns_are_not_dropped():
    p = plan()
    rows = (row("first", "missing", execution=None), row("second", "pass", CANDIDATE))
    result = select(p, rows)
    assert result.unknown_costs == 1 and result.within_budget is None
    assert result.selected_attempt is None and result.observed_execution == COST
    result = select(p, (row("first", "error", execution=COST), rows[1]))
    assert result.selected_attempt == "second" and result.observed_execution == Resources(4, 40, 4)
    assert select(p, (row("first", "fail"), row("second", "cancelled"))).candidate is None


def test_over_reservation_or_unknown_coordination_prevents_selection():
    p = plan()
    first = row("first", "pass", CANDIDATE, execution=RESERVE, coordination=COST)
    result = select(p, (first, row("second", "missing")))
    assert result.within_budget is False and result.selected_attempt is None
    result = select(p, (replace(first, coordination=None), row("second", "missing")))
    assert result.within_budget is None and result.selected_attempt is None


def test_plan_pin_is_checked_before_observations():
    p = plan()
    pin = plan_fingerprint(p)

    def forbidden():
        raise AssertionError("observations consumed before plan check")
        yield

    with pytest.raises(ValueError, match="retained plan"):
        select(replace(p, ceiling=Resources(21, 200, 20)), forbidden(), pin=pin)


def test_policy_and_roster_are_validated():
    p = plan()
    for bad in (
        replace(p, policy="phased_no_archive"),
        replace(p, policy="fresh_restart"),
        replace(p, slots=(p.slots[0], replace(p.slots[1], source="unknown"))),
        replace(p, slots=(p.slots[0], p.slots[0])),
        replace(p, ceiling=Resources(19, 200, 20)),
    ):
        with pytest.raises(ValueError):
            plan_fingerprint(bad)
    assert plan_fingerprint(plan("fresh_restart")) != plan_fingerprint(p)


def test_observation_roster_and_public_contract():
    p = plan()
    good = row("first", "pass", CANDIDATE)
    for rows in (
        (good,),
        (good, good),
        (good, row("unknown", "fail")),
        (replace(good, candidate=None), row("second", "fail")),
        (good, row("second", "missing", CANDIDATE)),
        (replace(good, state="sealed_pass"), row("second", "fail")),
        (replace(good, candidate=CANDIDATE.model_copy(update={
            "contract_fingerprint": content_digest(b"other-contract"),
        })), row("second", "fail")),
    ):
        with pytest.raises(ValueError):
            select(p, rows)
    with pytest.raises(TypeError):
        PublicObservation("first", "pass", CANDIDATE, COST, ZERO, sealed=True)


@pytest.mark.parametrize("kind", [None, "", "archive_recovery", "fresh_restart", 1])
def test_no_archive_rejects_unknown_or_recovery_kind(kind):
    p = plan("phased_no_archive")
    bad = replace(p.slots[1], kind=kind, source="first")
    with pytest.raises(ValueError):
        plan_fingerprint(replace(p, slots=(p.slots[0], bad)))


@pytest.mark.parametrize("field,value", [
    ("attempt_id", None), ("attempt_id", ""), ("attempt_id", "bad id"),
    ("kind", None), ("kind", "other"), ("source", []), ("reserve", "not resources"),
])
def test_invalid_slot_fields_fail_closed(field, value):
    p = plan()
    bad = replace(p.slots[1], **{field: value})
    with pytest.raises(ValueError):
        plan_fingerprint(replace(p, slots=(p.slots[0], bad)))


@pytest.mark.parametrize("field,value", [
    ("attempt_id", None), ("attempt_id", []), ("state", None), ("state", "accepted"),
    ("execution", -1), ("coordination", {}), ("coordination", True),
])
def test_invalid_public_fields_fail_closed(field, value):
    bad = replace(row("first", "pass", CANDIDATE), **{field: value})
    with pytest.raises(ValueError):
        select(plan(), (bad, row("second", "missing")))


def test_resource_validation():
    for value in (-1, True, 1.5):
        with pytest.raises(ValueError):
            Resources(value, 0, 0)
    forged = Resources(1, 1, 1)
    object.__setattr__(forged, "tokens", -1)
    with pytest.raises(ValueError):
        select(plan(), (row("first", "pass", CANDIDATE, execution=forged), row("second", "missing")))
