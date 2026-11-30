"""Regression tests for the scheduler findings.

E-SC-4 duplicate profile ids are refused.  E-SC-3 a tie is reported (and, if the operator chooses, broken by an explicit
mode preference).  E-SC-1 the documented fail-closed evidence default is unchanged, and the opt-in conservative policy is
monotone: an agreeing extra measurement never changes the choice and a disagreeing one can only lower a plan.
"""
from __future__ import annotations

import random
from datetime import UTC, datetime

import pytest

from long_haul.benchmarks import BenchmarkObservation, Workload
from long_haul.models import (
    ExecutionMode,
    InferenceProfile,
    ModelArtifact,
    Resource,
    Vessel,
)
from long_haul.runtime import ProfileValidation, RuntimeIdentity
from long_haul.scheduler import MissionRequirements, Scheduler, SelectionPolicy

RUNTIME = RuntimeIdentity(runtime_id="r", version="1", build_id="b", backends=["cpu"])
WORKLOAD = Workload(name="w", prompt_tokens=10, output_tokens=20, cold=True)
VESSEL = Vessel(id="v", name="v", class_name="station", resources=[Resource(id="g1", kind="gpu", memory_mb=100), Resource(id="g2", kind="gpu", memory_mb=100)])


def profile(profile_id: str, resource: str) -> InferenceProfile:
    return InferenceProfile(
        id=profile_id, runtime_id="r", strategy="resident", artifact=ModelArtifact(foundation="m", revision="1", quantization="Q4"),
        participating_resources=[resource], options={"layers": 1},
    )


def validation(p: InferenceProfile) -> ProfileValidation:
    return ProfileValidation(runtime=RUNTIME, profile_id=p.id, artifact_key=p.artifact.key, resources=p.participating_resources,
                             strategy="resident", options=p.options, state="SUPPORTED", rationale="fixture")


def observation(p: InferenceProfile, index: int, tps: float, mode: ExecutionMode = ExecutionMode.LOCAL) -> BenchmarkObservation:
    return BenchmarkObservation(id=f"{p.id}-{index}", profile=p, runtime=RUNTIME, resources=p.participating_resources, plan_mode=mode,
                                workload=WORKLOAD, provenance="measured", decode_tps=tps)


def scheduler(profiles, observations=(), *, evidence: str = "fail_closed", tie_break_modes=None) -> Scheduler:
    return Scheduler([VESSEL], benchmarks=list(observations), validations=[validation(p) for p in profiles], current_runtimes=[RUNTIME],
                     policy=SelectionPolicy(evidence=evidence, tie_break_modes=tie_break_modes))  # type: ignore[arg-type]


def mission(modes=frozenset({ExecutionMode.LOCAL}), workload: Workload | None = WORKLOAD) -> MissionRequirements:
    return MissionRequirements(id="m", workload=workload, evidence_not_before=datetime(2000, 1, 1, tzinfo=UTC), allow_modes=set(modes))


def pick(profiles, observations, **options) -> str:
    return scheduler(profiles, observations, **options).select(mission(), profiles).plan.plan_id


FAST, SLOW = profile("p_fast", "g1"), profile("p_slow", "g2")


# ---------------------------------------------------------------- E-SC-4
def test_two_definitions_of_one_profile_id_are_refused_in_both_orders() -> None:
    a, b = profile("same", "g1"), profile("same", "g2")
    sch = scheduler([a, b])
    for order in ([a, b], [b, a]):
        with pytest.raises(ValueError, match="duplicate profile id"):
            sch.select(mission(), order)


def test_the_same_profile_listed_twice_is_harmless() -> None:
    sch = scheduler([FAST])
    assert sch.select(mission(), [FAST, FAST.model_copy(deep=True)]).plan.plan_id == "local:p_fast"


# ---------------------------------------------------------------- E-SC-3
def test_a_tie_is_reported_on_the_winner() -> None:
    chosen = scheduler([FAST, SLOW]).select(mission(), [FAST, SLOW])  # no evidence: the two plans are indistinguishable
    assert chosen.plan.plan_id == "local:p_fast" and chosen.tied_with == ["local:p_slow"]


def test_a_unique_best_plan_reports_no_tie() -> None:
    chosen = scheduler([FAST, SLOW], [observation(FAST, 0, 100), observation(SLOW, 0, 20)]).select(mission(), [FAST, SLOW])
    assert chosen.plan.plan_id == "local:p_fast" and chosen.tied_with == []


def test_the_documented_lexical_tie_break_is_the_default() -> None:
    chosen = scheduler([FAST]).select(mission(frozenset(ExecutionMode)), [FAST])
    assert chosen.plan.plan_id.startswith("compose:") and chosen.tied_with


def test_an_explicit_mode_preference_decides_ties_before_plan_id() -> None:
    preference = (ExecutionMode.LOCAL, ExecutionMode.POOL, ExecutionMode.COMPOSE, ExecutionMode.PIPELINE)
    chosen = scheduler([FAST], tie_break_modes=preference).select(mission(frozenset(ExecutionMode)), [FAST])
    assert chosen.plan.plan_id == "local:p_fast"
    # PIPELINE never ties with the others (it ranks below them on continuity), so the reversed preference picks COMPOSE.
    reversed_pref = scheduler([FAST], tie_break_modes=preference[::-1]).select(mission(frozenset(ExecutionMode)), [FAST])
    assert reversed_pref.plan.mode is ExecutionMode.COMPOSE


def test_mode_preference_never_overrides_evidence() -> None:
    preference = (ExecutionMode.COMPOSE, ExecutionMode.LOCAL)
    sch = scheduler([FAST, SLOW], [observation(SLOW, 0, 50)], tie_break_modes=preference)
    assert sch.select(mission(), [FAST, SLOW]).plan.plan_id == "local:p_slow"


def test_a_mode_preference_must_not_repeat_a_mode() -> None:
    with pytest.raises(ValueError, match="repeat"):
        SelectionPolicy(tie_break_modes=(ExecutionMode.LOCAL, ExecutionMode.LOCAL))


# ---------------------------------------------------------------- E-SC-1
def test_by_default_distinct_repeated_observations_still_retain_uncertainty() -> None:
    """The documented invariant, pinned: it is what makes the default non-monotone (a design choice, not an accident)."""
    one = pick([FAST, SLOW], [observation(FAST, 0, 100), observation(SLOW, 0, 20)])
    two = pick([FAST, SLOW], [observation(FAST, 0, 100), observation(FAST, 1, 101), observation(SLOW, 0, 20)])
    assert one == "local:p_fast" and two == "local:p_slow"


def test_the_conservative_policy_is_monotone_for_an_agreeing_measurement() -> None:
    two = pick([FAST, SLOW], [observation(FAST, 0, 100), observation(FAST, 1, 101), observation(SLOW, 0, 20)], evidence="conservative")
    assert two == "local:p_fast"


def test_the_conservative_policy_judges_a_plan_by_its_worst_comparable_observation() -> None:
    observations = [observation(FAST, 0, 100), observation(FAST, 1, 5), observation(SLOW, 0, 20)]
    assert pick([FAST, SLOW], observations, evidence="conservative") == "local:p_slow"


def test_the_conservative_policy_never_lowers_a_plan_for_an_observation_at_or_above_its_worst() -> None:
    rng = random.Random(20261129)
    for _ in range(200):
        base = [rng.choice([10.0, 20.0, 50.0, 100.0]) for _ in range(rng.randint(1, 3))]
        rival = rng.choice([10.0, 20.0, 50.0, 100.0])
        observations = [observation(FAST, i, v) for i, v in enumerate(base)] + [observation(SLOW, 0, rival)]
        before = pick([FAST, SLOW], observations, evidence="conservative")
        extra = rng.choice([v for v in (10.0, 20.0, 50.0, 100.0, 200.0) if v >= min(base)])
        after = pick([FAST, SLOW], [*observations, observation(FAST, 9, extra)], evidence="conservative")
        assert before == after, (base, rival, extra)


def test_the_conservative_policy_agrees_with_the_default_when_there_is_one_observation() -> None:
    observations = [observation(FAST, 0, 100), observation(SLOW, 0, 20)]
    assert pick([FAST, SLOW], observations, evidence="conservative") == pick([FAST, SLOW], observations)


def test_an_unknown_evidence_policy_is_refused() -> None:
    with pytest.raises(ValueError, match="evidence must be"):
        SelectionPolicy(evidence="optimistic")  # type: ignore[arg-type]


def test_the_default_policy_is_the_documented_behaviour() -> None:
    assert Scheduler([VESSEL]).policy == SelectionPolicy(evidence="fail_closed", tie_break_modes=None)
    assert SelectionPolicy(tie_break_modes=[ExecutionMode.LOCAL]).tie_break_modes == (ExecutionMode.LOCAL,)  # type: ignore[arg-type]
