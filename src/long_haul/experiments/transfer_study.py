"""Rotate whole-vessel holdouts over frozen calibration and evaluation pairs."""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from statistics import mean
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..benchmarks import BenchmarkObservation, BenchmarkStore, Workload
from ..models import (
    ExecutionMode,
    InferenceProfile,
    ModelArtifact,
    Resource,
    Vessel,
    canonical_json,
    resource_owners,
)
from ..runtime import RuntimeIdentity
from .transfer import TransferView, freeze_transfer_view

POLICIES = ("cold", "hardware-neighbor", "target-only", "source-informed")


class _Design(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ObservationPair(_Design):
    vessel: str
    arm: str
    calibration_id: str
    evaluation_id: str


class Group(_Design):
    id: str
    workload: Workload
    baseline: str
    calibration_budget: int = Field(strict=True, ge=0, le=32)
    pairs: tuple[ObservationPair, ...] = Field(min_length=4, max_length=1024)


class TransferStudy(_Design):
    schema_version: Literal[1]
    provenance: Literal["simulated", "measured"]
    freeze_time: datetime
    vessels: tuple[Vessel, ...] = Field(min_length=2, max_length=32)
    groups: tuple[Group, ...] = Field(min_length=1, max_length=32)


def _validate_workload(group: Group):
    workload = group.workload
    if (not group.id.strip() or not workload.name.strip() or workload.cold is None
            or workload.prompt_tokens is None or workload.output_tokens is None
            or workload.prompt_tokens + workload.output_tokens == 0):
        raise ValueError("each workload needs token counts and a known cache condition")


def _validate_arms(group: Group, hosts: set[str]):
    arms = {pair.arm for pair in group.pairs}
    if len(arms) < 2 or group.baseline not in arms or any(not key.strip() for key in arms):
        raise ValueError("each group needs a fixed baseline and at least two candidate arms")
    if group.calibration_budget != len(arms):
        raise ValueError("one calibration per arm must fit the fixed calibration budget")
    expected = {(host, arm) for host in hosts for arm in arms}
    if len(group.pairs) != len(expected) or {(p.vessel, p.arm) for p in group.pairs} != expected:
        raise ValueError("all vessels must have exactly the same candidate arms")


def _validate_design(study: TransferStudy):
    resource_owners(study.vessels)
    hosts = {v.id for v in study.vessels}
    if study.freeze_time.utcoffset() is None:
        raise ValueError("freeze time must be timezone-aware")
    if len({group.id for group in study.groups}) != len(study.groups):
        raise ValueError("duplicate comparison group")
    ids = set()
    for group in study.groups:
        _validate_workload(group)
        _validate_arms(group, hosts)
        for pair in group.pairs:
            for key in (pair.calibration_id, pair.evaluation_id):
                if not key.strip() or key in ids:
                    raise ValueError("calibration and held-out IDs must be globally distinct")
                ids.add(key)


def _metric(row: BenchmarkObservation) -> float | None:
    value = row.decode_tps if row.workload.output_tokens else row.prefill_tps
    if row.error is not None or value is None or not math.isfinite(value) or value < 0:
        return None
    return value


def _local_resource(row, resources, pair):
    resource = resources.get(row.resources[0]) if len(row.resources) == 1 else None
    if (resource is None or resource[0] != pair.vessel or row.resources != row.profile.participating_resources
            or row.plan_mode is not ExecutionMode.LOCAL or row.placement_evidence is not None):
        raise ValueError(f"observation {row.id!r} outside the frozen comparison domain")
    return resource


def _check_row(study, group, pair, row, resources, *, calibration):
    resource = _local_resource(row, resources, pair)
    runtime = row.runtime
    if (not row.matches_workload(group.workload) or row.provenance != study.provenance
            or runtime is None or not runtime.version or not runtime.build_id or runtime.runtime_id != row.profile.runtime_id
            or not row.profile.artifact.revision or row.timestamp.utcoffset() is None
            or (row.timestamp <= study.freeze_time) != calibration):
        raise ValueError(f"observation {row.id!r} outside the frozen comparison domain")
    # Resource and profile names vary across hosts. Strategy, options, runtime,
    # artifact, requirements, mode and resource kind must agree within each arm.
    return canonical_json([resource[1].kind, runtime.model_dump(),
                           row.profile.model_dump(exclude={"id", "participating_resources"})])


def _memory_facts(view: TransferView) -> dict[str, float]:
    """Use a same-kind nominal memory distance only to choose a neighboring host."""
    facts = {}
    scales = {"MiB": 1, "GiB": 1024, "bytes": 1 / (1024 * 1024)}
    for host in view.stable_facts():
        for resource in host["resources"]:
            for capacity in resource["capacities"]:
                if capacity["kind"] == "memory":
                    facts[resource["id"]] = capacity["amount"] * scales[capacity["unit"]]
    return facts


def _nearest_vessel(memory, host_arms, arms, target):
    known_hosts = {host for host, _ in host_arms} - {target}
    distances = []
    for host in sorted(known_hosts):
        differences = []
        for arm in arms:
            a = memory.get(host_arms[target, arm].resources[0])
            b = memory.get(host_arms[host, arm].resources[0])
            if a is not None and b is not None and max(a, b) > 0:
                differences.append(abs(a - b) / max(a, b))
        if len(differences) == len(arms):
            distances.append((mean(differences), host))
    return min(distances)[1] if distances else None


def _predict(view, pairs, target, baseline):
    """Policy input deliberately contains no store, held-out ID, label or environment path."""
    source, calibration = view.observations()
    rows = {r.id: r for r in source + calibration}
    memory = _memory_facts(view)
    host_arms = {(host, arm): rows[key] for host, arm, key in pairs}
    arms = sorted({arm for _, arm, _ in pairs})
    neighbor = _nearest_vessel(memory, host_arms, arms, target)
    for policy in POLICIES:
        estimates, ranges = {}, {}
        if policy == "cold":
            yield policy, baseline, None, None, None
            continue
        sources = {"hardware-neighbor": [neighbor], "target-only": [target],
                   "source-informed": [target, neighbor]}[policy]
        for arm in arms:
            samples = [_metric(host_arms[host, arm]) for host in sources if host is not None]
            if len(samples) == len(sources) and None not in samples:
                estimates[arm] = mean(samples)
                if len(samples) > 1:
                    ranges[arm] = [min(samples), max(samples)]
        # No rescue by copying a missing observation from another host.
        chosen = None
        if len(estimates) == len(arms):
            ranked = sorted(arms, key=lambda arm: (-estimates[arm], arm))
            if estimates[ranked[0]] > estimates[ranked[1]]:
                chosen = ranked[0]
        yield policy, chosen, estimates.get(chosen), ranges.get(chosen), neighbor if neighbor in sources else None


def _visible_rows(study, group, view):
    source, calibration = view.observations()
    observed = {row.id: row for row in source + calibration}
    resources = {r.id: (v.id, r) for v in study.vessels for r in v.resources}
    identities = {}
    for pair in group.pairs:
        row = observed[pair.calibration_id]
        identity = _check_row(study, group, pair, row, resources, calibration=True)
        if identities.setdefault(pair.arm, identity) != identity:
            raise ValueError("incompatible artifact, strategy, resource kind or runtime across vessels")


def plan_transfer(study: TransferStudy, store: BenchmarkStore) -> list[dict]:
    """Commit all four policies per rotation using one exact view per vessel and workload."""
    _validate_design(study)
    decisions = []
    for group in study.groups:
        pairs = tuple(sorted((pair.vessel, pair.arm, pair.calibration_id) for pair in group.pairs))
        for target in sorted(v.id for v in study.vessels):
            source = tuple(key for host, _, key in pairs if host != target)
            calibration = tuple(key for host, _, key in pairs if host == target)
            view = freeze_transfer_view(store, vessels=study.vessels, target_vessel_id=target,
                                        source_ids=source, calibration_ids=calibration,
                                        calibration_budget=group.calibration_budget)
            _visible_rows(study, group, view)
            for policy, choice, estimate, interval, neighbor in _predict(view, pairs, target, group.baseline):
                decisions.append({
                    "group": group.id, "vessel": target, "policy": policy,
                    "choice": choice, "estimate_tps": estimate, "range_tps": interval, "neighbor": neighbor,
                    "view_digest": view.digest, "calibration_budget": group.calibration_budget,
                    "target_probes_used": len(calibration) if policy in {"target-only", "source-informed"} else 0,
                    "measurement_required": True,
                })
    return decisions


def _score(row, scores, baseline):
    value = scores.get(row["choice"])
    cold = scores[baseline]
    complete = None not in scores.values()
    regret = max(scores.values()) - value if complete and value is not None else None
    interval = row["range_tps"]
    return {**row, "observed_tps": value, "regret_tps": regret,
            "negative_transfer": value < cold if value is not None and cold is not None else None,
            "interval_contains_result": interval[0] <= value <= interval[1]
            if interval is not None and value is not None else None}


def _summary(rows: Iterable[dict]) -> dict:
    rows = list(rows)
    regret = [r["regret_tps"] for r in rows if r["regret_tps"] is not None]
    coverage = [r["interval_contains_result"] for r in rows if r["interval_contains_result"] is not None]
    negative = [r["negative_transfer"] for r in rows if r["negative_transfer"] is not None]
    return {"assigned": len(rows), "abstained": sum(r["choice"] is None for r in rows),
            "mean_regret_tps": mean(regret) if regret else None, "regret_count": len(regret),
            "range_coverage": mean(coverage) if coverage else None, "coverage_count": len(coverage),
            "negative_vs_cold": sum(negative), "comparable_to_cold": len(negative)}


def _held_out_scores(study, group, values, resources):
    failures = []
    scores = {v.id: {} for v in study.vessels}
    for pair in group.pairs:
        anchor = values[pair.calibration_id]
        if pair.evaluation_id not in values:
            raise ValueError("missing held-out observation, retain an explicit failure record")
        hidden = values[pair.evaluation_id]
        _check_row(study, group, pair, hidden, resources, calibration=False)
        if hidden.profile.identity != anchor.profile.identity or hidden.runtime != anchor.runtime:
            raise ValueError("evaluation profile or runtime differs from calibration")
        for item in (anchor, hidden):
            if _metric(item) is None:
                failures.append({"id": item.id, "reason": "failed" if item.error else "missing-or-invalid-metric"})
        scores[pair.vessel][pair.arm] = _metric(hidden)
    return scores, failures


def score_transfer(study: TransferStudy, store: BenchmarkStore, choices: list[dict]) -> tuple[dict, list[dict]]:
    if canonical_json(choices) != canonical_json(plan_transfer(study, store)):
        raise ValueError("choices do not match frozen view and policy assignments")
    values = {row.id: row for row in store.query()}
    resources = {r.id: (v.id, r) for v in study.vessels for r in v.resources}
    failures, outcomes, groups = [], [], {}
    for group in study.groups:
        scores, missing = _held_out_scores(study, group, values, resources)
        failures.extend(missing)
        rows = [_score(row, scores[row["vessel"]], group.baseline) for row in choices if row["group"] == group.id]
        outcomes.extend(rows)
        groups[group.id] = {policy: _summary(r for r in rows if r["policy"] == policy) for policy in POLICIES}
    return {"provenance": study.provenance, "eligible_for_dispatch": False, "groups": groups,
            "failed_observations": failures}, outcomes


def demo_transfer(store: BenchmarkStore) -> TransferStudy:
    """Synthetic prefill and decode exercise, including failed probes and negative transfer."""
    freeze = datetime(2026, 1, 1, tzinfo=UTC)
    vessels = tuple(Vessel(id=key, name=key, class_name="station", resources=[
        Resource(id=f"{key}-{arm}", kind=arm, memory_mb=capacity) for arm in ("cpu", "gpu")])
        for key, capacity in (("lab-a", 512), ("lab-b", 640), ("lab-c", 2048)))
    runtime = RuntimeIdentity(runtime_id="fixture", version="1", build_id="scripted")
    groups = []
    for name, output, samples in (
        ("decode", 32, (((10, 25), (30, 5)), ((12, 13), (27, 26)), ((35, 31), (None, None)))),
        ("prefill", 0, (((45, 44), (55, 57)), ((40, 39), (48, 53)), ((100, 110), (35, 36)))),
    ):
        workload = Workload(name=name, prompt_tokens=128, output_tokens=output, cold=False)
        pairs = []
        for vessel, rates in zip(vessels, samples, strict=True):
            for resource, series in zip(vessel.resources, rates, strict=True):
                profile = InferenceProfile(id=resource.id, strategy="resident", runtime_id=runtime.runtime_id,
                                           artifact=ModelArtifact(foundation="fixture", revision="1"),
                                           participating_resources=[resource.id])
                pair = ObservationPair(vessel=vessel.id, arm=resource.kind.value,
                                       calibration_id=f"{name}:{resource.id}:anchor",
                                       evaluation_id=f"{name}:{resource.id}:hidden")
                pairs.append(pair)
                for offset, key, rate in zip((-1, 1), (pair.calibration_id, pair.evaluation_id), series, strict=True):
                    store.append(BenchmarkObservation(
                        id=key, timestamp=freeze + timedelta(hours=offset), runtime=runtime, profile=profile,
                        plan_mode=ExecutionMode.LOCAL, resources=[resource.id], workload=workload,
                        provenance="simulated", decode_tps=rate if output else None,
                        prefill_tps=rate if not output else None, error="fixture timeout" if rate is None else None,
                    ))
        groups.append(Group(id=name, workload=workload, baseline="cpu", calibration_budget=2, pairs=tuple(pairs)))
    return TransferStudy(schema_version=1, provenance="simulated", freeze_time=freeze,
                         vessels=vessels, groups=tuple(groups))
