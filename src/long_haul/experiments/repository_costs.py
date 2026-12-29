"""Offline uncollapsed cost breakdown, explicit unit conversion and attempt budgets for #64."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import fsum, isfinite
from typing import Literal

_NS_PER_SECOND = 1_000_000_000
_WALL_FIELDS = ("model_ns", "worker_ns", "evaluation_ns", "coordination_ns")
_OPTIONAL_FIELDS = (
    "prompt_tokens", "output_tokens", "model_calls", "tool_calls",
    "resumes", "interventions", "peak_memory_bytes",
)


def _check_opt_nonneg_int(value: object, label: str) -> None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError(f"{label} must be a nonnegative integer or None")


def _check_opt_nonneg_float(value: object, label: str) -> None:
    if value is not None and (type(value) not in (int, float) or not isfinite(value) or value < 0):
        raise ValueError(f"{label} must be a finite nonnegative number or None")


def _check_pos_float(value: object, label: str) -> None:
    if type(value) not in (int, float) or not isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a finite positive number")


def _scaled_charge(numerator: float, divisor: float, label: str, *, scale: int = 1) -> float:
    if numerator == 0:
        return 0.0
    try:
        num = Decimal(numerator) if type(numerator) is int else Decimal(str(numerator))
        exact = num / (Decimal(str(divisor)) * Decimal(scale))
        value = float(exact)
    except (InvalidOperation, OverflowError, ZeroDivisionError) as exc:
        raise ValueError(f"converted {label} charge overflow") from exc
    if not isfinite(value) or value == 0.0:
        raise ValueError(f"converted {label} charge must be finite and nonzero for positive cost")
    return value


@dataclass(frozen=True)
class AttemptCost:
    """Uncollapsed per-attempt cost components; coordination is excluded from execution."""

    model_ns: int | None
    worker_ns: int | None
    evaluation_ns: int | None
    coordination_ns: int | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    model_calls: int | None = None
    tool_calls: int | None = None
    resumes: int | None = None
    interventions: int | None = None
    peak_memory_bytes: int | None = None
    energy_joules: float | None = None

    def __post_init__(self) -> None:
        for name in (*_WALL_FIELDS, *_OPTIONAL_FIELDS):
            _check_opt_nonneg_int(getattr(self, name), name)
        _check_opt_nonneg_float(self.energy_joules, "energy_joules")

    @property
    def execution_ns(self) -> int | None:
        parts = (self.model_ns, self.worker_ns, self.evaluation_ns)
        return None if any(p is None for p in parts) else sum(parts)

    @property
    def observed_execution_ns(self) -> int:
        return sum(p for p in (self.model_ns, self.worker_ns, self.evaluation_ns) if p is not None)

    @property
    def total_ns(self) -> int | None:
        exec_ns = self.execution_ns
        if exec_ns is None or self.coordination_ns is None:
            return None
        return exec_ns + self.coordination_ns

    @property
    def observed_total_ns(self) -> int:
        return self.observed_execution_ns + (self.coordination_ns or 0)

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None or self.output_tokens is None:
            return None
        return self.prompt_tokens + self.output_tokens

    @property
    def observed_tokens(self) -> int:
        return (self.prompt_tokens or 0) + (self.output_tokens or 0)

    @property
    def unknown_wall_components(self) -> int:
        return sum(getattr(self, name) is None for name in _WALL_FIELDS)

    def unmeasured_dimensions(self) -> tuple[str, ...]:
        return tuple(
            name for name in (*_WALL_FIELDS, *_OPTIONAL_FIELDS, "energy_joules")
            if getattr(self, name) is None
        )


@dataclass(frozen=True)
class CostConversion:
    """Explicit conversion from physical dimensions to one-acceptance value units."""

    seconds_per_acceptance: float
    tokens_per_acceptance: float | None = None
    joules_per_acceptance: float | None = None

    def __post_init__(self) -> None:
        _check_pos_float(self.seconds_per_acceptance, "seconds_per_acceptance")
        if self.tokens_per_acceptance is not None:
            _check_pos_float(self.tokens_per_acceptance, "tokens_per_acceptance")
        if self.joules_per_acceptance is not None:
            _check_pos_float(self.joules_per_acceptance, "joules_per_acceptance")

    def execution_charge(self, cost: AttemptCost) -> float | None:
        if type(cost) is not AttemptCost:
            raise ValueError("cost must be an AttemptCost")
        exec_ns = cost.execution_ns
        if exec_ns is None:
            return None
        terms = [_scaled_charge(exec_ns, self.seconds_per_acceptance, "execution", scale=_NS_PER_SECOND)]
        if self.tokens_per_acceptance is not None:
            if cost.total_tokens is None:
                return None
            terms.append(_scaled_charge(cost.total_tokens, self.tokens_per_acceptance, "token"))
        if self.joules_per_acceptance is not None:
            if cost.energy_joules is None:
                return None
            terms.append(_scaled_charge(cost.energy_joules, self.joules_per_acceptance, "energy"))
        try:
            total = fsum(terms)
        except OverflowError as exc:
            raise ValueError("converted execution charge overflow") from exc
        if not isfinite(total):
            raise ValueError("converted execution charge overflow")
        if any(term > 0 for term in terms) and total == 0.0:
            raise ValueError("converted execution charge underflowed to zero")
        return total

    def coordination_charge(self, cost: AttemptCost) -> float | None:
        if type(cost) is not AttemptCost:
            raise ValueError("cost must be an AttemptCost")
        if cost.coordination_ns is None:
            return None
        return _scaled_charge(cost.coordination_ns, self.seconds_per_acceptance, "coordination", scale=_NS_PER_SECOND)

    def to_dict(self) -> dict:
        return {
            "unit": "one-acceptance",
            "seconds_per_acceptance": self.seconds_per_acceptance,
            "tokens_per_acceptance": self.tokens_per_acceptance,
            "joules_per_acceptance": self.joules_per_acceptance,
            "coordination_charged_once": True,
        }


@dataclass(frozen=True)
class AttemptBudget:
    """Fixed per-attempt resource ceilings; observed overages fail even with missing fields."""

    max_wall_ns: int
    max_tokens: int | None = None
    max_calls: int | None = None

    def __post_init__(self) -> None:
        if type(self.max_wall_ns) is not int or self.max_wall_ns <= 0:
            raise ValueError("max_wall_ns must be a positive integer")
        if self.max_tokens is not None and (type(self.max_tokens) is not int or self.max_tokens <= 0):
            raise ValueError("max_tokens must be a positive integer or None")
        if self.max_calls is not None and (type(self.max_calls) is not int or self.max_calls <= 0):
            raise ValueError("max_calls must be a positive integer or None")


@dataclass(frozen=True)
class BudgetCheck:
    status: Literal["within_budget", "over_budget", "incomplete_measurement"]
    exceeded: tuple[str, ...]


def check_attempt_budget(cost: AttemptCost, budget: AttemptBudget) -> BudgetCheck:
    if type(cost) is not AttemptCost or type(budget) is not AttemptBudget:
        raise ValueError("invalid cost or budget")
    exceeded: list[str] = []
    if cost.observed_total_ns > budget.max_wall_ns:
        exceeded.append("wall_ns")
    if budget.max_tokens is not None and cost.observed_tokens > budget.max_tokens:
        exceeded.append("tokens")
    if budget.max_calls is not None and (cost.model_calls or 0) > budget.max_calls:
        exceeded.append("model_calls")
    if exceeded:
        return BudgetCheck("over_budget", tuple(exceeded))
    missing = cost.unknown_wall_components > 0
    missing = missing or (budget.max_tokens is not None and cost.total_tokens is None)
    missing = missing or (budget.max_calls is not None and cost.model_calls is None)
    return BudgetCheck("incomplete_measurement" if missing else "within_budget", ())
