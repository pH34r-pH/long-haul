"""Termination of the progress monitor: no infinite quiet stall, a bounded cost for legitimate re-verification, and
signatures that are a function of the logical arguments.

The monitor sees only (action, arguments, outcome, progress kind).  If a successful verification always counts as progress,
``verify(A), verify(B), ...`` stalls forever without being flagged; a finite allowance between state changes removes every
such cycle.  The exhaustive test below enumerates the monitor's reachable states under all stall steps (two distinct
signatures realise every repetition pattern of period <= 2, the window being the only memory that depends on them).
"""
from __future__ import annotations

import copy
import itertools
import os
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest

import long_haul
from long_haul.work import (
    AttemptStep,
    ProgressKind,
    ProgressMonitor,
    ProgressPolicy,
    StepOutcome,
    stable_signature,
)
from long_haul.work.progress import ProgressState

STALL_KINDS = (ProgressKind.INFORMATION, ProgressKind.VERIFICATION, ProgressKind.NO_PROGRESS)
OUTCOMES = (StepOutcome.SUCCESS, StepOutcome.FAILURE)


def step(action: str, kind: ProgressKind, outcome: StepOutcome = StepOutcome.SUCCESS, **arguments: object) -> AttemptStep:
    return AttemptStep(step_id="s", action=action, arguments=arguments or {"k": 1}, progress=kind, outcome=outcome, result_fingerprint="f")


def verify(target: str) -> AttemptStep:
    return step("verify", ProgressKind.VERIFICATION, target=target)


def first_intervention(monitor: ProgressMonitor, steps) -> int | None:
    for index, item in enumerate(steps, start=1):
        if monitor.observe(item) is not None:
            return index
    return None


# ---------------------------------------------------------------- the liveness hole
@pytest.mark.parametrize("allowance", [1, 2, 3, 5])
def test_alternating_successful_verifications_are_flagged(allowance: int) -> None:
    monitor = ProgressMonitor(ProgressPolicy(verification_allowance=allowance))
    alternating = (verify("AB"[i % 2]) for i in range(10_000))
    flagged = first_intervention(monitor, alternating)
    assert flagged is not None, "an infinite verification alternation must be flagged"
    assert flagged <= allowance + ProgressPolicy().max_no_progress_steps + 1


def test_the_shipped_unbounded_behaviour_is_the_limit_of_a_huge_allowance() -> None:
    """A huge allowance reproduces the old behaviour on a long run: so the old hole was exactly 'no finite allowance'."""
    monitor = ProgressMonitor(ProgressPolicy(verification_allowance=10**9))
    assert first_intervention(monitor, (verify("AB"[i % 2]) for i in range(5_000))) is None


def test_distinct_verifications_with_a_state_change_between_them_are_never_flagged() -> None:
    monitor = ProgressMonitor()
    for round_number in range(500):
        for target in ("tests", "lint"):
            assert monitor.observe(verify(f"{target}-{round_number}")) is None
        assert monitor.observe(step("edit", ProgressKind.STATE_CHANGE, file=f"f{round_number}")) is None


def test_a_state_change_or_recovery_refills_the_allowance() -> None:
    monitor = ProgressMonitor(ProgressPolicy(verification_allowance=2, consecutive_limit=99, repeated_call_limit=99))
    for target in "ab":
        monitor.observe(verify(target))
    assert monitor.state.verification_credit == 0
    monitor.observe(step("edit", ProgressKind.STATE_CHANGE, file="x"))
    assert monitor.state.verification_credit == 2
    for target in "cd":
        monitor.observe(verify(target))
    monitor.observe(step("heal", ProgressKind.RECOVERY, file="y"))
    assert monitor.state.verification_credit == 2


def test_a_spent_allowance_makes_further_successful_verifications_count_against_the_no_progress_budget() -> None:
    policy = ProgressPolicy(verification_allowance=2, max_no_progress_steps=3, consecutive_limit=99, repeated_call_limit=99)
    monitor = ProgressMonitor(policy)
    outcomes = [monitor.observe(verify(f"t{i}")) for i in range(2 + 3)]
    assert [o is None for o in outcomes] == [True, True, True, True, False]
    assert outcomes[-1].reason == "no_progress_budget_exhausted" and outcomes[-1].terminate_attempt


def test_allowance_is_validated_and_old_states_load_with_the_full_allowance() -> None:
    with pytest.raises(ValueError):
        ProgressPolicy(verification_allowance=0)
    old = ProgressState.model_validate({"signatures": [], "interventions": 0})  # a state serialised before the field existed
    assert old.verification_credit is None
    monitor = ProgressMonitor(ProgressPolicy(verification_allowance=3))
    monitor.state = old
    monitor.observe(verify("A"))
    assert monitor.state.verification_credit == 2
    assert ProgressPolicy.model_validate(ProgressPolicy().model_dump(), strict=True) == ProgressPolicy()


# ---------------------------------------------------------------- exhaustive: no quiet cycle exists
def _key(monitor: ProgressMonitor) -> tuple:
    s = monitor.state
    return (tuple(s.signatures), s.last_signature, s.consecutive_count, s.no_progress_steps, tuple(s.failure_pairs), s.verification_credit)


def _quiet_graph(allowance: int) -> dict[tuple, list[tuple]]:
    first = ProgressMonitor(ProgressPolicy(verification_allowance=allowance))
    seen = {_key(first): first}
    graph: dict[tuple, list[tuple]] = {}
    queue = deque([_key(first)])
    while queue:
        key = queue.popleft()
        monitor = seen[key]
        graph[key] = []
        for action, kind, outcome in itertools.product(("a0", "a1"), STALL_KINDS, OUTCOMES):
            successor = copy.deepcopy(monitor)
            if successor.observe(step(action, kind, outcome)) is not None:
                continue  # an intervention is not a quiet edge
            successor_key = _key(successor)
            graph[key].append(successor_key)
            if successor_key not in seen:
                seen[successor_key] = successor
                queue.append(successor_key)
    return graph


def _longest_quiet_run(graph: dict[tuple, list[tuple]]) -> int:
    """Longest path in the quiet graph; raises if the graph has a cycle (an infinite quiet stall)."""
    state: dict[tuple, int] = {}
    longest: dict[tuple, int] = {}
    for root, edges in graph.items():
        if root in state:
            continue
        stack = [(root, iter(edges))]
        state[root] = 1
        longest[root] = 0
        while stack:
            node, successors = stack[-1]
            advanced = False
            for succ in successors:
                if state.get(succ) == 1:
                    raise AssertionError(f"quiet stall cycle through {succ}")
                if succ not in state:
                    state[succ], longest[succ] = 1, 0
                    stack.append((succ, iter(graph[succ])))
                    advanced = True
                    break
            if not advanced:
                stack.pop()
                state[node] = 2
                if stack:
                    parent = stack[-1][0]
                    longest[parent] = max(longest[parent], 1 + longest[node])
    return max(longest.values())


@pytest.mark.parametrize("allowance", [1, 2, 3])
def test_no_infinite_quiet_stall_exists_and_every_quiet_run_is_bounded(allowance: int) -> None:
    policy = ProgressPolicy()
    longest = _longest_quiet_run(_quiet_graph(allowance))  # raises on a cycle
    n = policy.max_no_progress_steps
    assert longest <= allowance * n + n - 1, f"quiet run {longest} exceeds the ranking-function bound"


def test_the_exhaustive_check_can_fail_a_monitor_that_always_credits_verification() -> None:
    """Test of the test: with an effectively unbounded allowance the same search must find a quiet cycle."""
    with pytest.raises(AssertionError, match="quiet stall cycle"):
        _longest_quiet_run(_quiet_graph_unbounded())


def _quiet_graph_unbounded() -> dict[tuple, list[tuple]]:
    first = ProgressMonitor(ProgressPolicy(verification_allowance=10**9))
    # the credit counts down from 10**9, so key on whether credit remains instead of its value
    def key(m: ProgressMonitor) -> tuple:
        s = m.state
        return (tuple(s.signatures), s.last_signature, s.consecutive_count, s.no_progress_steps, tuple(s.failure_pairs))

    seen = {key(first): first}
    graph: dict[tuple, list[tuple]] = {}
    queue = deque([key(first)])
    while queue:
        k = queue.popleft()
        graph[k] = []
        for action, kind, outcome in itertools.product(("a0", "a1"), STALL_KINDS, OUTCOMES):
            successor = copy.deepcopy(seen[k])
            if successor.observe(step(action, kind, outcome)) is not None:
                continue
            sk = key(successor)
            graph[k].append(sk)
            if sk not in seen:
                seen[sk] = successor
                queue.append(sk)
    return graph


# ---------------------------------------------------------------- signatures
def test_signatures_of_json_arguments_are_byte_identical_to_the_shipped_function() -> None:
    """Pinned on the original implementation: persisted signatures (in intervention events) keep their meaning."""
    assert stable_signature("read", {"path": "README.md"}) == "33912578c462f4910f36c2cfeaa6691f392ca9e97aa2cf28e5f403bfa2b1918a"
    assert stable_signature("tool", {"b": 2, "a": 1}) == "61b6e2c165a4ca63339566e10dd450c4d48b7cbb241457f388995477afec00fd"
    assert stable_signature("empty", {}) == "0b2dbd4de21d975b2a4afd8999f191dc75f438a8f74ec5e0183ce3e557318a6d"
    nested = {"nested": {"k": [1, 2, {"z": None}], "f": 1.5, "t": True}, "n": -3}
    assert stable_signature("x", nested) == "c51e1efb2ddec968e989bb1a10198acc613835772f4466ed925925d483e1551e"


_SIGNATURE_SCRIPT = """
import datetime, enum, pathlib, sys
from long_haul.work.progress import stable_signature as s
class Colour(enum.Enum):
    RED = "red"
print(s("a", {"tags": {"x", "y", "z", "w", "v"}}))
print(s("a", {"o": object()}))
print(s("a", {"mix": frozenset({"b", "a", 3 if False else "c"}), "raw": b"\\x00\\xff", "c": Colour.RED}))
print(s("a", {"when": datetime.datetime(2026, 11, 29, 1, 2, 3), "p": pathlib.PurePosixPath("a/b")}))
"""


def test_signatures_do_not_depend_on_hash_seed_or_object_address() -> None:
    src = str(Path(long_haul.__file__).resolve().parents[1])
    outputs = []
    for seed in ("1", "2", "3", "4"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, "-c", _SIGNATURE_SCRIPT], capture_output=True, text=True, env=env, check=True)
        outputs.append(result.stdout.split())
    assert all(len(lines) == 4 for lines in outputs)
    assert all(lines == outputs[0] for lines in outputs), outputs


def test_opaque_objects_of_one_type_share_a_signature_and_distinct_types_do_not() -> None:
    """Identifying an object by type only errs toward detecting repetition (fail-safe) rather than never detecting it."""

    class Opaque:
        pass

    class Other:
        pass

    assert stable_signature("a", {"o": Opaque()}) == stable_signature("a", {"o": Opaque()})
    assert stable_signature("a", {"o": Opaque()}) != stable_signature("a", {"o": Other()})
    assert stable_signature("a", {"s": {"a", "b"}}) != stable_signature("a", {"s": {"a", "c"}})


# ---------------------------------------------------------------- gaps found by mutation analysis of the repair
def test_the_default_allowance_is_two() -> None:
    assert ProgressPolicy().verification_allowance == 2
    monitor = ProgressMonitor(ProgressPolicy(consecutive_limit=99, repeated_call_limit=99, max_no_progress_steps=99))
    for target in ("a", "b", "c"):
        monitor.observe(verify(target))
    assert monitor.state.verification_credit == 0 and monitor.state.no_progress_steps == 1, "two verifications were free, the third was not"


def test_a_verification_within_the_allowance_resets_the_no_progress_budget_and_one_beyond_it_does_not() -> None:
    monitor = ProgressMonitor(ProgressPolicy(consecutive_limit=99, repeated_call_limit=99, max_no_progress_steps=99))
    for index in range(3):
        monitor.observe(step("read", ProgressKind.INFORMATION, path=f"p{index}"))
    assert monitor.state.no_progress_steps == 3
    monitor.observe(verify("A"))
    assert monitor.state.no_progress_steps == 0, "a free verification is progress"
    monitor.observe(step("read", ProgressKind.INFORMATION, path="q"))
    monitor.observe(verify("B"))  # the second and last free one
    assert monitor.state.no_progress_steps == 0
    monitor.observe(step("read", ProgressKind.INFORMATION, path="r"))
    monitor.observe(verify("C"))  # the allowance is spent
    assert monitor.state.no_progress_steps == 2


def test_the_signature_fallback_distinguishes_values_of_every_kind_it_encodes() -> None:
    import enum
    import uuid
    from datetime import UTC, date, datetime, time
    from decimal import Decimal
    from pathlib import PurePosixPath

    from pydantic import BaseModel

    class Colour(enum.Enum):
        RED = "red"
        BLUE = "blue"

    class Point(BaseModel):
        x: int

    pairs = [
        (b"ab", b"ac"), (bytearray(b"ab"), bytearray(b"ba")), (Colour.RED, Colour.BLUE), (datetime(2026, 1, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, 2, tzinfo=UTC)),
        (date(2026, 1, 1), date(2026, 1, 2)), (time(1, 2, 3), time(1, 2, 4)), (PurePosixPath("a/b"), PurePosixPath("a/c")), (Point(x=1), Point(x=2)),
        (Decimal("1.5"), Decimal("2.5")), (uuid.UUID(int=1), uuid.UUID(int=2)), ({"a", "b"}, {"a", "c"}), (frozenset({1, 2}), frozenset({1, 3})),
    ]
    for left, right in pairs:
        assert stable_signature("a", {"v": left}) != stable_signature("a", {"v": right}), (left, right)
        assert stable_signature("a", {"v": left}) == stable_signature("a", {"v": left})
    assert stable_signature("a", {"v": {"b", "a", "c"}}) == stable_signature("a", {"v": {"c", "a", "b"}}), "set order does not matter"
    assert stable_signature("a", {"v": b"ab"}) != stable_signature("a", {"v": "ab"}), "bytes and text are different values"
    assert stable_signature("a", {"v": Colour.RED}) == stable_signature("a", {"v": "red"}), "an enum is its value"
