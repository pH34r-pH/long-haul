"""Catch inconsistent summaries in the checked-in #251 execution record."""

import json
from graphlib import TopologicalSorter
from pathlib import Path

STATE = Path(__file__).resolve().parents[1] / "programs" / "issue-251" / "execution-state.json"


def test_phase_status_reflects_work_already_in_progress():
    for phase in json.loads(STATE.read_bytes())["phases"]:
        statuses = {item["status"] for item in phase["tasks"]}
        if "in_progress" in statuses:
            assert phase["status"] == "in_progress", phase["id"]
        if phase["status"] == "completed":
            assert statuses == {"completed"}, phase["id"]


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
