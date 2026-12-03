from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from test_scheduler_evidence import fixture

from long_haul.events import EventStore
from long_haul.models import ExecutionMode
from long_haul.runtime import ValidationState
from long_haul.scheduler import ExplorationPolicy, Scheduler
from long_haul.scheduler import select_with_exploration as select_decision


def select_with_exploration(*args, **kwargs):
    return select_decision(*args, **kwargs).decision

def setup():
    profile, runtime, validation, mission, observation, vessel = fixture()
    other = profile.model_copy(update={"id": "unmeasured"})
    other_validation = validation.model_copy(update={"profile_id": other.id})
    mission = replace(mission, allow_modes={ExecutionMode.LOCAL})
    scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation, other_validation],
                          current_runtimes=[runtime])
    return scheduler, mission, [profile, other]


def test_budget_replay_and_default_exploitation(tmp_path):
    scheduler, mission, profiles = setup()
    store = EventStore(tmp_path / "events.jsonl")
    policy = ExplorationPolicy("campaign", 5, 1, 1)
    first = select_with_exploration(scheduler, mission, profiles, store=store, policy=policy, decision_id="1")
    assert first["exploratory"] and first["selected_profile_id"] == "unmeasured"
    assert select_with_exploration(scheduler, mission, profiles, store=store, policy=policy, decision_id="1") == first
    second = select_with_exploration(scheduler, mission, profiles, store=store, policy=policy, decision_id="2")
    assert not second["exploratory"] and second["selected_profile_id"] == "p"
    assert len(store.read_replay(strict=True).events) == 2
    with pytest.raises(ValueError, match="policy changed"):
        select_with_exploration(scheduler, mission, profiles, store=store,
                                policy=ExplorationPolicy("campaign", 5, 0, 1), decision_id="3")


def test_seeded_frequency_and_ineligible_exclusion(tmp_path):
    scheduler, mission, profiles = setup()
    store = EventStore(tmp_path / "events.jsonl")
    policy = ExplorationPolicy("campaign", 23, .4, 1000)
    choices = [select_with_exploration(scheduler, mission, profiles, store=store, policy=policy,
                                       decision_id=str(n))["exploratory"] for n in range(100)]
    assert 25 <= sum(choices) <= 55
    scheduler.validations = scheduler.validations[:1]
    result = select_with_exploration(scheduler, mission, profiles, store=EventStore(tmp_path / "other"),
                                     policy=ExplorationPolicy("other", 1, 1, 1), decision_id="a")
    assert result["selected_profile_id"] == "p" and not result["exploratory"]


def test_seed_reproduces_and_zero_probability_preserves_ranking(tmp_path):
    scheduler, mission, profiles = setup()
    policy = ExplorationPolicy("same", 43, .5, 20)
    histories = []
    for name in ("first", "second"):
        store = EventStore(tmp_path / name)
        histories.append([select_with_exploration(scheduler, mission, profiles if name == "first" else list(reversed(profiles)), store=store,
                                                   policy=policy, decision_id=str(n)) for n in range(12)])
    assert histories[0] == histories[1]
    result = select_with_exploration(scheduler, mission, profiles, store=EventStore(tmp_path / "zero"),
                                     policy=ExplorationPolicy("zero", 43, 0, 20), decision_id="one")
    assert not result["exploratory"]
    assert result["selected_plan_id"] == scheduler.select(mission, profiles).plan.plan_id
    assert result["candidates"][0]["evidence"] is not None
    assert result["candidates"][1]["reasons"]


def test_reference_draws_and_unchained_store_rejected(tmp_path):
    scheduler, mission, profiles = setup()
    path = tmp_path / "unchained"
    with pytest.raises(ValueError, match="hash-chained"):
        select_with_exploration(scheduler, mission, profiles, store=EventStore(path, chain_integrity=False),
                                policy=ExplorationPolicy("c", 23, .4, 10), decision_id="1")
    assert not path.exists()
    store = EventStore(tmp_path / "chained")
    records = [select_with_exploration(scheduler, mission, profiles, store=store,
                                     policy=ExplorationPolicy("c", 23, .4, 10), decision_id=str(n))
               for n in range(3)]
    assert [r["draw_sha256"] for r in records] == [
        "9799035d9d56e5a26f389c309da827849b26b2c6da58fd4a60085e07ae715e70",
        "368d4707400eb452a69f5854ccdb2792d54b19220b99189bdd476b402c7feab5",
        "bc39c8613c2f4db4f61c7be167f3c053f8ad27dfaed929e994587475f4a3be8e",
    ]


def test_concurrent_budget_and_empty_subset(tmp_path):
    scheduler, mission, profiles = setup()
    path = tmp_path / "concurrent"
    def choose(n):
        return select_with_exploration(scheduler, mission, profiles, store=EventStore(path),
                                       policy=ExplorationPolicy("c", 1, 1, 1), decision_id=str(n))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(choose, range(8)))
    assert sum(r["exploratory"] for r in results) == 1
    assert sorted(r["ordinal"] for r in results) == list(range(8))
    result = select_with_exploration(scheduler, mission, profiles[:1], store=EventStore(tmp_path / "empty"),
                                     policy=ExplorationPolicy("c", 1, 1, 1), decision_id="x")
    assert not result["exploratory"] and result["selected_profile_id"] == "p"


def test_unsupported_is_never_explored(tmp_path):
    scheduler, mission, profiles = setup()
    scheduler.validations[1] = scheduler.validations[1].model_copy(update={"state": ValidationState.UNSUPPORTED})
    result = select_with_exploration(scheduler, mission, profiles, store=EventStore(tmp_path / "events"),
                                     policy=ExplorationPolicy("c", 1, 1, 1), decision_id="x")
    assert not result["exploratory"] and result["selected_profile_id"] == "p"
    assert any(not c["eligible"] and c["profile"]["id"] == "unmeasured" for c in result["candidates"])


def test_historical_replay_and_current_admission(tmp_path):
    from long_haul.events import materialize
    from long_haul.scheduler import replay_exploration

    scheduler, mission, profiles = setup()
    store = EventStore(tmp_path / "events")
    policy = ExplorationPolicy("c", 1, 1, 1)
    selected = select_decision(scheduler, mission, profiles, store=store, policy=policy, decision_id="one")
    assert selected.candidate.eligible and selected.candidate.plan.plan_id == selected.decision["selected_plan_id"]
    assert store.read_replay(strict=True).events[0].event_type == "decision"
    materialize(store.read_replay(strict=True).events)
    scheduler.validations.clear()
    assert replay_exploration(store, "c", "one") == selected.decision
    with pytest.raises(ValueError):
        select_decision(scheduler, mission, profiles, store=store, policy=policy, decision_id="one")


def test_unmeasured_baseline_does_not_spend_budget(tmp_path):
    scheduler, mission, profiles = setup()
    scheduler.benchmarks.clear()
    store = EventStore(tmp_path / "events")
    # A sole feasible unmeasured candidate is exploitation, not an override.
    result = select_with_exploration(scheduler, mission, profiles[:1], store=store,
                                     policy=ExplorationPolicy("c", 1, 1, 1), decision_id="one")
    assert not result["exploratory"] and result["budget_before"] == 0


def test_evidence_rejection_is_structured(tmp_path):
    scheduler, mission, profiles = setup()
    scheduler.benchmarks[0] = scheduler.benchmarks[0].model_copy(update={"error": "failed"})
    result = select_with_exploration(scheduler, mission, profiles, store=EventStore(tmp_path / "events"),
                                     policy=ExplorationPolicy("c", 1, 0, 1), decision_id="one")
    candidate = next(c for c in result["candidates"] if c["profile"]["id"] == "p")
    assert candidate["evidence_assessment"][0]["observation_id"] == "b"
    assert candidate["evidence_assessment"][0]["reason"] == "failed-observation"
    assert len(candidate["evidence_assessment"][0]["observation_sha256"]) == 64


def test_naive_cutoff_keeps_evidence_uncertain(tmp_path):
    from datetime import datetime

    scheduler, mission, profiles = setup()
    mission = replace(mission, evidence_not_before=datetime(2000, 1, 1))  # noqa: DTZ001 - test intentionally supplies naive input
    result = select_with_exploration(scheduler, mission, profiles, store=EventStore(tmp_path / "events"),
                                     policy=ExplorationPolicy("c", 1, 0, 1), decision_id="one")
    assert all(candidate["evidence"] is None for candidate in result["candidates"])
