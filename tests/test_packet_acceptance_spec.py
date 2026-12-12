"""Independent checks for build/packet-acceptance/tests.md, PA-001 through PA-005."""
from __future__ import annotations

import hashlib
import json

import pytest

from long_haul.work import (
    EvaluationRunner,
    EvaluatorIdentity,
    EvidencePacketV2,
    EvidenceState,
    WorkContract,
    WorkDisposition,
    evaluate_packet,
    evaluate_work,
    read_evidence_packet,
)
from long_haul.work.local_executor import _validate_checks

EVALUATOR = EvaluatorIdentity(evaluator_id="checker", version="fixture-1", runtime="local")
COMMAND = {"predicate_id": "run", "kind": "test", "description": "Validate", "command": ["check"]}
ARTIFACT = {"predicate_id": "report", "kind": "artifact", "description": "Report", "artifact_path": "out/a"}
REFERENCE = {"reference": "urn:checks:sealed", "digest": "sha256:" + "a" * 64}


def contract(*checks):
    return WorkContract.model_validate({
        "contract_id": "work", "mission_id": "mission", "objective": "Check café",
        "budget": {"wall_seconds": 10}, "allowed_paths": ["out"], "success_predicates": list(checks),
        "failure_predicates": [{"kind": "timeout", "limit": 10}],
    })


def fingerprint(task):
    encoded = json.dumps(task.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class Target:
    """The command always succeeds, but the report is absent."""

    fingerprint = "start"

    def __init__(self):
        self.calls = []

    def inspect(self, path):
        self.calls.append(path)
        raise FileNotFoundError(path)

    def run_check(self, command):
        self.calls.append(command)
        return EvidenceState.PASS, "ok"


def packet_for(task, state="PASS"):
    """Build the retained record independently of the producer."""
    return EvidencePacketV2.model_validate({
        "packet_id": "record", "attempt_id": "attempt", "contract_id": "work",
        "contract_fingerprint": fingerprint(task), "candidate": {"reference": "ref", "fingerprint": "start"},
        "final_fingerprint": "start", "evaluator": EVALUATOR.model_dump(),
        "checks": [{"predicate_id": p.predicate_id, "state": state, "command": p.command}
                   for p in task.success_predicates],
        "verified": [p.predicate_id for p in task.success_predicates if state == "PASS"],
        "unresolved": [p.predicate_id for p in task.success_predicates if state == "UNKNOWN"],
    })


def replay(task, packet, *, candidate="start", attempt="attempt", evaluator=EVALUATOR):
    return evaluate_packet(task, packet, candidate, expected_attempt_id=attempt,
                           expected_evaluator=evaluator).disposition


def test_pa_001_hashes_the_entire_validated_contract():
    task = contract(COMMAND)
    packet, result = EvaluationRunner(Target(), EVALUATOR).evaluate(task, "attempt", "record", "ref")
    assert packet.contract_fingerprint == fingerprint(task)
    assert result.disposition is WorkDisposition.ACCEPTED
    for change in ({"authority_scopes": ["new"]}, {"failure_predicates": []}, {"budget": {"wall_seconds": 11}},
                   {"success_predicates": [dict(COMMAND, command=["other"])]}):
        altered = WorkContract.model_validate({**task.model_dump(), **change})
        assert replay(altered, packet) is WorkDisposition.INCOMPLETE


@pytest.mark.parametrize("mixed", [dict(ARTIFACT, command=["check"]), dict(ARTIFACT, kind="test", command=["check"])])
def test_pa_002_ambiguous_actions_have_no_precedence(mixed):
    original = contract(COMMAND, mixed)
    historical = WorkContract.model_validate_json(original.model_dump_json())
    target = Target()
    with pytest.raises(ValueError, match="separate predicates"):
        EvaluationRunner(target, EVALUATOR).evaluate(historical, "attempt", "record", "ref")
    assert target.calls == []
    with pytest.raises(ValueError, match="separate predicates"):
        _validate_checks(historical, {})
    old = packet_for(historical)
    assert replay(historical, old) is WorkDisposition.INCOMPLETE
    assert evaluate_work(historical, old.predicate_evidence()).disposition is WorkDisposition.INCOMPLETE
    _, decision = EvaluationRunner(target, EVALUATOR).evaluate(contract(COMMAND, ARTIFACT), "attempt", "p", "ref")
    assert target.calls == [["check"], "out/a"]
    assert decision.disposition is WorkDisposition.REJECTED


def test_pa_003_independent_attempt_and_both_candidate_observations():
    task = contract(COMMAND)
    packet = packet_for(task)
    assert replay(task, packet, evaluator=EVALUATOR.model_copy(update={"runtime": "other"})) is WorkDisposition.INCOMPLETE
    assert replay(task, packet, attempt=None) is WorkDisposition.INCOMPLETE
    packet.final_fingerprint = "end"
    for candidate in ("start", "end"):
        assert replay(task, packet, candidate=candidate) is WorkDisposition.INCOMPLETE
    with pytest.raises(ValueError, match="different work contract"):
        replay(task.model_copy(update={"contract_id": "different"}), packet)


def test_pa_004_summary_and_referenced_evaluator_cannot_substitute_for_checks():
    task = contract(COMMAND)
    for change in ({"checks": []}, {"verified": []}, {"unresolved": ["run"]}):
        assert replay(task, packet_for(task).model_copy(update=change)) is WorkDisposition.INCOMPLETE
    packet = packet_for(task)
    packet.checks[0].predicate_id = "other"
    packet.verified = ["other"]
    assert replay(task, packet) is WorkDisposition.INCOMPLETE
    packet = packet_for(task)
    packet.checks.append(packet.checks[0])
    with pytest.raises(ValueError, match="unique"):
        replay(task, packet)
    sealed = contract(dict(COMMAND, command=[], evaluator_reference=REFERENCE))
    assert replay(sealed, packet_for(sealed)) is WorkDisposition.INCOMPLETE


def test_pa_005_legacy_readback_and_complete_decisions():
    task = contract(COMMAND)
    legacy = packet_for(task).model_dump(mode="json", exclude={"contract_fingerprint", "final_fingerprint"})
    legacy["schema_version"] = 1
    assert replay(task, read_evidence_packet(legacy)) is WorkDisposition.INCOMPLETE
    for state, expected in (("PASS", WorkDisposition.ACCEPTED), ("FAIL", WorkDisposition.REJECTED),
                            ("UNKNOWN", WorkDisposition.INCOMPLETE)):
        assert replay(task, read_evidence_packet(packet_for(task, state).model_dump(mode="json"))) is expected
