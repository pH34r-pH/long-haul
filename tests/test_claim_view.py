import json

import pytest

from long_haul.experiments.claim_view import (
    claim_events,
    evidence_demo,
    profile_evidence,
    project_claim,
)


def project(events, *, scope="evaluation", permitted=("a", "b", "c")):
    return project_claim(events, claim_id="fixture", scope=scope, permitted_sources=permitted)


def test_fresh_prefixes_and_incremental_claim_replay_agree_without_mutating_history():
    events = claim_events()
    before = [e.model_dump_json() for e in events]
    steps = evidence_demo()["steps"]
    assert [step["view"]["state"] for step in steps] == [
        "supported", "supported", "conflict", "conflict", "refuted", "unknown",
    ]
    assert len(steps[2]["view"]["support"]) == 2
    assert steps[3]["view"]["support"] == [{"source_id": "b", "event_id": "e2"}]
    assert steps[4]["view"]["refutation"] == [{"source_id": "c", "event_id": "e3"}]
    assert all(project(events[:i]) == step["view"] for i, step in enumerate(steps, start=1))
    assert [e.model_dump_json() for e in events] == before
    assert project(events, scope="training")["state"] == "unknown"
    denied = project(events[:3], permitted=("c",))
    assert denied["state"] == "refuted" and "e1" not in json.dumps(denied)


def test_retraction_cannot_cross_sources_and_revocation_is_sticky():
    events = claim_events()
    assert project(events + [events[1].model_copy(update={"id": "new"})])["state"] == "unknown"
    assert project(events[:2] * 2) == project(events[:2])
    with pytest.raises(ValueError, match="conflicting"):
        project([events[0], events[1].model_copy(update={"id": events[0].id})])
    events[3].payload["justification_id"] = "e2"
    with pytest.raises(ValueError, match="same source"):
        project(events)


def test_profile_excludes_nondeterministic_timings_from_demo():
    before = evidence_demo()
    report = profile_evidence(2)
    assert report["incremental"]["mean_round_ns"] > 0 and report["prefix-rebuild"]["peak_python_bytes"] > 0
    assert evidence_demo() == before
    with pytest.raises(ValueError):
        profile_evidence(1001)
