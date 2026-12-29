from types import SimpleNamespace

import pytest

from long_haul.work.local_batch import Brief, Screening, Verdict, implement_batch
from long_haul.work.local_budget import (
    Outcome,
    Window,
    affordable_batches,
    savings_percent,
)
from long_haul.work.local_project_batch import _independent


def tasks():
    return {
        k: Brief(k + "(x)", "Double x", (("(1,)", "2"), ("(2,)", "4"))) for k in "abc"
    }


def test_batch_uses_one_session_and_waits_for_independent_probes():
    events = []

    def screen(k):
        events.append(k)
        return {
            "a": Screening("verified", "return x*2"),
            "b": Screening("private", "sensitive", 1),
            "c": Screening("public", "sensitive", 0),
        }[k]

    def ask(phase, prompt, keys):
        events.append(phase)
        assert "sensitive" not in prompt
        if phase == "handoff":
            return {"action": "delegate"}
        if phase == "escalation0":
            assert keys == ["b", "c"] and "(2,)" not in prompt and "(1,)" in prompt
            return {"b": "@inspect", "c": "return 0"}
        if phase == "inspect0":
            assert keys == ["b"] and "(2,)" in prompt
            return {"b": "return 2*x"}
        if phase == "repair1":
            assert keys == ["c"]
            return {"c": "return x+x"}
        return {"status": "complete"}

    def verify(bodies):
        assert bodies["a"] == "return x*2" and bodies["b"] == "return 2*x"
        return Verdict(frozenset(["c"] if bodies["c"] == "return 0" else []), "rev")

    result = implement_batch(SimpleNamespace(ask=ask), tasks(), verify, screen=screen)
    assert events == [
        "handoff",
        "a",
        "b",
        "c",
        "escalation0",
        "inspect0",
        "repair1",
        "review",
    ]
    assert not result.failures


def test_review_cannot_override_failed_verifier():
    def ask(phase, prompt, keys):
        return dict.fromkeys(keys, "complete")

    verdict = Verdict(frozenset("b"), "rev")
    assert (
        implement_batch(SimpleNamespace(ask=ask), tasks(), lambda b: verdict, retries=0)
        == verdict
    )


def test_missing_replies_and_wrong_scope_fail_closed():
    with pytest.raises(ValueError):
        implement_batch(SimpleNamespace(ask=lambda *a: {"a": "only"}), tasks(), None)
    with pytest.raises(ValueError):
        implement_batch(
            SimpleNamespace(ask=lambda *a: dict.fromkeys("abc", "x")),
            tasks(),
            lambda b: Verdict(frozenset("x"), "r"),
        )


def test_no_dependency_shortcuts():
    design = SimpleNamespace(task_checks=True, adversarial=True, checkpoints={})
    with pytest.raises(ValueError, match="independent single-task"):
        _independent(
            SimpleNamespace(design=design, features=[SimpleNamespace(depends_on=["a"])])
        )


def test_savings_require_preserving_every_success():
    def result(keys, cost):
        return Outcome(frozenset("ab"), frozenset(keys), cost)

    assert savings_percent(result("a", 2), result("b", 1)) is None
    assert savings_percent(result("a", 2), result("ab", 1)) == 50
    assert savings_percent(result("ab", 2), result("ab", 3)) == -50
    assert savings_percent(result("ab", 0), result("ab", 1)) is None
    with pytest.raises(ValueError):
        savings_percent(result("a", 2), Outcome(frozenset("a"), frozenset("a"), 1))


def test_pace_to_tightest_window():
    weekly = Window(100, 168)
    assert affordable_batches([(weekly, 0.01)], 1) == 47
    assert affordable_batches([(weekly, 0.01)], 1, reserve=10) == 53
    assert affordable_batches([(weekly, 0.01), (Window(22, 2, 1), 0.2)], 1) == 2
    assert affordable_batches([(Window(20, 1), 1)], 2) == 0
    for invalid in (0, -1, float("nan")):
        with pytest.raises(ValueError):
            affordable_batches([(weekly, invalid)], 1)
