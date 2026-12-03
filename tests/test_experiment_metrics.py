import pytest

from long_haul.experiments.harness import false_consensus, paired_synergy


def test_oracle_is_paired_before_averaging_and_cost_is_charged():
    keys = [("task-a", "1"), ("task-b", "1")]
    crew = dict.fromkeys(keys, 1.0)
    a = dict(zip(keys, [1.0, 0.0], strict=True))
    b = dict(zip(keys, [0.0, 1.0], strict=True))
    assert paired_synergy(crew, a, b, dict.fromkeys(keys, 0.0)) == 0.0
    assert paired_synergy(crew, a, b, dict.fromkeys(keys, 0.2)) == pytest.approx(-0.2)


def test_pairing_rejects_missing_and_mismatched_identities():
    row = {("task", "1"): 1.0}
    with pytest.raises(ValueError):
        paired_synergy({}, {}, {}, {})
    with pytest.raises(ValueError):
        paired_synergy(row, row, {("other", "1"): 1.0}, row)
    with pytest.raises(ValueError):
        paired_synergy(row, row, row, {("task", "1"): -1.0})


@pytest.mark.parametrize(("judgments", "outcome", "expected"), [
    (["a", "a"], "a", False),
    (["a", "a"], "b", True),
    (["a", "b"], "a", False),
    (["a", "a"], None, None),
    (["a", None], "a", None),
    (["a"], "a", None),
])
def test_false_consensus_needs_agreement_and_external_outcome(judgments, outcome, expected):
    assert false_consensus(judgments, outcome) is expected


def test_replay_marks_unmeasured_values_unknown():
    from types import SimpleNamespace

    from long_haul.experiments.harness import Scenario, replay

    result = replay(Scenario("fixture", "expected"), lambda _: SimpleNamespace(plan_id="expected"))
    assert result.provenance == "synthetic_fixture"
    assert result.task_success is True
    assert result.latency_ms is None and result.token_use is None
    assert result.false_consensus is None and result.coordination_overhead is None
