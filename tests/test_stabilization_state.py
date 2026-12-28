"""Catch inconsistent summaries in the checked-in #251 execution record."""

import json
from graphlib import TopologicalSorter
from hashlib import sha256
from pathlib import Path

from long_haul.adapters.pi_security import WorkerSecurityReceipt

STATE = (
    Path(__file__).resolve().parents[1]
    / "programs"
    / "issue-251"
    / "execution-state.json"
)


def test_phase_status_reflects_work_already_in_progress():
    for phase in json.loads(STATE.read_bytes())["phases"]:
        statuses = {item["status"] for item in phase["tasks"]}
        if "in_progress" in statuses:
            assert phase["status"] == "in_progress", phase["id"]
        if phase["status"] == "completed":
            assert statuses == {"completed"}, phase["id"]


def test_public_worker_qualification_retains_both_control_outcomes():
    state = json.loads(STATE.read_bytes())
    event = next(item for item in state["transitions"] if item.get("pull_request") == 489
                 and item["task"] == "lh-245-security")
    path = STATE.parent / "evidence" / "issue-245-worker.json"
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    assert sha256(raw).hexdigest() == event["worker_evidence_sha256"]
    bundle = json.loads(raw)
    assert bundle["source"]["merge"] == event["merge_commit"]
    assert bundle["source"]["tree"] == event["tree"]
    successful, denied = bundle["worker"]["receipts"]
    for row, outcome, disposition, decisions in (
        (successful, "settled", "frozen", ["authorized", "authorized"]),
        (denied, "policy_denied", "none", ["policy_denied"]),
    ):
        receipt = WorkerSecurityReceipt.model_validate_json(json.dumps(row["receipt"]))
        assert receipt.fingerprint == row["receipt_fingerprint"]
        assert receipt.terminal == outcome and row["candidate_disposition"] == disposition
        assert [item.decision for item in receipt.decisions] == decisions
        assert receipt.process_tree_stopped and receipt.container_absent and receipt.staging_removed
        assert receipt.acceptance == "not_evaluated" and not receipt.release_authorized
    assert bundle["worker"]["readback"]["sealed_disposition"] == "ACCEPTED"


def test_program_identity_dependencies_and_current_work():
    state = json.loads(STATE.read_bytes())
    rows = [task for phase in state["phases"] for task in phase["tasks"]]
    tasks = {row["id"]: row for row in rows}
    assert len(tasks) == len(rows)
    graph = TopologicalSorter({key: row["depends_on"] for key, row in tasks.items()})
    assert set(graph.static_order()) == tasks.keys()
    program = state["program"]
    lanes = program["active_lanes"]
    assert len(lanes) <= state["execution_policy"]["max_active_repositories"]
    assert len({lane["repository"] for lane in lanes}) == len(lanes)
    for lane in lanes:
        task = tasks[lane["task"]]
        assert task["status"] == "in_progress"
        assert task["repository"] == lane["repository"]
    assert all(event["task"] in tasks for event in state["transitions"])
    assert state["transitions"][-1]["at"] == program["updated_at"]


def _check_snapshot_tasks(review, tasks):
    repositories = review["repositories"]
    decisions = review["tasks"]
    assert decisions and decisions.keys() <= tasks.keys()
    assert {row["repository"] for row in decisions.values()} == repositories.keys()
    states = {"complete": "completed", "queued": "queued"}
    for name, row in decisions.items():
        assert (row["repository"], row["issue"]) == (
            tasks[name]["repository"],
            tasks[name]["issue"],
        )
        assert row["verified"] and row["remaining"]
        assert row["source_paths"] or row["restricted_sources_reviewed"]
        assert row["issue_state"] in {"open", "closed"}
        assert row["work_type"] in {
            "complete",
            "queued",
            "build",
            "evidence",
            "operator",
            "device",
        }
        assert row["task_state"] == states.get(row["work_type"], "in_progress")
        if row["issue_state"] == "closed":
            assert row["task_state"] == "completed"
        for source in row["source_paths"]:
            other, separator, _ = source.partition(":")
            repo = f"pH34r-pH/{other}" if separator else row["repository"]
            assert not repositories[repo]["restricted"]


def test_recorded_source_review_keeps_issue_and_task_scope_separate():
    state = json.loads(STATE.read_bytes())
    reviews = [event for event in state["transitions"] if "source_review" in event]
    assert reviews
    tasks = {task["id"]: task for phase in state["phases"] for task in phase["tasks"]}
    for event in reviews:
        path = STATE.parents[2] / event["source_review"]
        assert path.resolve().parent == (STATE.parent / "evidence").resolve()
        raw = path.read_bytes().replace(b"\r\n", b"\n")
        assert sha256(raw).hexdigest() == event["source_review_sha256"]
        review = json.loads(raw)
        # Later work can advance a task without rewriting the earlier snapshot.
        _check_snapshot_tasks(review, tasks)
        assert (
            review["repositories"][tasks[event["task"]]["repository"]]["commit"]
            == event["baseline_commit"]
        )
        for repo in review["repositories"].values():
            if repo["restricted"]:
                assert not repo["open_pull_requests"] and not repo["drafts"]
            assert set(repo["open_pull_requests"]).isdisjoint(repo["drafts"])
            for key in (
                "commit",
                "tree",
                "profile_blob",
                "validator_commit",
                "validator_blob",
            ):
                assert len(repo[key]) == 40 and all(
                    c in "0123456789abcdef" for c in repo[key]
                )
