"""Independent cases for build/work-checkpoints/tests.md (WC-001..WC-013).

The cases state the specified behavior of the event-derived work checkpoint: how
authoritative events reduce to a checkpoint, how the checkpoint renders to a bounded
digest, and how a resumed session keeps the work identity.
"""
import copy

import pytest
from pydantic import ValidationError

from long_haul.events import Event
from long_haul.work import (
    WorkCheckpoint,
    WorkSession,
    materialize_checkpoint,
    render_digest,
    resume_session,
)
from long_haul.work.checkpoints import ArtifactState, CheckpointFact, TaskDigest

SUMMARY = {
    "manifest": {"reference": "artifact:context-1", "digest": "sha256:" + "a" * 64},
    "source_fingerprint": "sha256:" + "b" * 64,
    "omissions": 2,
    "truncated_items": 1,
}


def event(kind, contract="wc-1", **payload):
    body = dict(payload)
    if contract is not None:
        body["contract_id"] = contract
    return Event(event_type=kind, payload=body)


def build(*events):
    return materialize_checkpoint("wc-1", list(events))


def test_wc_006_overlapping_failure_ids_are_independent():
    records = [
        event("work_failure", failure_id="job:io", detail="one"),
        event("work_failure", failure_id="job: io", detail="two"),
        event("work_failure", failure_id="job", detail="three"),
        event("work_failure", failure_id="job:io", detail="four"),
    ]
    assert build(*records).unresolved_failures == ["job: io: two", "job: three", "job:io: four"]
    records.append(event("work_failure_resolved", failure_id="job"))
    assert build(*records).unresolved_failures == ["job: io: two", "job:io: four"]


def test_wc_001_models_start_empty_and_refuse_blank_identities():
    empty = WorkCheckpoint(contract_id="wc-1")
    assert empty.schema_version == 1
    assert (empty.facts, empty.active_constraints, empty.completed_subgoals) == ([], [], [])
    assert (empty.remaining_subgoals, empty.unresolved_failures) == ([], [])
    assert (empty.artifact, empty.through_event_id, empty.repository_context) == (None, None, None)
    with pytest.raises(ValidationError):
        WorkCheckpoint(contract_id="")
    with pytest.raises(ValidationError):
        WorkCheckpoint(contract_id="wc-1", schema_version=2)
    with pytest.raises(ValidationError):
        CheckpointFact(text="", source_event_id="e1")
    with pytest.raises(ValidationError):
        CheckpointFact(text="fact", source_event_id="")
    with pytest.raises(ValidationError):
        ArtifactState(fingerprint="", source_event_id="e1")
    assert ArtifactState(fingerprint="f", source_event_id="e1").description == ""
    first, second = WorkSession(contract_id="wc-1"), WorkSession(contract_id="wc-1")
    assert first.session_id and first.session_id != second.session_id
    assert (first.crew_id, first.execution_plan_id, first.resumed_from_session_id, first.checkpoint_through_event_id) == (
        None, None, None, None)


def test_wc_002_only_this_contracts_events_count_and_the_last_one_is_the_cursor():
    assert build().through_event_id is None
    mine = event("work_fact", text="kept")
    foreign = event("work_fact", contract="wc-2", text="foreign")
    anonymous = event("work_fact", contract=None, text="anonymous")
    assert build(foreign, anonymous).facts == []
    assert build(foreign, anonymous).through_event_id is None
    checkpoint = build(foreign, mine, anonymous, foreign)
    assert [fact.text for fact in checkpoint.facts] == ["kept"]
    assert checkpoint.through_event_id == mine.id
    quiet = event("work_evidence", detail="no effect on state")
    checkpoint = build(mine, quiet)
    assert checkpoint.through_event_id == quiet.id
    assert [fact.text for fact in checkpoint.facts] == ["kept"]
    assert checkpoint.artifact is None and checkpoint.unresolved_failures == []


def test_wc_003_facts_are_trimmed_unique_and_keep_their_first_source():
    first = event("work_fact", text="  pytest uses the venv  ")
    repeat = event("work_fact", text="pytest uses the venv")
    other = event("work_fact", text="second fact")
    blank = event("work_fact", text="   ")
    missing = event("work_fact")
    checkpoint = build(first, repeat, blank, missing, other)
    assert [(fact.text, fact.source_event_id) for fact in checkpoint.facts] == [
        ("pytest uses the venv", first.id), ("second fact", other.id)]
    assert checkpoint.through_event_id == other.id
    assert build(event("work_fact", text=7)).facts[0].text == "7"


def test_wc_004_constraints_are_trimmed_unique_and_ordered():
    checkpoint = build(
        event("work_constraint", text=" no credentials "), event("work_constraint", text="stay in repo"),
        event("work_constraint", text="no credentials"), event("work_constraint", text=""), event("work_constraint"))
    assert checkpoint.active_constraints == ["no credentials", "stay in repo"]


def test_wc_005_subgoals_only_move_toward_completed():
    checkpoint = build(
        event("work_subgoal", text="find bug", state="remaining"), event("work_subgoal", text="fix bug", state="remaining"),
        event("work_subgoal", text="find bug", state="remaining"), event("work_subgoal", text="find bug", state="completed"),
        event("work_subgoal", text="find bug", state="completed"), event("work_subgoal", text="find bug", state="remaining"),
        event("work_subgoal", text="write test", state="completed"), event("work_subgoal", text="write test", state="remaining"))
    assert checkpoint.remaining_subgoals == ["fix bug"]
    assert checkpoint.completed_subgoals == ["find bug", "write test"]
    ignored = build(event("work_subgoal", text="x", state="abandoned"), event("work_subgoal", text="y"),
                    event("work_subgoal", text="  ", state="completed"), event("work_subgoal", state="remaining"))
    assert (ignored.remaining_subgoals, ignored.completed_subgoals) == ([], [])
    trimmed = build(event("work_subgoal", text=" a ", state="remaining"), event("work_subgoal", text="a", state="completed"))
    assert (trimmed.remaining_subgoals, trimmed.completed_subgoals) == ([], ["a"])


def test_wc_006_failures_are_replaced_by_id_and_cleared_by_resolution():
    anonymous = event("work_failure")
    assert build(anonymous).unresolved_failures == [f"{anonymous.id}: {anonymous.id}"]
    detail_less = build(event("work_failure", failure_id="f9"))
    assert detail_less.unresolved_failures == ["f9: f9"]
    checkpoint = build(
        event("work_failure", failure_id="f1", detail="  first  "), event("work_failure", failure_id="f2", detail="other"),
        event("work_failure", failure_id="f1", detail="worse"))
    assert checkpoint.unresolved_failures == ["f2: other", "f1: worse"]
    cleared = build(
        event("work_failure", failure_id="f1", detail="a"), event("work_failure", failure_id="f2", detail="b"),
        event("work_failure_resolved", failure_id="f1"), event("work_failure_resolved", failure_id="nope"),
        event("work_failure_resolved"))
    assert cleared.unresolved_failures == ["f2: b"]
    again = build(event("work_failure", failure_id="f1", detail="a"), event("work_failure_resolved", failure_id="f1"),
                  event("work_failure", failure_id="f1", detail="back"))
    assert again.unresolved_failures == ["f1: back"]
    assert build(event("work_failure", failure_id="f1", detail=" x ")).unresolved_failures == ["f1: x"]


def test_wc_007_the_latest_verified_artifact_with_a_fingerprint_wins():
    first = event("work_artifact_verified", fingerprint=" abc ", description="  first  ")
    second = event("work_artifact_verified", fingerprint="def", description="second")
    blank = event("work_artifact_verified", fingerprint="  ", description="ignored")
    no_description = event("work_artifact_verified", fingerprint="ghi")
    checkpoint = build(first)
    assert (checkpoint.artifact.fingerprint, checkpoint.artifact.description) == ("abc", "  first  ")
    assert checkpoint.artifact.source_event_id == first.id
    checkpoint = build(first, second, blank)
    assert (checkpoint.artifact.fingerprint, checkpoint.artifact.source_event_id) == ("def", second.id)
    assert checkpoint.through_event_id == blank.id
    assert build(no_description).artifact.description == ""
    assert build(blank).artifact is None


def test_wc_008_the_latest_repository_context_is_kept_and_a_bad_one_stops_the_rebuild():
    other = dict(SUMMARY, omissions=5)
    checkpoint = build(event("work_repository_context", repository_context=SUMMARY),
                       event("work_repository_context", repository_context=other))
    assert checkpoint.repository_context.omissions == 5
    assert checkpoint.repository_context.manifest.reference == "artifact:context-1"
    for bad in ({"omissions": 1}, dict(SUMMARY, omissions=-1), dict(SUMMARY, source_fingerprint="nope")):
        with pytest.raises(ValidationError):
            build(event("work_repository_context", repository_context=bad))
    with pytest.raises(KeyError):
        build(event("work_repository_context"))


def test_wc_009_materialization_is_deterministic_and_leaves_events_alone():
    events = [event("work_fact", text="a"), event("work_subgoal", text="s", state="remaining"),
              event("work_failure", failure_id="f1", detail="d"), event("work_artifact_verified", fingerprint="x")]
    snapshot = copy.deepcopy([item.model_dump() for item in events])
    first = materialize_checkpoint("wc-1", events)
    second = materialize_checkpoint("wc-1", list(events))
    assert first == second
    assert [item.model_dump() for item in events] == snapshot
    assert materialize_checkpoint("wc-1", events[:2]).through_event_id == events[1].id
    assert materialize_checkpoint("wc-1", events[:2]).unresolved_failures == []


def test_wc_010_digest_lists_sections_in_priority_order_newest_item_first():
    checkpoint = build(
        event("work_fact", text="fact one"), event("work_fact", text="fact two"),
        event("work_subgoal", text="done one", state="completed"), event("work_subgoal", text="done two", state="completed"),
        event("work_subgoal", text="todo", state="remaining"), event("work_failure", failure_id="f1", detail="broken"),
        event("work_repository_context", repository_context=SUMMARY), event("work_constraint", text="c1"),
        event("work_constraint", text="c2"), event("work_artifact_verified", fingerprint="abc", description="passes"))
    digest = render_digest(checkpoint)
    assert digest.text.split("\n") == [
        "Work contract: wc-1",
        "Verified artifact:", "- abc — passes",
        "Active constraints:", "- c2", "- c1",
        "Repository context:", f"- {SUMMARY['manifest']['digest']}; omissions=2; truncated items=1",
        "Unresolved failures:", "- f1: broken",
        "Remaining subgoals:", "- todo",
        "Completed subgoals:", "- done two", "- done one",
        "Facts:", "- fact two", "- fact one"]
    assert (digest.truncated, digest.omitted_items, digest.max_chars, digest.contract_id) == (False, 0, 4000, "wc-1")
    assert render_digest(build()).text == "Work contract: wc-1"
    bare = render_digest(build(event("work_artifact_verified", fingerprint="abc")))
    assert bare.text.split("\n")[2] == "- abc"
    dash = render_digest(build(event("work_artifact_verified", fingerprint="abc", description="x —")))
    assert dash.text.split("\n")[2] == "- abc — x"


def test_wc_011_digest_is_hard_bounded_by_dropping_whole_items():
    checkpoint = build(*[event("work_fact", text=f"item {index} " + "x" * 30) for index in range(10)])
    full = render_digest(checkpoint, max_chars=10_000)
    assert not full.truncated and len(full.text) > 300
    for limit in (60, 100, 180, 300):
        digest = render_digest(checkpoint, max_chars=limit)
        assert len(digest.text) <= limit
        assert digest.truncated and digest.omitted_items > 0
        kept = digest.text.count("- item ")
        assert kept + digest.omitted_items == 10
        assert "item 9 " in digest.text or kept == 0
        assert all(line == "Work contract: wc-1" or line == "Facts:" or line.startswith("- item ") for line in digest.text.split("\n"))
    no_title = render_digest(checkpoint, max_chars=20)
    assert no_title.text == "Work contract: wc-1" and no_title.omitted_items == 10 and no_title.truncated
    mixed = build(event("work_fact", text="short"), event("work_fact", text="y" * 80), event("work_fact", text="tiny"))
    digest = render_digest(mixed, max_chars=60)
    assert digest.text.split("\n") == ["Work contract: wc-1", "Facts:", "- tiny", "- short"]
    assert (digest.omitted_items, digest.truncated) == (1, True)
    exact = render_digest(build(event("work_fact", text="ab")), max_chars=len("Work contract: wc-1\nFacts:\n- ab"))
    assert not exact.truncated and exact.omitted_items == 0
    under = render_digest(build(event("work_fact", text="ab")), max_chars=len("Work contract: wc-1\nFacts:\n- ab") - 1)
    assert (under.text, under.truncated, under.omitted_items) == ("Work contract: wc-1", True, 1)
    cut =render_digest(build(), max_chars=5)
    assert (cut.text, cut.truncated, cut.omitted_items) == ("Work ", False, 0)
    with pytest.raises(ValidationError):
        render_digest(build(event("work_fact", text="a")), max_chars=0)


def test_wc_012_digest_carries_the_context_manifest_and_omission_count():
    bare = render_digest(build(event("work_fact", text="a")))
    assert (bare.context_manifest, bare.context_omissions) == (None, 0)
    with_context = render_digest(build(event("work_repository_context", repository_context=SUMMARY)), max_chars=40)
    assert with_context.context_manifest.digest == SUMMARY["manifest"]["digest"]
    assert with_context.context_manifest.reference == "artifact:context-1"
    assert with_context.context_omissions == 2
    assert isinstance(with_context, TaskDigest)


def test_wc_013_resuming_keeps_the_work_identity_and_changes_the_session():
    through = event("work_fact", text="state")
    checkpoint = build(through)
    first = WorkSession(contract_id="wc-1", crew_id="ENG-01", execution_plan_id="local:kestrel", resumed_from_session_id="older",
                        checkpoint_through_event_id="earlier")
    before = first.model_copy()
    second = resume_session(first, checkpoint)
    assert second.session_id != first.session_id
    assert second.resumed_from_session_id == first.session_id
    assert (second.contract_id, second.crew_id, second.execution_plan_id) == ("wc-1", "ENG-01", "local:kestrel")
    assert second.checkpoint_through_event_id == through.id
    assert first == before
    third = resume_session(second, build())
    assert third.checkpoint_through_event_id is None and third.resumed_from_session_id == second.session_id
    with pytest.raises(ValueError, match="checkpoint contract does not match session contract"):
        resume_session(WorkSession(contract_id="wc-2"), checkpoint)
