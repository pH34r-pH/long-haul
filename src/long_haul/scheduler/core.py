"""Runtime-agnostic plan selection over normalized evidence."""
from __future__ import annotations

import hashlib
import itertools
import json
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, TypedDict, Unpack

from ..benchmarks import BenchmarkObservation
from ..benchmarks.store import Workload, evidence_is_fresh
from ..hardware import hardware_fingerprint, identifiable, needs_binding
from ..memory import PlacementReport, check_placement
from ..models import (
    ExecutionMode,
    ExecutionPlan,
    InferenceProfile,
    Link,
    Vessel,
    resource_owners,
)
from ..runtime import ProfileValidation, RuntimeIdentity, ValidationState


def _validated_crew(crew: Iterable[str]) -> tuple[str, ...]:
    if isinstance(crew, str):
        raise TypeError("crew must be a sequence of distinct crew IDs")
    names = tuple(crew)
    if (len(names) > 64 or any(not isinstance(name, str) or not name.strip() for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("crew must be a bounded sequence of distinct nonempty crew IDs")
    return names


@dataclass(frozen=True)
class MissionRequirements:
    id: str; required_resources: set[str] = field(default_factory=set)
    requires_synchronous_cross_node: bool = False; allow_modes: set[ExecutionMode] = field(default_factory=lambda: set(ExecutionMode))
    workload: Workload | None = None
    evidence_not_before: datetime | None = None
    safety_ok: bool = True; cooperation_ok: bool = True; minimum_memory_mib: float = 0; allow_unknown_runtime: bool = False
    restartable: bool = False
    preemption_policy: Literal["allow", "prefer", "forbid"] = "allow"
    crew: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "crew", _validated_crew(self.crew))
        if not math.isfinite(self.minimum_memory_mib) or self.minimum_memory_mib < 0:
            raise ValueError("minimum_memory_mib must be finite and nonnegative")
        if self.preemption_policy not in {"allow", "prefer", "forbid"}:
            raise ValueError("preemption_policy must be allow, prefer, or forbid")
        if self.preemption_policy == "prefer" and not self.restartable:
            raise ValueError("preemptible resources can only be preferred for restartable work")

@dataclass
class CandidateResult:
    plan: ExecutionPlan; eligible: bool; reasons: list[str]
    evidence: BenchmarkObservation | None = None
    preemption_penalty: int = 0
    rank: tuple[int, int, int, float] | None = None
    # Set by ``Scheduler.select`` on the winner: other eligible plans whose rank is identical, i.e. plans the evidence
    # does not distinguish.  A non-empty list means the winner was chosen by tie-break, not by evidence.
    tied_with: list[str] = field(default_factory=list)
    evidence_assessment: list[dict[str, str]] = field(default_factory=list)

    decision_time: datetime | None = field(default=None, compare=False)
    profile_identity: str | None = field(default=None, repr=False)
    hardware_fingerprint: str | None = None

    @property
    def preemption_preference(self) -> int:
        """Backward-compatible alias for ``preemption_penalty`` (1 = penalized)."""
        return self.preemption_penalty

@dataclass(frozen=True)
class SelectionPolicy:
    """Opt-in choices the documented defaults leave out.  The defaults are the documented behaviour.

    ``evidence`` says what several distinct comparable observations of one plan mean.  ``fail_closed`` (default, the
    documented invariant): they retain uncertainty, so the plan has no evidence.  That is not monotone: a second, agreeing
    measurement removes the plan's evidence and can demote it below a rival.  ``conservative``: the plan is judged by its
    slowest comparable observation, so an agreeing measurement never changes the rank and a disagreeing one can only lower it.

    ``tie_break_modes`` (default ``None``: plain ``plan_id`` order, the documented behaviour) lists modes in order of
    preference, applied to plans with identical rank before ``plan_id``.
    """

    evidence: Literal["fail_closed", "conservative"] = "fail_closed"
    tie_break_modes: tuple[ExecutionMode, ...] | None = None

    def __post_init__(self) -> None:
        if self.evidence not in ("fail_closed", "conservative"):
            raise ValueError("evidence must be fail_closed or conservative")
        if self.tie_break_modes is not None:
            object.__setattr__(self, "tie_break_modes", tuple(self.tie_break_modes))
            if len(set(self.tie_break_modes)) != len(self.tie_break_modes):
                raise ValueError("tie_break_modes must not repeat a mode")


class _DecisionTiming(TypedDict, total=False):
    now: datetime | None
    clock: Callable[[], datetime] | None
    headroom_max_age: timedelta | None


class Scheduler:
    def __init__(
        self, vessels: Iterable[Vessel], links: Iterable[Link] = (), benchmarks: Iterable[BenchmarkObservation] = (),
        validations: Iterable[ProfileValidation] = (), current_runtimes: Iterable[RuntimeIdentity] = (),
        *, policy: SelectionPolicy | None = None, placements: Iterable[PlacementReport] | None = None,
        **timing: Unpack[_DecisionTiming],
    ):
        """Use now for a fixed replay instant or clock for live decisions.

        ``headroom_max_age`` bounds how stale measured placement headroom may be.
        """
        self.policy = policy or SelectionPolicy()
        self.placements = None if placements is None else tuple(placements)
        self.headroom_max_age = timing.pop("headroom_max_age", None)
        self.vessels = list(vessels); self.links = list(links); self.benchmarks = list(benchmarks)
        self._set_clock(**timing)
        self._index_inventory()
        self.validations = list(validations)
        runtime_groups: dict[str, list[RuntimeIdentity]] = {}
        for runtime in current_runtimes:
            runtime_groups.setdefault(runtime.runtime_id, []).append(runtime)
        self.current_runtimes = {key: group[0] for key, group in runtime_groups.items()
                                 if all(runtime == group[0] for runtime in group)}

    def _set_clock(self, *, now: datetime | None = None, clock: Callable[[], datetime] | None = None) -> None:
        if now is not None and clock is not None:
            raise ValueError("choose a fixed replay time or a live clock")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._as_of = self._checked_time(now) if now is not None else None
        self._clock = clock if clock is not None else lambda: datetime.now(UTC)

    @staticmethod
    def _checked_time(value: datetime) -> datetime:
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError("scheduler time must be timezone-aware")
        return value

    @property
    def now(self) -> datetime:
        """A fixed replay point or a fresh timestamp for the next live decision."""
        return self._as_of if self._as_of is not None else self._checked_time(self._clock())

    def _index_inventory(self) -> None:
        self._fingerprints: dict[tuple[str, ...], str] = {}
        self._owners = resource_owners(self.vessels)
        self.vessels_by_id = {v.id: v for v in self.vessels}
        self.resources = {r.id: r for v in self.vessels for r in v.resources}

    def _hardware(self, profile: InferenceProfile) -> str | None:
        ids = tuple(profile.participating_resources)
        if not ids or set(ids) - self.resources.keys():
            return None
        if ids not in self._fingerprints:
            self._fingerprints[ids] = hardware_fingerprint(self.vessels, ids, self.links)
        return self._fingerprints[ids]

    def _requires_binding(self, profile: InferenceProfile) -> bool:
        return not self._historical_replay and any(
            needs_binding(self.resources[r]) or self.vessels_by_id[self._owners[r]].memory_domains
            for r in profile.participating_resources if r in self.resources
        )

    def _hardware_matches(self, profile: InferenceProfile, key: str | None) -> bool:
        if key is None:
            # Legacy anonymous fixtures and offline replay have no physical identity.
            return not self._requires_binding(profile)
        return self._hardware(profile) == key and (self._historical_replay or all(
            identifiable(self.resources[r]) for r in profile.participating_resources))

    def _derived_vessels(self, profile: InferenceProfile) -> tuple[list[str], list[str]]:
        resources = profile.participating_resources
        unknown = [r for r in resources if r not in self.resources]
        vessels = sorted({self._owners[key] for key in resources if key in self._owners})
        return vessels, unknown

    def generate(self, profiles: Iterable[InferenceProfile], *, crew: tuple[str, ...] = ()) -> list[ExecutionPlan]:
        self._index_inventory()
        admitted_crew = _validated_crew(crew)
        output: list[ExecutionPlan] = []
        for profile in profiles:
            vessels, _ = self._derived_vessels(profile)
            for mode in self._modes(profile, vessels):
                output.append(
                    ExecutionPlan(
                        plan_id=f"{mode.value.lower()}:{profile.id}",
                        mode=mode,
                        crew=list(admitted_crew),
                        vessels=vessels,
                        resources=profile.participating_resources,
                        inference_profile_id=profile.id,
                    )
                )
        return output

    @staticmethod
    def _modes(profile: InferenceProfile, vessels: list[str]) -> tuple[ExecutionMode, ...]:
        if len(vessels) <= 1:
            return tuple(ExecutionMode)
        if profile.synchronous_cross_node is True:
            return (ExecutionMode.PIPELINE,)
        return (ExecutionMode.POOL, ExecutionMode.PIPELINE, ExecutionMode.COMPOSE)

    def validate_placement(self, plan: ExecutionPlan, profile: InferenceProfile, *, crew: tuple[str, ...] = ()) -> bool:
        """Check generated placement fields. Use evaluate for live mission and runtime admission."""
        self._index_inventory()
        vessels, unknown = self._derived_vessels(profile)
        return not self._binding_reasons(plan, profile, _validated_crew(crew), vessels, unknown)

    def _binding_reasons(self, plan: ExecutionPlan, profile: InferenceProfile, crew: tuple[str, ...],
                         vessels: list[str], unknown: list[str]) -> list[str]:
        reasons = []
        if not profile.id.strip() or plan.inference_profile_id != profile.id:
            reasons.append("plan/profile identity mismatch")
        if tuple(plan.crew) != crew:
            reasons.append("plan crew differs from mission requirements")
        if not isinstance(plan.mode, ExecutionMode) or plan.mode not in self._modes(profile, vessels):
            reasons.append("mode is outside generated placements")
        if (profile.participating_resources != plan.resources or not plan.resources
                or len(set(plan.resources)) != len(plan.resources)):
            reasons.append("plan/profile resource pairing mismatch")
        if unknown:
            reasons.append("unknown participating resource: " + ", ".join(sorted(set(unknown))))
        if plan.vessels != vessels:
            reasons.append("plan/profile vessel ownership mismatch")
        if plan.mode is ExecutionMode.LOCAL and len(vessels) != 1:
            reasons.append("LOCAL mode requires exactly one vessel")
        return reasons

    def _validation(self, profile: InferenceProfile, now: datetime) -> ProfileValidation | None:
        runtime = self.current_runtimes.get(profile.runtime_id)
        if runtime is None or not (runtime.version or runtime.build_id):
            return None
        matches = [v for v in self.validations if v.runtime == runtime and v.matches(profile, as_of=now)
                   and not (v.provenance == "simulated" and (v.hardware_fingerprint or self._requires_binding(profile)))
                   and self._hardware_matches(profile, v.hardware_fingerprint)]
        # Contradictory or repeated validations need an explicit reconciliation
        # policy. Collection order cannot silently decide certification.
        unique = {json.dumps(v.model_dump(mode="json"), sort_keys=True, allow_nan=False): v for v in matches}
        return next(iter(unique.values())) if len(unique) == 1 else None

    def _evidence(self, mission: MissionRequirements, plan: ExecutionPlan, profile: InferenceProfile, now: datetime) -> BenchmarkObservation | None:
        runtime = self.current_runtimes.get(profile.runtime_id)
        if runtime is None or mission.workload is None or mission.evidence_not_before is None:
            return None
        cutoff = mission.evidence_not_before
        if cutoff.tzinfo is None:
            return None
        comparable = [b for b in self.benchmarks if
                      self._compatible_observation(b, mission, plan, profile, runtime)
                      and evidence_is_fresh(b.timestamp, cutoff, now=now) and self._valid_metrics(b)]
        # No scientific aggregation/sample policy is implied by storage order.
        # Multiple records retain uncertainty until a caller defines that policy.
        unique = {json.dumps(b.model_dump(mode="json", exclude={"id"}), sort_keys=True, allow_nan=False): b for b in sorted(comparable, key=lambda b: b.id)}
        if len(unique) == 1:
            return next(iter(unique.values()))
        if len(unique) > 1 and self.policy.evidence == "conservative":
            return min(unique.values(), key=lambda b: (self._throughput(b), b.id))
        return None

    @staticmethod
    def _throughput(benchmark: BenchmarkObservation) -> float:
        """The metric a plan is ranked by (prefill for prompt-only workloads, otherwise decode); finite once validated."""
        prompt_only = benchmark.workload.prompt_tokens and not benchmark.workload.output_tokens
        value = benchmark.prefill_tps if prompt_only else benchmark.decode_tps
        return float("inf") if value is None else value

    # Live selection needs a known cache condition. The offline matrix reader
    # may describe observed throughput within an uncontrolled-cache cohort.
    _historical_replay = False

    def _compatible_observation(self, benchmark: BenchmarkObservation, mission: MissionRequirements, plan: ExecutionPlan, profile: InferenceProfile, runtime: RuntimeIdentity) -> bool:
        return (benchmark.profile.identity == profile.identity and benchmark.plan_mode is plan.mode
                and benchmark.resources == plan.resources
                and self._hardware_matches(profile, benchmark.hardware_fingerprint)
                and benchmark.matches_workload(mission.workload, historical_replay=self._historical_replay)
                and benchmark.runtime == runtime and benchmark.error is None
                and benchmark.provenance == "measured" and benchmark.placement_evidence is None)

    @staticmethod
    def _valid_metrics(benchmark: BenchmarkObservation) -> bool:
        metrics = [benchmark.load_seconds, benchmark.ttft_seconds, benchmark.prefill_tps,
                   benchmark.decode_tps, benchmark.power_watts]
        metrics.extend(benchmark.residency_mib.values())
        metrics.extend(benchmark.utilization.values())
        metrics.extend(value for value in benchmark.network.values() if isinstance(value, (int, float)))
        metric = benchmark.prefill_tps if benchmark.workload.prompt_tokens and not benchmark.workload.output_tokens else benchmark.decode_tps
        return metric is not None and all(value is None or (math.isfinite(value) and value >= 0) for value in metrics)

    def _evidence_assessment(self, mission: MissionRequirements, plan: ExecutionPlan,
                             profile: InferenceProfile, now: datetime) -> list[dict[str, str]]:
        runtime = self.current_runtimes.get(profile.runtime_id)
        result = []
        for observation in sorted(self.benchmarks, key=lambda value: value.id):
            if observation.profile.id != profile.id:
                continue
            if runtime is None or mission.workload is None or mission.evidence_not_before is None:
                reason = "missing-comparison-context"
            elif observation.error is not None:
                reason = "failed-observation"
            elif observation.provenance != "measured":
                reason = "unmeasured-provenance"
            elif observation.placement_evidence == "unverified":
                reason = "placement-unverified"
            elif not self._hardware_matches(profile, observation.hardware_fingerprint):
                reason = "hardware-identity-mismatch"
            elif not self._compatible_observation(observation, mission, plan, profile, runtime):
                reason = "identity-or-workload-mismatch"
            elif not evidence_is_fresh(observation.timestamp, mission.evidence_not_before, now=now):
                reason = "stale-or-invalid-time"
            elif not self._valid_metrics(observation):
                reason = "invalid-metrics"
            else:
                reason = "comparable"
            result.append({"observation_id": observation.id, "observation_sha256": hashlib.sha256(
                observation.model_dump_json().encode("utf-8")).hexdigest(), "reason": reason})
        return result

    def evaluate(self, mission: MissionRequirements, plan: ExecutionPlan, profile: InferenceProfile, *, include_evidence_assessment: bool = False) -> CandidateResult:
        self._index_inventory()
        return self._evaluate_at(mission, plan, profile, self.now, include_evidence_assessment)

    def _runtime_reasons(self, mission: MissionRequirements, profile: InferenceProfile, now: datetime) -> list[str]:
        validation = self._validation(profile, now)
        if validation is None:
            return ["no runtime feasibility validation"]
        if validation.state is ValidationState.UNSUPPORTED:
            return [f"runtime profile unsupported: {validation.rationale}"]
        if validation.state is ValidationState.UNKNOWN and not mission.allow_unknown_runtime:
            return [f"runtime profile unknown outside exploration policy: {validation.rationale}"]
        return []

    def _evaluate_at(self, mission: MissionRequirements, plan: ExecutionPlan, profile: InferenceProfile,
                     now: datetime, include_evidence_assessment: bool) -> CandidateResult:
        reasons = self._runtime_reasons(mission, profile, now)
        reasons.extend(self._placement_reasons(mission, plan, profile, now))
        eligible = not reasons
        evidence = self._evidence(mission, plan, profile, now) if eligible else None
        if evidence is None: reasons.append("no comparable benchmark evidence; uncertainty retained")
        uses_preemptible = any(
            (self.vessels_by_id.get(vessel_id) is not None)
            and self.vessels_by_id[vessel_id].lease is not None
            and self.vessels_by_id[vessel_id].lease.preemptible
            for vessel_id in plan.vessels
        )
        preemption_penalty = int(mission.preemption_policy == "prefer" and not uses_preemptible)
        assessment = self._evidence_assessment(mission, plan, profile, now) if include_evidence_assessment else []
        if evidence is None:
            for item in assessment:
                if item["reason"] == "comparable":
                    item["reason"] = "comparable-unresolved"
        return CandidateResult(
            plan,
            eligible,
            reasons,
            evidence,
            preemption_penalty,
            evidence_assessment=assessment,
            decision_time=now,
            profile_identity=profile.identity,
            hardware_fingerprint=self._hardware(profile),
        )

    def _placement_reasons(self, mission: MissionRequirements, plan: ExecutionPlan, profile: InferenceProfile,
                           now: datetime) -> list[str]:
        actual_vessels, unknown_resources = self._derived_vessels(profile)
        reasons = self._binding_reasons(plan, profile, mission.crew, actual_vessels, unknown_resources)
        if not mission.required_resources <= set(plan.resources):
            reasons.append("required resource placement missing")
        if not mission.safety_ok: reasons.append("hard safety constraint failed")
        if not mission.cooperation_ok: reasons.append("hard cooperation-integrity constraint failed")
        if plan.mode not in mission.allow_modes: reasons.append("mode is outside mission constraints")
        reasons.extend(self._lease_reasons(mission, plan, now))
        memory_issue = self._memory_issue(mission, plan, profile)
        if memory_issue is not None:
            reasons.append(memory_issue)
        if self.placements is not None or self.headroom_max_age is not None:
            matching = [report for report in self.placements or () if report.profile_id == profile.id]
            if len(matching) != 1:
                reasons.append("missing or ambiguous physical memory placement")
            else:
                reasons.extend(check_placement(matching[0], profile, self.current_runtimes.get(profile.runtime_id),
                                               self.vessels, as_of=now, max_age=self.headroom_max_age))
        missing_edges = self._missing_synchronous_links(mission, plan, profile, actual_vessels)
        if missing_edges:
            edge_text = ", ".join(f"{u}<->{v}" for u, v in missing_edges)
            reasons.append(f"synchronous cross-node execution requires measured acceptable direct Tailscale path ({edge_text})")
        return reasons

    def _lease_reasons(self, mission: MissionRequirements, plan: ExecutionPlan, now: datetime) -> list[str]:
        reasons: list[str] = []
        missing = [vessel_id for vessel_id in plan.vessels if vessel_id not in self.vessels_by_id]
        if missing:
            reasons.append("planned vessel is unavailable")
        for vessel_id in plan.vessels:
            vessel = self.vessels_by_id.get(vessel_id)
            if vessel is None or vessel.lease is None:
                continue
            if not vessel.lease.active(now):
                reasons.append(f"resource lease for vessel {vessel_id} is expired or not yet active")
            if mission.preemption_policy == "forbid" and vessel.lease.preemptible:
                reasons.append(f"preemptible resource is forbidden for vessel {vessel_id}")
        return reasons

    @staticmethod
    def _requires_synchronous_cross_node(
        mission: MissionRequirements,
        plan: ExecutionPlan,
        profile: InferenceProfile,
        vessels: list[str],
    ) -> bool:
        if len(vessels) <= 1:
            return False
        return (
            plan.mode is ExecutionMode.PIPELINE
            or mission.requires_synchronous_cross_node
            or profile.synchronous_cross_node is True
        )

    def _missing_synchronous_links(
        self,
        mission: MissionRequirements,
        plan: ExecutionPlan,
        profile: InferenceProfile,
        vessels: list[str],
    ) -> list[tuple[str, str]]:
        if not self._requires_synchronous_cross_node(mission, plan, profile, vessels):
            return []
        missing: list[tuple[str, str]] = []
        for u, v in itertools.combinations(sorted(set(vessels)), 2):
            matching = [link for link in self.links if {link.source, link.target} == {u, v}]
            if not any(
                link.kind == "tailscale"
                and link.direct is True
                and link.path == "direct"
                and link.measured is True
                for link in matching
            ):
                missing.append((u, v))
        return missing

    def _memory_issue(self, mission: MissionRequirements, plan: ExecutionPlan, profile: InferenceProfile) -> str | None:
        # Do not sum RAM/VRAM: a profile names participating resources and the
        # runtime validates its placement. This only checks a single named
        # capacity requirement; split/offload profiles express their own
        # placement in `options` and are validated by their runtime adapter.
        capacities = [self.resources[r].capacity_mib() for r in plan.resources if r in self.resources]
        known = [capacity for capacity in capacities if capacity is not None]
        # Repeated requirements are simultaneous lower bounds, so the largest
        # normalized bound wins independently of ordering (never a sum).
        required = max([c.as_mib() for c in profile.requirements if c.kind == "memory"] + [mission.minimum_memory_mib])
        if not required:
            return None
        if not known:
            return "named resource memory capacity unknown"
        return "profile requirements exceed named resource capacity" if max(known) < required else None

    def rank(self, candidates: Iterable[CandidateResult]) -> list[CandidateResult]:
        """Deterministically rank candidates in a single pass.

        Eligible candidates are ordered by ``(-measured, preemption_penalty,
        -continuity, -throughput)`` with deterministic lexical ``plan_id``
        tie-breaking. Ineligible candidates always sort after eligible ones.
        """
        items = list(candidates)
        for result in items:
            if not result.eligible:
                result.rank = None
                continue
            measured = int(result.evidence is not None and result.evidence.provenance == "measured")
            continuity = int(result.plan.mode is not ExecutionMode.PIPELINE)
            evidence = result.evidence
            throughput = (
                evidence.prefill_tps
                if evidence.workload.prompt_tokens and not evidence.workload.output_tokens
                else evidence.decode_tps
            ) if evidence else None
            efficiency = -(throughput or 0.0)
            result.rank = (-measured, result.preemption_penalty, -continuity, efficiency)
        ineligible_rank = (1, 1, 1, float("inf"))
        mode_order = {mode: index for index, mode in enumerate(self.policy.tie_break_modes or ())}
        unlisted = len(mode_order)
        return sorted(
            items,
            key=lambda c: (
                not c.eligible,
                c.rank if c.eligible and c.rank is not None else ineligible_rank,
                mode_order.get(c.plan.mode, unlisted),
                c.plan.plan_id,
            ),
        )
    def candidates(self, mission: MissionRequirements, profiles: Iterable[InferenceProfile], *, include_evidence_assessment: bool = False) -> tuple[list[CandidateResult], dict[str, InferenceProfile]]:
        """Evaluate and rank a single, validated profile set for selection policies."""
        profiles_by_id: dict[str, InferenceProfile] = {}
        for profile in profiles:
            earlier = profiles_by_id.setdefault(profile.id, profile)
            if earlier.identity != profile.identity:
                raise ValueError(f"duplicate profile id with different definitions: {profile.id!r}")
        now = self.now
        candidates = [
            self._evaluate_at(mission, plan, profiles_by_id[plan.inference_profile_id], now, include_evidence_assessment)
            for plan in self.generate(profiles_by_id.values(), crew=mission.crew)
        ]
        ranked = self.rank(candidates)
        if not any(c.eligible for c in ranked): raise ValueError("no eligible plan: " + "; ".join(r for c in ranked for r in c.reasons))
        return ranked, profiles_by_id

    def select(self, mission: MissionRequirements, profiles: Iterable[InferenceProfile]) -> CandidateResult:
        ranked, _ = self.candidates(mission, profiles)
        winner = next(c for c in ranked if c.eligible)
        winner.tied_with = [c.plan.plan_id for c in ranked if c.eligible and c is not winner and c.rank == winner.rank]
        return winner
