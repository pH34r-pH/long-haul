"""Durable, opt-in exploration decisions over the scheduler's admitted plans."""
from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable
from dataclasses import dataclass

from ..events import ConcurrencyConflict, Event, EventStore
from ..models import InferenceProfile
from .core import MissionRequirements, Scheduler

_KIND = "scheduler-exploration-v1"


@dataclass(frozen=True)
class ExplorationPolicy:
    campaign: str
    seed: int
    epsilon: float
    budget: int

    def __post_init__(self):
        if (not isinstance(self.campaign, str) or not self.campaign.strip() or len(self.campaign) > 128
                or type(self.seed) is not int or not 0 <= self.seed < 2**64
                or type(self.budget) is not int or not 0 <= self.budget <= 1000000
                or isinstance(self.epsilon, bool) or not isinstance(self.epsilon, (int, float))
                or not math.isfinite(self.epsilon) or not 0 <= self.epsilon <= 1):
            raise ValueError("invalid exploration policy")


def _draw(seed: int, ordinal: int, purpose: str) -> int:
    return int.from_bytes(hashlib.sha256(f"{_KIND}:{seed}:{ordinal}:{purpose}".encode()).digest(), "big")


def select_with_exploration(scheduler: Scheduler, mission: MissionRequirements,
                            profiles: Iterable[InferenceProfile], *, store: EventStore,
                            policy: ExplorationPolicy, decision_id: str) -> dict:
    """Commit and return one replayable decision; never execute a plan.

    Each campaign has immutable policy parameters and an append-only budget.
    Retries with the same decision ID return the committed record, not a redraw.
    Candidate and evidence identities are recorded as their exact JSON values.
    """
    if not isinstance(decision_id, str) or not decision_id.strip() or len(decision_id) > 128:
        raise ValueError("invalid decision id")
    if not store.chain_integrity:
        raise ValueError("exploration requires hash-chained event history")
    ranked, profiles_by_id = scheduler.candidates(mission, profiles)
    eligible = [c for c in ranked if c.eligible]
    candidates = [{"plan": c.plan.model_dump(mode="json"),
                   "profile": profiles_by_id[c.plan.inference_profile_id].model_dump(mode="json"),
                   "eligible": c.eligible, "reasons": c.reasons,
                   "evidence": c.evidence.model_dump(mode="json") if c.evidence else None}
                  for c in ranked]
    mission_input = _mission_input(scheduler, mission)
    params = {"name": _KIND, "campaign": policy.campaign, "seed": policy.seed,
              "epsilon": float(policy.epsilon), "budget": policy.budget}
    return _commit(store, policy, decision_id, eligible, candidates, mission_input, params)


def _mission_input(scheduler: Scheduler, mission: MissionRequirements) -> dict:
    return {"id": mission.id, "required_resources": sorted(mission.required_resources),
                     "requires_synchronous_cross_node": mission.requires_synchronous_cross_node,
                     "allow_modes": sorted(mode.value for mode in mission.allow_modes),
                     "workload": mission.workload.model_dump(mode="json") if mission.workload else None,
                     "evidence_not_before": mission.evidence_not_before.isoformat() if mission.evidence_not_before else None,
                     "safety_ok": mission.safety_ok, "cooperation_ok": mission.cooperation_ok,
                     "minimum_memory_mib": mission.minimum_memory_mib, "allow_unknown_runtime": mission.allow_unknown_runtime,
                     "restartable": mission.restartable, "preemption_policy": mission.preemption_policy,
                     "crew": list(mission.crew), "evidence_policy": scheduler.policy.evidence,
                     "tie_break_modes": [m.value for m in scheduler.policy.tie_break_modes] if scheduler.policy.tie_break_modes else None}


def _campaign(store: EventStore, policy: ExplorationPolicy, params: dict):
    replay = store.read_replay(strict=True)
    if not replay.complete or (replay.events and replay.checkpoint is None):
        raise ValueError("exploration requires complete hash-chained event history")
    history = [e.payload for e in replay.events if e.source == _KIND]
    campaign = [p for p in history if p.get("policy", {}).get("campaign") == policy.campaign]
    if any(p.get("policy") != params for p in campaign):
        raise ValueError("campaign policy changed")
    return replay.checkpoint, campaign


def _decision(policy, decision_id, eligible, candidates, mission_input, params, campaign):
    ordinal = len(campaign)
    spent = sum(p.get("exploratory") is True for p in campaign)
    subset = sorted((c for c in eligible if c.evidence is None), key=lambda c: c.plan.plan_id)
    draw = _draw(policy.seed, ordinal, "probability")
    explore = bool(subset and spent < policy.budget and draw < int(float(policy.epsilon) * (1 << 256)))
    winner = subset[_draw(policy.seed, ordinal, "candidate") % len(subset)] if explore else eligible[0]
    return {"kind": _KIND, "policy": params, "decision_id": decision_id, "mission": mission_input,
            "ordinal": ordinal, "draw_sha256": f"{draw:064x}", "budget_before": spent,
            "exploratory": explore, "candidates": candidates,
            "selected_plan_id": winner.plan.plan_id, "selected_profile_id": winner.plan.inference_profile_id,
            "selection_reason": "eligible-unmeasured" if explore else "exploitation-or-exploration-unavailable"}


def _commit(store, policy, decision_id, eligible, candidates, mission_input, params):
    while True:
        checkpoint, campaign = _campaign(store, policy, params)
        existing = [p for p in campaign if p.get("decision_id") == decision_id]
        if existing:
            if len(existing) != 1 or existing[0].get("candidates") != candidates or existing[0].get("mission") != mission_input:
                raise ValueError("decision identity reused with different inputs")
            return existing[0]
        payload = _decision(policy, decision_id, eligible, candidates, mission_input, params, campaign)
        try:
            store.append(Event(event_type="observation", source=_KIND, payload=payload), expected=checkpoint)
            return payload
        except ConcurrencyConflict:
            continue
