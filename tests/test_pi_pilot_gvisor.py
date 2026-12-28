"""Replay the five retained CPU choices through actual Pi, then evaluate independently."""
import json
import os
import subprocess
from pathlib import Path
from time import monotonic_ns

import pytest
from historical_guard_fixture import BASE_COMMIT, GUARD
from pi_worker_fixture import worker_setup
from repository_evaluator_fixture import environment, evaluator_recovery_root
from repository_pilot import ROSTER, RULES, actions, digest, read_proposals, task
from test_pi_gvisor import _resume_after_edit

from long_haul.experiments.repository_accounting import (
    AttemptEvidence,
    summarize_repository_verification,
)
from long_haul.experiments.repository_comparison import (
    RepositoryTaskPlan,
    comparison_fingerprint,
    summarize_repository_comparison,
)
from long_haul.work.harness import semantic_trace_bytes, verify_semantic_trace
from long_haul.work.repository_evaluation_models import RepositoryEvidencePacketV1
from long_haul.work.repository_evaluator import RepositoryEvaluationRunner
from long_haul.work.repository_models import DigestReference, content_digest
from long_haul.work.repository_sandbox import DockerGVisorSandbox

RETURNS = "sha256:9a187f3b87a4ca3f9f8bbb3a3414e10c5aed09952d9c5ed59c96594449e17725"
PLAN = "sha256:40a793806d7ca69373b31876faa845c21bf2a120982ff60fe583ecc601d30373"
UNIT = RULES["seconds_per_acceptance"] * 10**9


def read_fixture():
    data = json.loads((Path(__file__).parent / "fixtures/wheel-pilot-returns.json").read_bytes())
    source = subprocess.check_output(["git", "show", BASE_COMMIT + ":" + GUARD], timeout=10)
    decision = read_proposals(source, data, RETURNS)
    assert data["plan"] == PLAN
    return source, data["calls"], decision


def prepare(tmp_path, source, calls):
    """Bind all inputs and select all three edits before evaluating any candidate."""
    prepared = []
    for slot, index in zip(ROSTER, (0, 1, 4), strict=True):
        workdir = tmp_path / slot.arm
        workdir.mkdir()
        selected = actions(source, calls[index]["choice"])
        initial = slot.attempt_id + "-initial" if slot.arm == "B" else slot.attempt_id
        worker, request, profile = worker_setup(
            workdir, selected, seconds=RULES["worker_seconds"], select_base=True,
            task=task, attempt_id=initial,
        )
        assert request.base.contents[GUARD] == source
        prepared.append((slot, workdir, worker, request, profile))
    return prepared


def _retain(name, data):
    # Only normalized records from this fixed, public development task.
    root = Path(os.environ["RUNNER_TEMP"]) / "public-wheel-v1"
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / name).open("xb") as stream:
        stream.write(data)


def _trace(result, events):
    raw = semantic_trace_bytes(events)
    restored, replayed = verify_semantic_trace(
        result.model_dump_json().encode(), raw, expected_result_fingerprint=result.fingerprint, max_bytes=65536,
    )
    assert restored.cleanup.process_tree_stopped and restored.acceptance == "not_evaluated"
    _retain(restored.attempt.attempt_id + ".trace.jsonl", raw)
    _retain(restored.attempt.attempt_id + ".result.json", restored.model_dump_json().encode())
    return {"result": restored.fingerprint, "attempt": restored.attempt.attempt_id,
            "trace": content_digest(raw), "terminal": restored.terminal,
            "tools": [item.tool for item in replayed if item.phase == "end"]}


def _execute(slot, root, worker, request):
    traces = []
    if slot.arm == "B":
        prior, edits, result, events, candidate, _ = _resume_after_edit(
            root, worker, request, resumed_id=slot.attempt_id,
        )
        traces.append(_trace(prior, edits))
    else:
        result, events, candidate = worker.run(request)
    traces.append(_trace(result, events))
    assert worker.lease_releasable and worker.last_security_receipt.staging_removed
    assert result.attempt.attempt_id == slot.attempt_id
    return traces, result, candidate


def _evaluate(root, work, profile, candidate, result):
    sandbox = DockerGVisorSandbox(environment(), Path(os.environ["LONG_HAUL_RUNSC"]),
                                 recovery_root=evaluator_recovery_root(root))
    attempt = result.attempt.attempt_id
    packet, _ = RepositoryEvaluationRunner(sandbox).evaluate(
        work, candidate, profile, attempt_id=attempt, packet_id="packet-" + attempt,
    )
    restored = RepositoryEvidencePacketV1.model_validate_json(packet.model_dump_json())
    assert packet.fingerprint == restored.fingerprint
    _retain(attempt + ".packet.json", restored.model_dump_json().encode())
    return restored


def _run_arm(prepared, row):
    slot, root, worker, request, profile = prepared
    start = monotonic_ns()
    try:
        traces, result, candidate = _execute(slot, root, worker, request)
    finally:
        row["worker_ns"] = monotonic_ns() - start
    row.update(traces=traces, worker_receipt=worker.last_security_receipt.fingerprint)
    _retain(slot.attempt_id + ".security.json", worker.last_security_receipt.model_dump_json().encode())
    packet = None
    if candidate is not None:
        row.update(candidate=candidate.candidate.fingerprint, tree=candidate.candidate.source.tree,
                   files_changed=len(candidate.candidate.changed_paths),
                   size_delta=len(candidate.contents[GUARD]) - len(request.base.contents[GUARD]))
        start = monotonic_ns()
        try:
            packet = _evaluate(root, request.normalizer.contract, profile, candidate, result)
        finally:
            row["evaluation_ns"] = monotonic_ns() - start
        row["checks"] = {c.classification: [c.outcome, c.duration_seconds] for c in packet.checks}
        row["packet"] = packet.fingerprint
    direct = row["model_ns"] + row["worker_ns"] + row.get("evaluation_ns", 0)
    gross = direct + row["coordination_ns"]
    row["within_budget"] = gross <= RULES["arm_seconds"] * 10**9
    return AttemptEvidence(slot.attempt_id, result, packet, result.fingerprint,
                           packet.fingerprint if packet else None, direct / UNIT,
                           row["coordination_ns"] / UNIT if slot.arm == "E" else None)


def _resources(calls):
    return {slot.arm: {"attempt": slot.attempt_id, "model_ns": selected[-1]["ns"],
                       "coordination_ns": sum(c["ns"] for c in selected[:-1]),
                       "prompt_tokens": sum(c["tokens"] for c in selected),
                       "output_tokens": len(selected), "model_calls": len(selected)}
            for slot, selected in zip(ROSTER, (calls[:1], calls[1:2], calls[2:]), strict=True)}


@pytest.mark.skipif(os.environ.get("LONG_HAUL_REQUIRE_PI_GVISOR") != "1", reason="hosted Pi qualification")
def test_frozen_wheel_pilot(tmp_path):
    source, calls, decision = read_fixture()
    rows = _resources(calls)
    report = {"qualification": "public-wheel-pilot-v1", "model_returns": RETURNS, "plan": PLAN,
              "execution": "retained-model-choices-pi-replay", "held_out": False,
              "expansion": False, "rows": rows, "complete": False,
              "initial_disagreement": calls[2]["choice"] != calls[3]["choice"],
              "decision": digest(decision.model_dump(mode="json"))}
    try:
        prepared = prepare(tmp_path, source, calls)
        work, evaluator = prepared[0][3].normalizer.contract, prepared[0][4]
        assert all(req.normalizer.contract == work and profile == evaluator
                   for _, _, _, req, profile in prepared)
        plans = [RepositoryTaskPlan(work, evaluator, ROSTER)]
        protocol = DigestReference(reference="urn:pilot:wheel-v1", digest=PLAN)
        pin = comparison_fingerprint(plans, protocol=protocol)
        report.update(comparison=pin, environment=work.repository_work.environment.digest,
                      context=work.repository_work.context_manifest.digest, evaluator=evaluator.fingerprint)
        _retain("plan.json", json.dumps(report, allow_nan=False).encode())
        observed = [_run_arm(item, rows[item[0].arm]) for item in prepared]
        assert all(row["within_budget"] for row in rows.values())
        report["verification"] = summarize_repository_verification(
            work, evaluator, ROSTER, observed, expected_roster_fingerprint=RULES["roster_pin"])
        report["accounting"] = summarize_repository_comparison(
            plans, observed, protocol=protocol, expected_comparison_fingerprint=pin)
        assert all(obs.packet is not None and obs.packet.validity == "valid" for obs in observed)
        report["shared_wrong_choice"] = (len({c["choice"] for c in calls}) == 1
                                         and all(row["state"] == "rejected" for row in
                                                 report["accounting"]["tasks"][0]["assignments"]))
        report["complete"] = True
    finally:
        summary = json.dumps(report, allow_nan=False, separators=(",", ":"))
        print(summary)
        _retain("report.json", summary.encode())
