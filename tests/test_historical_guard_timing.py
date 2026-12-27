"""Portable synthetic tests for historical qualification timing."""
import hashlib

import pytest
from historical_guard_timing import STAGES, GuardTiming


def clock(*values):
    return iter(values).__next__


def test_serial_stages_and_outer_time_are_distinct():
    timer = GuardTiming(clock(10, 12, 15, 20, 24, 30, 35, 40, 46, 50))
    for name in STAGES:
        with timer.stage(name) as stage:
            if name == "control_evaluator":
                stage.disposition = "REJECTED"
            if name == "candidate_evaluator_readback":
                stage.disposition = "ACCEPTED"
    timer.summary(b"summary")
    report = timer.finish()
    assert report["outer_elapsed_ns"] == 40
    assert report["stages_elapsed_ns"] == 18 and report["other_elapsed_ns"] == 22
    assert report["summary_sha256"] == "sha256:" + hashlib.sha256(b"summary").hexdigest()
    assert [s["status"] for s in report["stages"]] == ["returned"] * 4
    assert [s["disposition"] for s in report["stages"]] == [None, None, "REJECTED", "ACCEPTED"]
    assert all(report[k] is None for k in ("tokens", "gpu", "energy", "cost"))


def test_exception_is_measured_and_later_stages_unknown():
    timer = GuardTiming(clock(1, 2, 6, 9))
    with pytest.raises(RuntimeError), timer.stage(STAGES[0]):
        raise RuntimeError("secret")
    with pytest.raises(ValueError, match="failed stage"), timer.stage(STAGES[1]):
        pass
    report = timer.finish()
    assert report["stages"][0]["status"] == "raised"
    assert report["stages"][0]["elapsed_ns"] == 4
    assert all(s["elapsed_ns"] is None and s["status"] == "not_started" for s in report["stages"][1:])
    assert report["summary_sha256"] is None and "secret" not in str(report)


def test_returned_calls_alone_do_not_establish_an_accepted_exercise():
    timer = GuardTiming(clock(*range(10)))
    with pytest.raises(ValueError, match="all stages"):
        timer.summary(b"premature")
    for name in STAGES:
        with timer.stage(name) as stage:
            if name == "candidate_evaluator_readback":
                stage.disposition = "INCOMPLETE"
    report = timer.finish()
    assert report["summary_sha256"] is None
    assert report["stages"][-1]["disposition"] == "INCOMPLETE"
    assert all(s["status"] == "returned" for s in report["stages"])
    with pytest.raises(ValueError, match="cannot finish"):
        timer.finish()


def test_not_started_is_distinct_from_a_zero_duration_and_no_summary_can_be_replaced():
    timer = GuardTiming(clock(*([7] * 10)))
    for name in STAGES:
        with timer.stage(name):
            pass
    timer.summary(b"exact")
    with pytest.raises(ValueError, match="already recorded"):
        timer.summary(b"substitution")
    report = timer.finish()
    assert report["summary_sha256"] == "sha256:" + hashlib.sha256(b"exact").hexdigest()
    assert report["outer_elapsed_ns"] == report["other_elapsed_ns"] == 0
    assert all(stage["elapsed_ns"] == 0 for stage in report["stages"])


def test_order_nesting_and_repeat_are_rejected():
    timer = GuardTiming(clock(0, 1, 2, 3))
    with pytest.raises(ValueError, match="order"), timer.stage(STAGES[1]):
        pass
    with timer.stage(STAGES[0]), pytest.raises(ValueError, match="cannot start"), timer.stage(STAGES[1]):
        pass
    with pytest.raises(ValueError, match="order"), timer.stage(STAGES[0]):
        pass
    timer.finish()


@pytest.mark.parametrize("values", [(0, -1), (2, 1), (0, 1.0), (0, True)])
def test_bad_clock_is_rejected(values):
    timer = GuardTiming(clock(*values))
    with pytest.raises(ValueError), timer.stage(STAGES[0]):
        pass


def test_reversed_end_is_unknown_and_cannot_claim_other_time():
    timer = GuardTiming(clock(10, 12, 11, 13))
    with pytest.raises(ValueError, match="reversed"), timer.stage(STAGES[0]):
        pass
    report = timer.finish()
    assert report["stages"][0]["status"] == "clock_error"
    assert report["stages"][0]["elapsed_ns"] is None
    assert report["other_elapsed_ns"] is None


def test_setup_failure_has_no_started_stages():
    report = GuardTiming(clock(10, 20)).finish()
    assert report["outer_elapsed_ns"] == report["other_elapsed_ns"] == 10
    assert all(stage["status"] == "not_started" for stage in report["stages"])
