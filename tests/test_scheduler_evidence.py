import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from long_haul.benchmarks import BenchmarkObservation
from long_haul.benchmarks.store import BenchmarkStore, Workload
from long_haul.models import (
    Capacity,
    ExecutionMode,
    InferenceProfile,
    ModelArtifact,
    Resource,
    Vessel,
)
from long_haul.runtime import ProfileValidation, RuntimeIdentity, ValidationState
from long_haul.scheduler import MissionRequirements, Scheduler


def fixture():
    profile = InferenceProfile(id='p', runtime_id='r', strategy='resident', artifact=ModelArtifact(foundation='m', revision='1', quantization='Q4'), participating_resources=['gpu'], options={'layers': 1})
    runtime = RuntimeIdentity(runtime_id='r', version='1', build_id='b', backends=['cpu'])
    # This historical fixture exercises the exact compatibility projection.
    validation = ProfileValidation(runtime=runtime, profile_id='p', artifact_key=profile.artifact.key, resources=['gpu'], strategy='resident', options=profile.options, state='SUPPORTED', rationale='fixture', timestamp=datetime(2019, 1, 1, tzinfo=UTC))
    workload = Workload(name='w', prompt_tokens=10, output_tokens=20, cold=True)
    mission = MissionRequirements(id='m', workload=workload, evidence_not_before=datetime(2000, 1, 1, tzinfo=UTC))
    observation = BenchmarkObservation(id='b', profile=profile, runtime=runtime, resources=['gpu'], plan_mode=ExecutionMode.LOCAL, workload=workload, provenance='measured', decode_tps=20)
    vessel = Vessel(id='v', name='v', class_name='station', resources=[Resource(id='gpu', kind='gpu', memory_mb=100)])
    return profile, runtime, validation, mission, observation, vessel


def test_scheduler_binds_explicit_crew_without_changing_evidence_selection():
    profile, runtime, validation, mission, observation, vessel = fixture()
    scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation], current_runtimes=[runtime])
    crew_mission = MissionRequirements(id=mission.id, workload=mission.workload,
                                       evidence_not_before=mission.evidence_not_before, crew=("A", "B"))
    selected = scheduler.select(crew_mission, [profile])
    assert selected.plan.crew == ["A", "B"]
    assert selected.evidence == observation
    stripped = selected.plan.model_copy(update={"crew": []})
    assert not scheduler.evaluate(crew_mission, stripped, profile).eligible
    assert scheduler.select(mission, [profile]).plan.crew == []


@pytest.mark.parametrize("ambiguous", ["vessel", "resource", "blank-vessel", "blank-resource"])
def test_inventory_is_rejected_independently_of_order(ambiguous):
    _, runtime, validation, _, observation, vessel = fixture()
    small = Vessel(id="other", name="other", class_name="station",
                   resources=[Resource(id="other-gpu", kind="gpu", memory_mb=10)])
    if ambiguous == "vessel":
        small.id = vessel.id
    elif ambiguous == "resource":
        small.resources[0].id = "gpu"
    elif ambiguous == "blank-vessel":
        small.id = "  "
    else:
        small.resources[0].id = ""
    for hosts in ([vessel, small], [small, vessel], [vessel, vessel]):
        with pytest.raises(ValueError, match="inventory"):
            Scheduler(hosts, benchmarks=[observation], validations=[validation], current_runtimes=[runtime])


@pytest.mark.parametrize("replacement", [
    {"inference_profile_id": "other"}, {"crew": ["B", "A"]}, {"crew": []},
    {"resources": ["gpu", "gpu"]}, {"vessels": ["v", "v"]},
])
def test_public_evaluation_refuses_substitutions_without_reusing_evidence(replacement):
    profile, runtime, validation, mission, observation, vessel = fixture()
    scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation], current_runtimes=[runtime])
    mission = replace(mission, crew=("A", "B"))
    original = scheduler.select(mission, [profile]).plan
    assert scheduler.validate_placement(original, profile, crew=mission.crew)
    plan = original.model_copy(update=replacement)
    assert not scheduler.validate_placement(plan, profile, crew=mission.crew)
    candidate = scheduler.evaluate(mission, plan, profile)
    assert not candidate.eligible and candidate.evidence is None


def test_freshness_uses_one_inclusive_decision_clock_for_every_plan_and_explanation(tmp_path):
    profile, runtime, validation, mission, observation, vessel = fixture()
    boundary = datetime(2020, 1, 1, tzinfo=UTC)
    future = boundary + timedelta(microseconds=1)
    observation.timestamp = future
    validation.timestamp = boundary
    mission = replace(mission, evidence_not_before=boundary)
    kwargs = {"benchmarks": [observation], "validations": [validation], "current_runtimes": [runtime]}
    store = BenchmarkStore(tmp_path / "history.jsonl")
    store.append(observation)
    times = iter([boundary, future])
    live = Scheduler([vessel], **kwargs, clock=lambda: next(times))
    first, _ = live.candidates(mission, [profile], include_evidence_assessment=True)
    assert {item.decision_time for item in first} == {boundary}
    assert all(item.evidence is None for item in first)
    local = next(item for item in first if item.plan.mode is ExecutionMode.LOCAL)
    assert local.evidence_assessment[0]["reason"] == "stale-or-invalid-time"
    assert live.select(mission, [profile]).evidence == observation
    replay = Scheduler([vessel], **kwargs, now=boundary)
    assert replay.select(mission, [profile]).evidence is None
    assert store.query_compatible(profile, runtime, mission.workload, boundary, now=boundary) == []
    assert store.query_compatible(profile, runtime, mission.workload, future, now=future) == [observation]
    assert store.query_compatible(profile, runtime, mission.workload, future, now=future.replace(tzinfo=None)) == []


def test_scheduler_rejects_unknown_or_ambiguous_clock_settings():
    when = datetime(2020, 1, 1, tzinfo=UTC)
    with pytest.raises(TypeError, match="clock_source"):
        Scheduler([], clock_source=lambda: when)
    with pytest.raises(ValueError, match="fixed replay"):
        Scheduler([], now=when, clock=lambda: when)
    with pytest.raises(ValueError, match="timezone-aware"):
        Scheduler([], now=when.replace(tzinfo=None))
    with pytest.raises(ValueError, match="timezone-aware"):
        Scheduler([], clock=lambda: when.replace(tzinfo=None)).candidates(MissionRequirements(id="m"), [])


def test_runtime_validations_are_filtered_before_deduplication_and_conflict_detection():
    profile, runtime, validation, mission, _, vessel = fixture()
    now = datetime(2020, 1, 1, tzinfo=UTC)
    current = validation.model_copy(update={"timestamp": now})
    later = validation.model_copy(update={"timestamp": now + timedelta(microseconds=1)})
    undated = validation.model_copy(update={"timestamp": None})
    naive = validation.model_copy(update={"timestamp": now.replace(tzinfo=None)})

    def admitted(*records, when=now):
        scheduler = Scheduler([vessel], current_runtimes=[runtime], validations=records, now=when)
        return scheduler.evaluate(mission, scheduler.generate([profile])[0], profile).eligible

    assert admitted(current, current)
    assert not admitted(later, undated, naive)
    assert admitted(later, current, naive, undated)
    assert admitted(later, when=later.timestamp)
    assert not admitted(current, later, when=later.timestamp)


@pytest.mark.parametrize("changes", [
    {"requirements": [Capacity(kind="memory", amount=5, unit="MiB")]},
    {"synchronous_cross_node": True}, {"synchronous_cross_node": False}, {"schema_version": 2},
])
def test_old_validation_cannot_authorize_unbound_profile_fields(changes):
    profile, runtime, legacy, mission, _, vessel = fixture()
    altered = profile.model_copy(update=changes)

    def admitted(record, candidate):
        scheduler = Scheduler([vessel], current_runtimes=[runtime], validations=[record])
        return scheduler.evaluate(mission, scheduler.generate([candidate])[0], candidate).eligible

    assert admitted(legacy, profile)
    assert not admitted(legacy, altered)
    bound = ProfileValidation.for_profile(altered, runtime=runtime, state="SUPPORTED", rationale="fixture")
    assert admitted(bound, altered)
    assert not admitted(bound, profile)
    assert not admitted(bound.model_copy(update={"strategy": "other"}), altered)


@pytest.mark.parametrize("crew", [("A", "A"), ("A", " "), tuple(str(n) for n in range(65))])
def test_invalid_mission_crew_is_rejected(crew):
    with pytest.raises(ValueError, match="crew"):
        MissionRequirements(id="m", crew=crew)


def test_optional_33_member_mission_remains_representable():
    crew = tuple(f"crew-{n}" for n in range(33))
    assert MissionRequirements(id="m", crew=crew).crew == crew


def evaluate(observations=None, *, update_profile=None, update_runtime=None, update_mission=None, update_validation=None):
    profile, runtime, validation, mission, observation, vessel = fixture()
    if update_profile:
        profile = update_profile(profile)
    if update_runtime:
        runtime = runtime.model_copy(update=update_runtime)
    if update_mission:
        mission = MissionRequirements(id='m', **update_mission)
    if update_validation:
        validation = validation.model_copy(update=update_validation)
    scheduler = Scheduler([vessel], benchmarks=observations if observations is not None else [observation], validations=[validation], current_runtimes=[runtime])
    result = scheduler.evaluate(mission, scheduler.generate([profile])[0], profile)
    return result


@pytest.mark.parametrize('change', [{'revision': '2'}, {'quantization': 'Q8'}, {'adapters': ['a']}, {'auxiliary_artifacts': ['x']}])
def test_reused_id_cannot_certify_changed_artifact(change):
    result = evaluate(update_profile=lambda p: p.model_copy(update={'artifact': p.artifact.model_copy(update=change)}))
    assert not result.eligible
    assert result.evidence is None


@pytest.mark.parametrize('change', [{'version': '2'}, {'build_id': 'c'}, {'backends': ['gpu']}, {'version': None, 'build_id': None}])
def test_current_runtime_identity_is_required(change):
    assert not evaluate(update_runtime=change).eligible


@pytest.mark.parametrize('change', [{'strategy': 'split'}, {'options': {'layers': 2}}, {'participating_resources': ['other']}])
def test_reused_id_cannot_certify_changed_profile(change):
    assert not evaluate(update_profile=lambda p: p.model_copy(update=change)).eligible


@pytest.mark.parametrize('change', [{'runtime': None}, {'error': 'failed'}, {'provenance': 'estimated'}, {'decode_tps': float('nan')}, {'decode_tps': float('inf')}, {'decode_tps': -1}, {'resources': ['gpu', 'other']}, {'workload': Workload(name='w', cold=False)}, {'timestamp': datetime(1999, 1, 1, tzinfo=UTC)}, {'timestamp': datetime.now(UTC) + timedelta(days=1)}])
def test_incompatible_observations_retained_without_ranking_advantage(change):
    observation = fixture()[4].model_copy(update=change)
    result = evaluate([observation])
    assert result.eligible  # feasibility may still permit explicit exploration
    assert result.evidence is None


def test_absent_workload_or_cutoff_retains_uncertainty():
    for values in ({}, {'workload': fixture()[3].workload}):
        assert evaluate(update_mission=values or {'workload': None}).evidence is None


def test_distinct_repeated_observations_fail_closed_in_both_orders():
    observation = fixture()[4]
    other = observation.model_copy(update={'id': 'a', 'decode_tps': 999})
    for values in ([observation, other], [other, observation]):
        assert evaluate(values).evidence is None


def test_identical_duplicate_observations_deduplicate_deterministically():
    observation = fixture()[4]
    other = observation.model_copy(update={'id': 'a'})
    for values in ([observation, other], [other, observation]):
        assert evaluate(values).evidence.id == 'b'


def test_store_bound_query_keeps_history_and_excludes_incompatible_records(tmp_path):
    profile, runtime, _, mission, observation, _ = fixture()
    store = BenchmarkStore(tmp_path / 'history.jsonl')
    store.append(observation)
    store.append(observation.model_copy(update={'id': 'old', 'runtime': None}))
    store.append(observation.model_copy(update={'id': 'failed', 'error': 'failed'}))
    assert len(store.query('p')) == 3
    assert [b.id for b in store.query_compatible(profile, runtime, mission.workload, mission.evidence_not_before)] == ['b']


def test_nonfinite_options_rejected():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        InferenceProfile.model_validate(fixture()[0].model_dump() | {'options': {'x': float('nan')}})


def test_duplicate_profile_ids_compare_json_types_before_selection():
    profile, runtime, validation, mission, _, vessel = fixture()
    other = profile.model_copy(update={"options": {"layers": True}})
    scheduler = Scheduler([vessel], validations=[validation], current_runtimes=[runtime])
    for profiles in ([profile, other], [other, profile]):
        with pytest.raises(ValueError, match="duplicate profile id"):
            scheduler.select(mission, profiles)


def test_conflicting_current_runtimes_fail_closed_independent_of_order():
    profile, runtime, validation, mission, observation, vessel = fixture()
    changed = runtime.model_copy(update={'build_id': 'other'})
    for identities in ([runtime, changed], [changed, runtime]):
        scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation], current_runtimes=identities)
        result = scheduler.evaluate(mission, scheduler.generate([profile])[0], profile)
        assert not result.eligible
        assert result.evidence is None


def test_missing_performance_metric_is_insufficient():
    assert evaluate([fixture()[4].model_copy(update={'decode_tps': None})]).evidence is None
    assert evaluate([fixture()[4].model_copy(update={'decode_tps': 0})]).evidence is not None


@pytest.mark.parametrize('amount', [-1, float('nan'), float('inf')])
def test_mission_memory_lower_bound_is_validated(amount):
    with pytest.raises(ValueError, match='finite and nonnegative'):
        MissionRequirements(id='m', minimum_memory_mib=amount)


def test_invalid_historical_capacity_is_not_rewritten(tmp_path):
    import json

    from pydantic import ValidationError

    observation = fixture()[4].model_dump(mode='json')
    observation['profile']['requirements'] = [{'kind': 'memory', 'amount': 100, 'unit': 'TOPS'}]
    path = tmp_path / 'history.jsonl'
    original = json.dumps(observation) + '\n'
    path.write_text(original)
    with pytest.raises(ValidationError, match='incompatible capacity'):
        BenchmarkStore(path).query()
    assert path.read_text() == original


def test_repeated_memory_requirements_use_maximum_not_sum():
    profile, runtime, _, mission, _, vessel = fixture()
    for requirements in ([90, 10], [10, 90]):
        candidate_profile = profile.model_copy(update={'requirements': [Capacity(kind='memory', amount=amount, unit='MiB') for amount in requirements]})
        validation = ProfileValidation.for_profile(candidate_profile, runtime=runtime, state="SUPPORTED", rationale="fixture")
        scheduler = Scheduler([vessel], validations=[validation], current_runtimes=[runtime])
        result = scheduler.evaluate(mission, scheduler.generate([candidate_profile])[0], candidate_profile)
        assert result.eligible


def test_historical_byte_requirements_remain_byte_encoded(tmp_path):
    from long_haul.models import Capacity

    observation = fixture()[4]
    profile = observation.profile.model_copy(update={'requirements': [Capacity(kind='memory', amount=1048576, unit='bytes')]})
    store = BenchmarkStore(tmp_path / 'history.jsonl')
    store.append(observation.model_copy(update={'profile': profile}))
    original = store.path.read_bytes()
    requirement = store.query()[0].profile.requirements[0]
    assert requirement.unit == 'bytes'
    assert requirement.as_mib() == 1
    assert store.path.read_bytes() == original


def test_conflicting_validations_fail_closed_independent_of_order():
    profile, runtime, validation, mission, _, vessel = fixture()
    other = validation.model_copy(update={'state': ValidationState.UNSUPPORTED})
    for records in ([validation, other], [other, validation]):
        scheduler = Scheduler([vessel], validations=records, current_runtimes=[runtime])
        assert not scheduler.evaluate(mission, scheduler.generate([profile])[0], profile).eligible


def test_unrelated_storage_does_not_supply_unknown_memory():
    from long_haul.models import Capacity

    profile, runtime, validation, mission, _, vessel = fixture()
    profile = profile.model_copy(update={'requirements': [Capacity(kind='memory', amount=1, unit='MiB')]})
    vessel.resources = [Resource(id='gpu', kind='gpu', capacities=[Capacity(kind='storage', amount=1, unit='GiB')])]
    scheduler = Scheduler([vessel], validations=[validation], current_runtimes=[runtime])
    result = scheduler.evaluate(mission, scheduler.generate([profile])[0], profile)
    assert not result.eligible
    assert 'named resource memory capacity unknown' in result.reasons


@pytest.mark.parametrize('changed', [True, 1.0])
def test_type_changed_options_cannot_reuse_validation_or_evidence(changed, tmp_path):
    profile, runtime, validation, mission, observation, vessel = fixture()
    changed_profile = profile.model_copy(update={'options': {'layers': changed}})
    scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation], current_runtimes=[runtime])
    result = scheduler.evaluate(mission, scheduler.generate([changed_profile])[0], changed_profile)
    assert not result.eligible
    assert result.evidence is None
    store = BenchmarkStore(tmp_path / 'typed-options.jsonl')
    store.append(observation)
    assert store.query_compatible(changed_profile, runtime, mission.workload, mission.evidence_not_before) == []


def test_nested_options_object_order_is_irrelevant_but_array_order_matters(tmp_path):
    profile, runtime, validation, mission, observation, vessel = fixture()
    original = {'nested': {'a': True, 'b': 1.0}, 'ordered': [1, 2]}
    reordered = {'ordered': [1, 2], 'nested': {'b': 1.0, 'a': True}}
    profile = profile.model_copy(update={'options': original})
    validation = validation.model_copy(update={'options': original})
    observation = observation.model_copy(update={'profile': profile})
    scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation], current_runtimes=[runtime])
    equivalent = profile.model_copy(update={'options': reordered})
    result = scheduler.evaluate(mission, scheduler.generate([equivalent])[0], equivalent)
    assert result.eligible
    assert result.evidence is not None
    store = BenchmarkStore(tmp_path / 'nested-options.jsonl')
    store.append(observation)
    assert len(store.query_compatible(equivalent, runtime, mission.workload, mission.evidence_not_before)) == 1
    reversed_array = profile.model_copy(update={'options': original | {'ordered': [2, 1]}})
    result = scheduler.evaluate(mission, scheduler.generate([reversed_array])[0], reversed_array)
    assert not result.eligible
    assert result.evidence is None
    assert store.query_compatible(reversed_array, runtime, mission.workload, mission.evidence_not_before) == []


@pytest.mark.parametrize("missing", ["cold", "prompt_tokens", "output_tokens"])
@pytest.mark.parametrize("schema_version", [1, 2])
def test_unobserved_workload_stays_in_history_but_cannot_rank(tmp_path, missing, schema_version):
    profile, runtime, validation, mission, observation, vessel = fixture()
    record = observation.model_dump(mode="json")
    record["schema_version"] = schema_version
    if schema_version == 1:
        del record["workload"][missing]
    else:
        record["workload"][missing] = None
    store = BenchmarkStore(tmp_path / "benchmarks.jsonl")
    store.path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    historical, = store.query()
    assert historical.id == observation.id
    assert getattr(historical.workload, missing) is None
    scheduler = Scheduler([vessel], benchmarks=[historical], validations=[validation], current_runtimes=[runtime])
    plan = next(plan for plan in scheduler.generate([profile]) if plan.mode is ExecutionMode.LOCAL)
    for requested in (mission.workload, historical.workload):
        assert store.query_compatible(profile, runtime, requested, mission.evidence_not_before) == []
        context = replace(mission, workload=requested)
        assert scheduler.evaluate(context, plan, profile).evidence is None


def test_fully_specified_v1_history_keeps_serialized_identity_and_explicit_zero(tmp_path):
    profile, runtime, validation, mission, observation, vessel = fixture()
    observation.schema_version = 1
    observation.workload.output_tokens = 0
    observation.workload.cold = False
    record = observation.model_dump(mode="json")
    assert record["schema_version"] == 1 and "combined_tps" not in record
    original = json.dumps(record, separators=(",", ":"))
    store = BenchmarkStore(tmp_path / "benchmarks.jsonl")
    store.path.write_text(original + "\n", encoding="utf-8")
    historical, = store.query()
    assert store.query_compatible(profile, runtime, observation.workload, mission.evidence_not_before) == []
    scheduler = Scheduler([vessel], benchmarks=[historical], validations=[validation], current_runtimes=[runtime])
    plan = next(plan for plan in scheduler.generate([profile]) if plan.mode is ExecutionMode.LOCAL)
    assert scheduler.evaluate(replace(mission, workload=historical.workload), plan, profile).evidence is None
    assert historical.model_dump_json() == original
    del record["schema_version"]
    unversioned = BenchmarkObservation.model_validate_json(json.dumps(record))
    assert unversioned == historical


def test_legacy_zero_length_workload_cannot_supply_throughput(tmp_path):
    profile, runtime, validation, mission, observation, vessel = fixture()
    observation.workload = Workload(name="w", prompt_tokens=0, output_tokens=0, cold=True)
    store = BenchmarkStore(tmp_path / "zero.jsonl")
    store.append(observation)
    assert store.query() == [observation]
    context = replace(mission, workload=observation.workload)
    assert store.query_compatible(profile, runtime, context.workload, context.evidence_not_before) == []
    scheduler = Scheduler([vessel], benchmarks=[observation], validations=[validation], current_runtimes=[runtime])
    plan = next(plan for plan in scheduler.generate([profile]) if plan.mode is ExecutionMode.LOCAL)
    assert scheduler.evaluate(context, plan, profile).evidence is None


def test_unverified_placement_stays_diagnostic_after_later_profile_validation(tmp_path):
    profile, runtime, validation, mission, observation, vessel = fixture()
    unknown = observation.model_copy(update={'id': 'unknown-placement', 'schema_version': 3,
                                              'placement_evidence': 'unverified'})
    independently_observed = observation.model_copy(update={'id': 'observed', 'decode_tps': 10})
    store = BenchmarkStore(tmp_path / 'history.jsonl')
    store.append(unknown)
    store.append(independently_observed)
    assert len(store.query('p')) == 2
    assert [row.id for row in store.query_compatible(profile, runtime, mission.workload, mission.evidence_not_before)] == ['observed']
    scheduler = Scheduler([vessel], benchmarks=store.query('p'), validations=[validation], current_runtimes=[runtime])
    plan = scheduler.generate([profile])[0]
    candidate = scheduler.evaluate(mission, plan, profile, include_evidence_assessment=True)
    assert candidate.eligible and candidate.evidence.id == 'observed'
    assert {row['observation_id']: row['reason'] for row in candidate.evidence_assessment} == {
        'observed': 'comparable', 'unknown-placement': 'placement-unverified'}
    assert 'placement_evidence' not in observation.model_dump(mode='json')


def test_unverified_placement_alone_never_supplies_performance_evidence(tmp_path):
    profile, runtime, validation, mission, observation, vessel = fixture()
    unknown = observation.model_copy(update={'schema_version': 3, 'placement_evidence': 'unverified'})
    store = BenchmarkStore(tmp_path / 'history.jsonl')
    store.append(unknown)
    assert store.query('p')[0].placement_evidence == 'unverified'
    assert store.query_compatible(profile, runtime, mission.workload, mission.evidence_not_before) == []
    candidate = Scheduler([vessel], benchmarks=store.query('p'), validations=[validation],
                          current_runtimes=[runtime]).select(mission, [profile])
    assert candidate.evidence is None


def test_placement_marker_cannot_be_serialized_as_legacy_record():
    from pydantic import ValidationError
    observation = fixture()[4]
    with pytest.raises(ValidationError, match='schema version 3'):
        BenchmarkObservation.model_validate(observation.model_dump() | {'placement_evidence': 'unverified'})


def test_invalid_legacy_placement_marker_cannot_be_appended(tmp_path):
    observation = fixture()[4].model_copy(update={'placement_evidence': 'unverified'})
    with pytest.raises(ValueError, match='schema version 3'):
        BenchmarkStore(tmp_path / 'records.jsonl').append(observation)


@pytest.mark.parametrize('placement', [None, 'absent'])
def test_v3_without_explicit_placement_marker_fails_closed(placement):
    from pydantic import ValidationError
    row = fixture()[4].model_dump() | {'schema_version': 3}
    if placement == 'absent':
        row.pop('placement_evidence', None)
    else:
        row['placement_evidence'] = None
    with pytest.raises(ValidationError, match='requires unverified placement'):
        BenchmarkObservation.model_validate(row)
