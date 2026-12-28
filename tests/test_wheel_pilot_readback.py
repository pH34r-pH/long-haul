"""Read the recorded development result offline, without re-running inference."""
import json
from hashlib import sha256
from pathlib import Path

import pytest
from repository_pilot import ROSTER, RULES, digest

PROGRAM = Path(__file__).resolve().parents[1] / "programs" / "issue-251"


@pytest.fixture
def pilot():
    state = json.loads((PROGRAM / "execution-state.json").read_bytes())
    event, = (e for e in state["transitions"] if e.get("pull_request") == 491
              and e["task"] == "lh-64-pilot")
    path = PROGRAM / "evidence" / "issue-64-wheel.json"
    assert event["pilot_report"] == path.relative_to(PROGRAM.parents[1]).as_posix()
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    assert sha256(raw).hexdigest() == event["pilot_report_sha256"]
    report = json.loads(raw)
    returns = json.loads((Path(__file__).parent / "fixtures/wheel-pilot-returns.json").read_bytes())
    assert report["model_returns"] == digest(returns)
    assert report["plan"] == returns["plan"] == report["accounting"]["protocol_digest"]
    return report, returns["calls"]


def test_one_development_task_preserves_every_rejection(pilot):
    report, calls = pilot
    assert report["complete"] and not report["held_out"] and not report["expansion"]
    assert report["shared_wrong_choice"] and not report["initial_disagreement"]
    assert [c["choice"] for c in calls] == [0] * RULES["calls"]
    accounting = report["accounting"]
    assert accounting["task_count"] == accounting["complete_tasks"] == 1
    assert accounting["task_sample_sd"] is None and accounting["leave_one_task_out"] is None
    task, = accounting["tasks"]
    assert task["roster_fingerprint"] == RULES["roster_pin"]
    assert task["evaluator_fingerprint"] == report["evaluator"]
    assert set(report["rows"]) == set("ABE")
    assert len({r["candidate"] for r in report["rows"].values()}) == 1
    for slot, assigned in zip(ROSTER, task["assignments"], strict=True):
        row = report["rows"][slot.arm]
        assert assigned["arm"] == slot.arm and assigned["state"] == "rejected"
        assert assigned["attempt_id"] == row["attempt"] == slot.attempt_id
        assert assigned["packet_pin"] == row["packet"]
        assert assigned["result_pin"] == row["traces"][-1]["result"]
        actions = [["read", "edit"]] + ([["read"]] if slot.arm == "B" else [])
        assert [t["tools"] for t in row["traces"]] == actions
        assert all(t["terminal"] == "settled" for t in row["traces"])
        assert {k: v[0] for k, v in row["checks"].items()} == {
            "PUBLIC": "fail", "SEALED": "fail", "POLICY": "pass", "INSPECTION": "pass",
        }


def test_coordinating_proposals_are_charged_exactly_once(pilot):
    report, calls = pilot
    accounting = report["accounting"]
    task, = accounting["tasks"]
    unit = RULES["seconds_per_acceptance"] * 10**9
    net = {}
    for arm, selected in zip("ABE", (calls[:1], calls[1:2], calls[2:]), strict=True):
        row = report["rows"][arm]
        assert row["model_calls"] == row["output_tokens"] == len(selected)
        assert row["prompt_tokens"] == sum(c["tokens"] for c in selected)
        assert row["model_ns"] == selected[-1]["ns"]
        overhead = sum(c["ns"] for c in selected[:-1])
        assert row["coordination_ns"] == overhead
        assert row["worker_ns"] > 0 and row["evaluation_ns"] > 0
        gross = sum(c["ns"] for c in selected) + row["worker_ns"] + row["evaluation_ns"]
        assert row["within_budget"] and gross <= RULES["arm_seconds"] * 10**9
        costs = task["arms"][arm]
        assert costs["coordination_cost"] == pytest.approx(overhead / unit)
        assert costs["execution_cost"] == pytest.approx((gross - overhead) / unit)
        net[arm] = -gross / unit
        assert costs["net_value_sum"] == pytest.approx(net[arm])
    paired = net["E"] - max(net["A"], net["B"])
    assert paired < 0
    assert task["paired_net_value_mean"] == pytest.approx(paired)
    assert accounting["paired_net_value_mean"] == pytest.approx(paired)
