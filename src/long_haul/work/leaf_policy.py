"""Fail-closed admission, trusted profiles, hard budgets and escalation for verified coding leaves.

Everything here is controller-side policy. Nothing in this module is derived from repository text or model output:
profiles come from a trusted registry, admission comes from an authenticated host hook (Anchorage ``policy.py``
compatible), and escalation is a pure function of the terminal leaf state.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..resource_policy_models import canonical_json
from .contracts import WorkContract
from .repository_models import content_digest

LEAF_POLICY_VERSION = 1

# Hard ceilings that no contract or profile may raise. A leaf is one initial attempt plus at most one repair.
HARD_MAX_ATTEMPTS = 2
HARD_MAX_WALL_SECONDS = 3600.0
HARD_MAX_TOKENS_PER_ATTEMPT = 6144
CONTEXT_WINDOW_TOKENS = 8192

_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _digest(value: str | None, field: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError(f"{field} must be a sha256:<64 hex> digest")
    return value


class PolicyRefusal(Exception):
    """Admission or profile policy refused the leaf. Always maps to a hand back, never a retry."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class TrustedProfile(BaseModel):
    """A controller-pinned execution profile. Unknown digests are never admitted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: str
    backend: Literal["local-gateway", "offline-fixture"]
    model_digest: str
    runtime_digest: str
    protocol_digest: str
    strategy: str | None = None  # local_llama strategy, e.g. resident-mtp2; gateway only
    max_wall_seconds: float = Field(gt=0, le=HARD_MAX_WALL_SECONDS)
    max_tokens_per_attempt: int = Field(ge=1, le=HARD_MAX_TOKENS_PER_ATTEMPT)
    max_attempts: int = Field(default=HARD_MAX_ATTEMPTS, ge=1, le=HARD_MAX_ATTEMPTS)
    requires_local_inference_window: bool = True
    uses_gpu: bool = True

    @model_validator(mode="after")
    def _check(self) -> TrustedProfile:
        if not _PROFILE_ID.fullmatch(self.profile_id):
            raise ValueError("profile_id must be a short lowercase identifier")
        for name in ("model_digest", "runtime_digest", "protocol_digest"):
            _digest(getattr(self, name), name)
        if self.backend == "local-gateway":
            if not self.strategy:
                raise ValueError("local-gateway profiles require a pinned strategy")
            if not self.requires_local_inference_window:
                raise ValueError("local-gateway profiles always require local_inference admission")
        elif self.uses_gpu:
            raise ValueError("offline-fixture profiles are CPU-only")
        return self

    def fingerprint(self) -> str:
        return content_digest(canonical_json(self.model_dump(mode="json")).encode())


class ProfileRegistry:
    """Immutable mapping of trusted profiles. Lookups of anything not registered refuse."""

    def __init__(self, profiles: Iterable[TrustedProfile]):
        table: dict[str, TrustedProfile] = {}
        for profile in profiles:
            if profile.profile_id in table:
                raise ValueError(f"duplicate trusted profile {profile.profile_id}")
            table[profile.profile_id] = profile
        self._profiles = dict(sorted(table.items()))

    def get(self, profile_id: str) -> TrustedProfile:
        profile = self._profiles.get(profile_id)
        if profile is None:
            raise PolicyRefusal(f"profile {profile_id!r} is not in the trusted registry")
        return profile

    def ids(self) -> list[str]:
        return list(self._profiles)

    def fingerprint(self) -> str:
        return content_digest(canonical_json([p.model_dump(mode="json") for p in self._profiles.values()]).encode())

    @classmethod
    def from_json(cls, data: bytes | str) -> ProfileRegistry:
        raw = json.loads(data)
        if not isinstance(raw, dict) or raw.get("policy_version") != LEAF_POLICY_VERSION or not isinstance(raw.get("profiles"), list):
            raise ValueError("trusted profile file must be {\"policy_version\": 1, \"profiles\": [...]} ")
        return cls(TrustedProfile.model_validate(item) for item in raw["profiles"])


# A deterministic, CPU-only profile used by fixtures and offline gates. Its digests name the fixture protocol itself.
OFFLINE_FIXTURE_PROFILE = TrustedProfile(
    profile_id="offline-fixture",
    backend="offline-fixture",
    model_digest=content_digest(b"long-haul-leaf-offline-fixture-generator-v1"),
    runtime_digest=content_digest(b"long-haul-leaf-offline-fixture-runtime-v1"),
    protocol_digest=content_digest(b"long-haul-leaf-protocol-v1"),
    max_wall_seconds=600,
    max_tokens_per_attempt=2048,
    max_attempts=2,
    requires_local_inference_window=False,
    uses_gpu=False,
)


def builtin_registry() -> ProfileRegistry:
    """Only the offline fixture profile is built in. Live profiles require a trusted, pinned registry file."""
    return ProfileRegistry([OFFLINE_FIXTURE_PROFILE])


# ---------------------------------------------------------------------------------------------------- budgets
@dataclass(frozen=True)
class LeafBudget:
    wall_seconds: float
    max_attempts: int
    max_tokens_per_attempt: int
    output_reserve: int

    def as_dict(self) -> dict[str, Any]:
        return {"wall_seconds": self.wall_seconds, "max_attempts": self.max_attempts,
                "max_tokens_per_attempt": self.max_tokens_per_attempt, "output_reserve": self.output_reserve}


def effective_budget(contract: WorkContract, profile: TrustedProfile, *, output_reserve: int) -> LeafBudget:
    """The most restrictive of contract, profile and hard limits. Contract limits may only tighten."""
    budget = contract.budget
    tokens = [profile.max_tokens_per_attempt, HARD_MAX_TOKENS_PER_ATTEMPT]
    if budget.max_tokens_per_attempt is not None:
        tokens.append(budget.max_tokens_per_attempt)
    if not 512 <= output_reserve <= HARD_MAX_TOKENS_PER_ATTEMPT or output_reserve >= CONTEXT_WINDOW_TOKENS:
        raise PolicyRefusal("output reserve is outside the admitted context window")
    return LeafBudget(
        wall_seconds=min(float(budget.wall_seconds), profile.max_wall_seconds, HARD_MAX_WALL_SECONDS),
        max_attempts=min(budget.max_attempts, profile.max_attempts, HARD_MAX_ATTEMPTS),
        max_tokens_per_attempt=min(tokens),
        output_reserve=output_reserve,
    )


# -------------------------------------------------------------------------------------------------- admission
class AdmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workload: Literal["local_inference", "offline_fixture"]
    run_id: str
    profile_id: str
    required_seconds: float = Field(gt=0)
    slot_owner: str
    uses_gpu: bool


class AdmissionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    admitted: bool
    reason: str
    target: str | None = None
    remaining_window_seconds: float | None = None
    hook_response_digest: str | None = None


AdmissionHook = Callable[[AdmissionRequest], Mapping[str, Any] | None]


def _window_refusal(request: AdmissionRequest, remaining: Any, target: Any, digest: str) -> AdmissionDecision | None:
    """A refusal when the stated remaining window is malformed, too short, or missing for live inference."""
    if remaining is None:
        if request.workload == "local_inference":
            return AdmissionDecision(admitted=False, reason="admission did not state the remaining window",
                                     hook_response_digest=digest)
        return None
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or not math.isfinite(remaining):
        return AdmissionDecision(admitted=False, reason="malformed remaining window", hook_response_digest=digest)
    if remaining < request.required_seconds:
        return AdmissionDecision(admitted=False, reason="insufficient remaining inference window",
                                 target=target, remaining_window_seconds=float(remaining),
                                 hook_response_digest=digest)
    return None


def admit(request: AdmissionRequest, hook: AdmissionHook | None) -> AdmissionDecision:
    """Ask the host hook. Missing policy, exceptions, malformed answers and anything but ``admitted is True`` refuse.

    The response is compatible with Anchorage ``policy.py admit`` output (``{"admitted": bool, "target": ...}``) and
    may add ``remaining_window_seconds`` and ``slot_owner``. When present they must cover the request.
    """
    if hook is None:
        return AdmissionDecision(admitted=False, reason="missing admission policy")
    try:
        response = hook(request)
    except Exception as exc:  # noqa: BLE001 - every hook failure is a refusal
        return AdmissionDecision(admitted=False, reason=f"admission hook unavailable: {type(exc).__name__}")
    if not isinstance(response, Mapping):
        return AdmissionDecision(admitted=False, reason="admission hook gave no answer")
    try:
        digest = content_digest(canonical_json(dict(response)).encode())
    except (TypeError, ValueError):
        return AdmissionDecision(admitted=False, reason="admission answer is not canonical JSON")
    target = response.get("target")
    remaining = response.get("remaining_window_seconds")
    if response.get("admitted") is not True:
        reason = response.get("reason") if isinstance(response.get("reason"), str) else "admission refused"
        return AdmissionDecision(admitted=False, reason=reason, target=target if isinstance(target, str) else None,
                                 hook_response_digest=digest)
    if target is not None and (not isinstance(target, str) or target == "defer"):
        return AdmissionDecision(admitted=False, reason="admission deferred", hook_response_digest=digest)
    refusal = _window_refusal(request, remaining, target, digest)
    if refusal is not None:
        return refusal
    owner = response.get("slot_owner")
    if request.workload == "local_inference" and owner != request.slot_owner:
        return AdmissionDecision(admitted=False, reason="model slot contention", hook_response_digest=digest)
    return AdmissionDecision(admitted=True, reason="admitted", target=target,
                             remaining_window_seconds=None if remaining is None else float(remaining),
                             hook_response_digest=digest)


def offline_fixture_hook(request: AdmissionRequest) -> Mapping[str, Any]:
    """Admit only CPU-only offline fixture workloads. Never admits live inference."""
    if request.workload != "offline_fixture" or request.uses_gpu:
        return {"admitted": False, "target": "defer", "reason": "offline hook admits fixture workloads only"}
    return {"admitted": True, "target": "offline"}


def command_admission_hook(argv: list[str], *, timeout: float = 15.0,
                           now: Callable[[], datetime] = lambda: datetime.now().astimezone()) -> AdmissionHook:
    """Run a host policy command such as Anchorage ``policy.py --at {now} admit local_inference``.

    ``{now}`` is replaced with the local time including its UTC offset. The command runs without a shell; its JSON
    stdout must contain ``"admitted": true``. Non-zero exit, timeouts or unparsable output refuse.
    """
    if not argv:
        raise ValueError("admission command is empty")

    def hook(request: AdmissionRequest) -> Mapping[str, Any] | None:
        stamp = now().isoformat()
        command = [part.replace("{now}", stamp).replace("{run_id}", request.run_id) for part in argv]
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            return {"admitted": False, "reason": f"admission command exited {result.returncode}"}
        parsed = json.loads(result.stdout.decode("utf-8"))
        if not isinstance(parsed, dict):
            return None
        return parsed

    return hook


def admission_request(run_id: str, profile: TrustedProfile, budget: LeafBudget, *, slot_owner: str) -> AdmissionRequest:
    return AdmissionRequest(
        workload="local_inference" if profile.requires_local_inference_window else "offline_fixture",
        run_id=run_id, profile_id=profile.profile_id, required_seconds=budget.wall_seconds,
        slot_owner=slot_owner, uses_gpu=profile.uses_gpu,
    )


# ------------------------------------------------------------------------------------------------- escalation
class EscalationReason(str, Enum):
    POLICY_REFUSAL = "policy_refusal"
    INFRASTRUCTURE = "infrastructure"
    VERIFIER_UNAVAILABLE = "verifier_unavailable"
    STALE_CANDIDATE = "stale_candidate"
    AMBIGUOUS_EDIT = "ambiguous_edit"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ACCEPTANCE_FAILED = "acceptance_failed"


# Deterministic priority when several conditions hold at once: the earliest wins.
ESCALATION_PRIORITY: tuple[EscalationReason, ...] = tuple(EscalationReason)


@dataclass(frozen=True)
class TerminalFacts:
    """Facts known when a leaf stops. Each flag is set by the state machine, never by model output."""

    policy_refused: bool = False
    infrastructure_failed: bool = False
    verifier_unavailable: bool = False
    candidate_stale: bool = False
    edit_ambiguous: bool = False
    budget_exhausted: bool = False
    acceptance: Literal["ACCEPTED", "REJECTED", "INCOMPLETE"] | None = None


def escalation_reason(facts: TerminalFacts) -> EscalationReason | None:
    """Return the hand-back reason, or ``None`` only when sealed grading accepted an intact candidate."""
    flags = {
        EscalationReason.POLICY_REFUSAL: facts.policy_refused,
        EscalationReason.INFRASTRUCTURE: facts.infrastructure_failed,
        EscalationReason.VERIFIER_UNAVAILABLE: facts.verifier_unavailable or facts.acceptance == "INCOMPLETE",
        EscalationReason.STALE_CANDIDATE: facts.candidate_stale,
        EscalationReason.AMBIGUOUS_EDIT: facts.edit_ambiguous,
        EscalationReason.BUDGET_EXHAUSTED: facts.budget_exhausted,
        EscalationReason.ACCEPTANCE_FAILED: facts.acceptance == "REJECTED",
    }
    for reason in ESCALATION_PRIORITY:
        if flags[reason]:
            return reason
    if facts.acceptance == "ACCEPTED":
        return None
    # No acceptance and no recognised cause: still hand back. Unknown never becomes success.
    return EscalationReason.VERIFIER_UNAVAILABLE


def may_repair(*, attempt: int, budget: LeafBudget, public_state: str, has_public_diagnostics: bool,
               seconds_left: float) -> bool:
    """A single repair, only after a definite public FAIL with diagnostics and remaining budget."""
    return (attempt == 1 and budget.max_attempts >= 2 and public_state == "FAIL"
            and has_public_diagnostics and seconds_left > 0)


def load_registry(path: Path | None) -> ProfileRegistry:
    if path is None:
        return builtin_registry()
    loaded = ProfileRegistry.from_json(path.read_bytes())
    ids = set(loaded.ids())
    if OFFLINE_FIXTURE_PROFILE.profile_id not in ids:
        return ProfileRegistry([OFFLINE_FIXTURE_PROFILE, *(loaded.get(i) for i in loaded.ids())])
    return loaded
