"""Quality-gated comparisons and conservative scheduling for measured usage windows."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Outcome:
    """Each key identifies one project, base revision, admission and verifier set."""

    attempted: frozenset[str]
    verified: frozenset[str]
    amount: float

    def __post_init__(self):
        if not self.attempted or not self.verified <= self.attempted:
            raise ValueError("invalid verified set")
        if not math.isfinite(self.amount) or self.amount < 0:
            raise ValueError("expected a nonnegative measured amount")


def savings_percent(baseline: Outcome, alternative: Outcome) -> float | None:
    """Compare totals in the same unit. Never trade away an accepted project."""
    if baseline.attempted != alternative.attempted:
        raise ValueError("incompatible workload")
    if (
        not baseline.amount
        or not baseline.verified
        or not baseline.verified <= alternative.verified
    ):
        return None
    return 100 * (1 - alternative.amount / baseline.amount)


@dataclass(frozen=True)
class Window:
    """Provider percentages are percentage points, durations in hours."""

    remaining: float
    hours_to_reset: float
    # Include meter resolution error, concurrent work and pending reservations.
    uncertainty: float = 0

    def allowance(self, reserve: float = 20) -> float:
        values = (reserve, self.remaining, self.uncertainty, self.hours_to_reset)
        if not all(map(math.isfinite, values)) or not (
            0 <= reserve < 100
            and 0 <= self.remaining <= 100
            and 0 <= self.uncertainty <= 100
            and self.hours_to_reset > 0
        ):
            raise ValueError("invalid or expired provider window")
        return max(0.0, self.remaining - self.uncertainty - reserve)


def affordable_batches(
    windows: list[tuple[Window, float]], hours: float, *, reserve: float = 20
) -> int:
    """Pace to reset using conservative measured charge per batch in each window.

    Never substitute API prices for a plan allowance. Unknown or zero observations
    cannot establish a safe dispatch rate. Caller must reserve atomically.
    """
    if not windows or not math.isfinite(hours) or hours <= 0:
        raise ValueError("require live windows and a positive scheduling horizon")
    capacities = []
    for window, charge in windows:
        if not math.isfinite(charge) or charge <= 0:
            raise ValueError("per-batch percentage bound required")
        available = window.allowance(reserve) * min(1.0, hours / window.hours_to_reset)
        capacities.append(math.floor(available / charge))
    return min(capacities)
