"""Versioned bottleneck detector over stratified ``coding-leaf-v1`` cohort evidence.

Implements Astra 6.3's six deterministic detection rules:
1. ``public_green_independent_red`` — >=3 cases within >=10 comparable assignments -> Add deterministic boundary examples
2. ``repeated_green_checks``        — >=3 eligible shadow triggers with material continuation -> E2.1 shadow versus enabled
3. ``missing_symbol_or_syntax``     — >=3 independently identified syntax/symbol failures -> Static diagnostics before repair
4. ``context_exhaustion``           — >=10% of >=20 assignments -> Direct versus deterministic packing
5. ``memory_pressure``              — Repeated low headroom or allocation failures -> Resident versus partial placement
6. ``low_useful_yield``             — High total cost per independently accepted change -> Narrow delegated task families

Stratification preserves exact technical identities and historical experimental arms separately. Offline ``E2.1-replay``
observations never count as independent assignments. Findings are deterministically ranked by measured wasted wall time,
supported avoidable frontier expense, and evidence coverage.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..events.integrity import ChainCheckpoint
from ..events.store import EventStore
from ..models import canonical_json
from .leaf_history import SourceRef, canonical_digest, sha256_bytes
from .leaf_metrics import (
    AttemptRecord,
    CohortKey,
    ReplayedDataset,
    RunRecord,
    replay_dataset,
)

DETECTOR_SCHEMA = "long-haul-leaf-bottlenecks/v1"
DETECTOR_VERSION = "astra-6.3-mvp-v1"

RuleId = Literal[
    "public_green_independent_red",
    "repeated_green_checks",
    "missing_symbol_or_syntax",
    "context_exhaustion",
    "memory_pressure",
    "low_useful_yield",
]

RULE_CATALOG: dict[RuleId, tuple[str, str]] = {
    "public_green_independent_red": ("Public-green, independent-red", "Add deterministic boundary examples"),
    "repeated_green_checks": ("Repeated green checks", "E2.1 shadow versus enabled"),
    "missing_symbol_or_syntax": ("Missing symbol or syntax", "Static diagnostics before repair"),
    "context_exhaustion": ("Context exhaustion", "Direct versus deterministic packing"),
    "memory_pressure": ("Memory pressure", "Resident versus partial placement"),
    "low_useful_yield": ("Low useful yield", "Narrow delegated task families"),
}


class DetectorThresholds(BaseModel):
    """Explicitly versioned MVP thresholds from Astra 6.3 Part 2 Section C."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pg_ir_min_cases: int = Field(default=3, ge=1)
    pg_ir_min_assignments: int = Field(default=10, ge=1)

    stop_min_triggers: int = Field(default=3, ge=1)
    stop_min_post_trigger_tokens: int = Field(default=64, ge=0)
    stop_min_post_trigger_requests: int = Field(default=1, ge=0)
    stop_min_post_trigger_wall_ms: int = Field(default=5_000, ge=0)
    stop_min_later_tool_calls: int = Field(default=2, ge=0)

    static_min_failures: int = Field(default=3, ge=1)

    context_min_assignments: int = Field(default=20, ge=1)
    context_min_rate_bps: int = Field(default=1_000, ge=1, le=10_000)  # 1000 bps = 10.00%

    memory_min_low_headroom_runs: int = Field(default=3, ge=1)
    memory_min_allocation_failures: int = Field(default=1, ge=1)
    low_vram_headroom_mib: int = Field(default=1_280, ge=0)
    low_ram_headroom_mib: int = Field(default=256, ge=0)

    yield_min_assignments: int = Field(default=8, ge=1)
    yield_max_wall_ms_per_accepted: int = Field(default=300_000, ge=1)
    yield_zero_acceptance_min_wall_ms: int = Field(default=300_000, ge=1)


DEFAULT_THRESHOLDS = DetectorThresholds()


class ConstituentCohort(BaseModel):
    """Exact stratified cohort contributing to a finding (never merges historical arms)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: str
    stratum: dict[str, str]
    assignments: int
    accepted: int
    trigger_count: int
    wasted_wall_ms: int
    run_ids: list[str]


class BottleneckFinding(BaseModel):
    """One ranked, provenance-backed bottleneck finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: str
    rank: int
    detector_version: str
    rule_id: RuleId
    signal: str
    candidate_experiment: str
    scope: Literal["exact_cohort", "comparable_cohort_group"]
    stratum: dict[str, str]
    comparable_assignments: int
    accepted_assignments: int
    trigger_count: int
    wasted_wall_ms: int
    avoidable_frontier_usd: float | None
    avoidable_frontier_tokens: int | None
    primary_failure_tag: str | None
    failure_tags: dict[str, int]
    triggering_run_ids: list[str]
    replay_trigger_run_ids: list[str]
    constituent_cohorts: list[ConstituentCohort]
    measurements: dict[str, Any]
    sources: list[dict[str, str]]


def _summarize_stratum(keys: Sequence[CohortKey]) -> dict[str, str]:
    fields = ("stage", "arm", "model", "runtime", "vessel", "profile", "protocol", "task_family")
    summary: dict[str, str] = {}
    for name in fields:
        distinct = {getattr(k, name) for k in keys}
        summary[name] = next(iter(distinct)) if len(distinct) == 1 else "multiple"
    return summary


def _collect_sources(runs: Sequence[RunRecord], extra_replays: Sequence[AttemptRecord] = ()) -> list[dict[str, str]]:
    refs: dict[tuple[str, str, str], SourceRef] = {}
    for run in runs:
        for ref in run.source_refs:
            refs[(ref.role, ref.name, ref.sha256)] = ref
    for rep in extra_replays:
        if rep.historical is not None:
            for ref in rep.historical.sources:
                refs[(ref.role, ref.name, ref.sha256)] = ref
    return [refs[k].model_dump(mode="json") for k in sorted(refs)]


def _avoidable_frontier_cost(runs: Sequence[RunRecord]) -> tuple[float | None, int | None]:
    """Supported avoidable frontier expense from negative counterfactual savings on triggering runs."""
    usd_losses: list[float] = []
    tok_losses: list[int] = []
    has_usd_baseline = False
    has_tok_baseline = False
    for run in runs:
        cf = run.counterfactual
        if cf.baseline_digest is None:
            continue
        if cf.frontier_usd_saved is not None:
            has_usd_baseline = True
            if cf.frontier_usd_saved < 0:
                usd_losses.append(-cf.frontier_usd_saved)
        if cf.frontier_tokens_saved is not None:
            has_tok_baseline = True
            if cf.frontier_tokens_saved < 0:
                tok_losses.append(-cf.frontier_tokens_saved)
    usd = round(sum(usd_losses), 6) if has_usd_baseline else None
    tok = sum(tok_losses) if has_tok_baseline else None
    return usd, tok


def _primary_tag(tag_counts: Counter[str]) -> str | None:
    if not tag_counts:
        return None
    non_unknown = {k: v for k, v in tag_counts.items() if k != "unknown"}
    pool = non_unknown if non_unknown else dict(tag_counts)
    return min(pool.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _build_constituents(
    runs: Sequence[RunRecord],
    triggered_ids: set[str],
    wasted_by_run: dict[str, int],
) -> list[ConstituentCohort]:
    by_key: dict[CohortKey, list[RunRecord]] = defaultdict(list)
    for run in runs:
        by_key[run.key].append(run)
    out: list[ConstituentCohort] = []
    for key in sorted(by_key):
        c_runs = sorted(by_key[key], key=lambda r: r.run_id)
        t_runs = [r for r in c_runs if r.run_id in triggered_ids]
        out.append(
            ConstituentCohort(
                cohort_id=key.cohort_id,
                stratum=key.as_dict(),
                assignments=len(c_runs),
                accepted=sum(1 for r in c_runs if r.accepted),
                trigger_count=len(t_runs),
                wasted_wall_ms=sum(wasted_by_run.get(r.run_id, 0) for r in t_runs),
                run_ids=[r.run_id for r in c_runs],
            )
        )
    return out


@dataclass(frozen=True)
class _FindingEvidence:
    """The runs and measurements that support one detector finding."""

    runs: Sequence[RunRecord]
    triggered_runs: Sequence[RunRecord]
    wasted_by_run: dict[str, int]
    tag_counts: Counter[str]
    measurements: dict[str, Any]
    replay_triggers: Sequence[AttemptRecord] = ()
    trigger_count_override: int | None = None


def _make_finding(
    cutoff: dict[str, Any],
    thresholds: DetectorThresholds,
    rule_id: RuleId,
    scope: Literal["exact_cohort", "comparable_cohort_group"],
    evidence: _FindingEvidence,
) -> dict[str, Any]:
    runs, triggered_runs = evidence.runs, evidence.triggered_runs
    wasted_by_run, tag_counts = evidence.wasted_by_run, evidence.tag_counts
    replay_triggers, trigger_count_override = evidence.replay_triggers, evidence.trigger_count_override
    measurements = evidence.measurements
    ordered_runs = sorted(runs, key=lambda r: r.run_id)
    ordered_trig = sorted(triggered_runs, key=lambda r: r.run_id)
    trig_ids = [r.run_id for r in ordered_trig]
    replay_ids = sorted(r.run_id for r in replay_triggers)
    keys = sorted({r.key for r in ordered_runs})
    stratum = _summarize_stratum(keys)
    constituents = _build_constituents(ordered_runs, set(trig_ids), wasted_by_run)
    wasted_ms = sum(wasted_by_run.get(r.run_id, 0) for r in ordered_trig)
    avoidable_usd, avoidable_tok = _avoidable_frontier_cost(ordered_trig)
    signal, experiment = RULE_CATALOG[rule_id]
    trigger_count = trigger_count_override if trigger_count_override is not None else len(ordered_trig)

    identity_material = {
        "detector_version": DETECTOR_VERSION,
        "thresholds": thresholds.model_dump(mode="json"),
        "cutoff": cutoff,
        "rule_id": rule_id,
        "scope": scope,
        "cohort_ids": [c.cohort_id for c in constituents],
        "triggering_run_ids": trig_ids,
        "replay_trigger_run_ids": replay_ids,
    }
    return {
        "finding_id": canonical_digest(identity_material),
        "detector_version": DETECTOR_VERSION,
        "rule_id": rule_id,
        "signal": signal,
        "candidate_experiment": experiment,
        "scope": scope,
        "stratum": stratum,
        "comparable_assignments": len(ordered_runs),
        "accepted_assignments": sum(1 for r in ordered_runs if r.accepted),
        "trigger_count": trigger_count,
        "wasted_wall_ms": wasted_ms,
        "avoidable_frontier_usd": avoidable_usd,
        "avoidable_frontier_tokens": avoidable_tok,
        "primary_failure_tag": _primary_tag(tag_counts),
        "failure_tags": dict(sorted(tag_counts.items())),
        "triggering_run_ids": trig_ids,
        "replay_trigger_run_ids": replay_ids,
        "constituent_cohorts": [c.model_dump(mode="json") for c in constituents],
        "measurements": measurements,
        "sources": _collect_sources(ordered_runs, replay_triggers),
    }


def _is_pg_ir(run: RunRecord) -> bool:
    return run.final_public == "PASS" and run.final_independent == "FAIL"


def _eval_pg_ir(
    runs: Sequence[RunRecord],
    *,
    scope: Literal["exact_cohort", "comparable_cohort_group"],
    cutoff: dict[str, Any],
    thresholds: DetectorThresholds,
) -> dict[str, Any] | None:
    if len(runs) < thresholds.pg_ir_min_assignments:
        return None
    trig = [r for r in runs if _is_pg_ir(r)]
    if len(trig) < thresholds.pg_ir_min_cases:
        return None
    tags = Counter(t for r in trig for t in r.terminal_failure_tags)
    wasted = {r.run_id: (r.wall_ms or 0) for r in trig}
    measurements = {
        "public_green_independent_red_runs": len(trig),
        "comparable_assignments": len(runs),
        "rate": round(len(trig) / len(runs), 6),
        "boundary_failures": tags.get("boundary", 0),
        "timeout_failures": tags.get("timeout", 0),
    }
    return _make_finding(
        cutoff,
        thresholds,
        "public_green_independent_red",
        scope,
        _FindingEvidence(
            runs=runs,
            triggered_runs=trig,
            wasted_by_run=wasted,
            tag_counts=tags,
            measurements=measurements,
        ),
    )


def _material_live_shadow_trigger(att: AttemptRecord, thresholds: DetectorThresholds) -> bool:
    v = att.verification
    if v.stop_mode != "shadow" or not v.triggered:
        return False
    return (
        (v.post_trigger_generation_tokens or 0) >= thresholds.stop_min_post_trigger_tokens
        or (v.post_trigger_requests or 0) >= thresholds.stop_min_post_trigger_requests
        or (v.post_trigger_wall_ms or 0) >= thresholds.stop_min_post_trigger_wall_ms
    )


def _material_replay_shadow_trigger(rep: AttemptRecord, thresholds: DetectorThresholds) -> bool:
    v = rep.verification
    if not v.triggered:
        return False
    detail = rep.historical.detail if rep.historical is not None else {}
    later_tools = detail.get("later_tool_calls")
    tools_count = later_tools if isinstance(later_tools, int) and not isinstance(later_tools, bool) else 0
    return (
        (v.post_trigger_wall_ms or 0) >= thresholds.stop_min_post_trigger_wall_ms
        or tools_count >= thresholds.stop_min_later_tool_calls
    )


def _live_shadow_triggers(
    runs: Sequence[RunRecord], thresholds: DetectorThresholds
) -> tuple[list[RunRecord], dict[str, int], int, int]:
    """Runs with a material live shadow trigger, their wasted wall time, and post-trigger tokens and requests."""
    live_trig_runs: list[RunRecord] = []
    wasted: dict[str, int] = {}
    post_tokens = 0
    post_requests = 0
    for run in runs:
        atts = [a for a in run.attempts.values() if _material_live_shadow_trigger(a, thresholds)]
        if atts:
            live_trig_runs.append(run)
            wasted[run.run_id] = sum(a.verification.post_trigger_wall_ms or 0 for a in atts)
            post_tokens += sum(a.verification.post_trigger_generation_tokens or 0 for a in atts)
            post_requests += sum(a.verification.post_trigger_requests or 0 for a in atts)
    return live_trig_runs, wasted, post_tokens, post_requests


def _eligible_replays(
    runs: Sequence[RunRecord],
    replays: Sequence[AttemptRecord],
    live_ids: set[str],
    thresholds: DetectorThresholds,
) -> list[AttemptRecord]:
    """Material replay triggers whose origin run is in this cohort and has no live trigger of its own."""
    run_ids = {r.run_id for r in runs}
    eligible: list[AttemptRecord] = []
    for rep in replays:
        origin = rep.historical.replay_of_run_id if rep.historical is not None else None
        if origin is None or origin not in run_ids or origin in live_ids:
            continue
        if _material_replay_shadow_trigger(rep, thresholds):
            eligible.append(rep)
    return eligible


def _later_tool_calls(rep: AttemptRecord) -> int:
    detail = rep.historical.detail if rep.historical is not None else {}
    value = detail.get("later_tool_calls")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _eval_repeated_green(
    runs: Sequence[RunRecord],
    replays: Sequence[AttemptRecord],
    *,
    scope: Literal["exact_cohort", "comparable_cohort_group"],
    cutoff: dict[str, Any],
    thresholds: DetectorThresholds,
) -> dict[str, Any] | None:
    live_trig_runs, wasted, post_tokens, post_requests = _live_shadow_triggers(runs, thresholds)
    eligible_replays = _eligible_replays(runs, replays, {r.run_id for r in live_trig_runs}, thresholds)

    total_triggers = len(live_trig_runs) + len(eligible_replays)
    if total_triggers < thresholds.stop_min_triggers:
        return None

    replay_wall_ms = sum(r.verification.post_trigger_wall_ms or 0 for r in eligible_replays)
    replay_tools = sum(_later_tool_calls(r) for r in eligible_replays)
    tags = Counter(t for r in live_trig_runs for t in r.terminal_failure_tags)
    measurements = {
        "eligible_shadow_triggers": total_triggers,
        "live_shadow_triggers": len(live_trig_runs),
        "replay_shadow_triggers": len(eligible_replays),
        "replay_counts_as_assignment": False,
        "live_post_trigger_wall_ms": sum(wasted.values()),
        "live_post_trigger_generation_tokens": post_tokens,
        "live_post_trigger_requests": post_requests,
        "replay_upper_bound_post_trigger_wall_ms": replay_wall_ms,
        "replay_post_trigger_tool_calls": replay_tools,
    }
    return _make_finding(
        cutoff,
        thresholds,
        "repeated_green_checks",
        scope,
        _FindingEvidence(
            runs=runs,
            triggered_runs=live_trig_runs,
            wasted_by_run=wasted,
            tag_counts=tags,
            measurements=measurements,
            replay_triggers=eligible_replays,
            trigger_count_override=total_triggers,
        ),
    )


def _has_static_failure(run: RunRecord) -> set[str]:
    found: set[str] = set()
    for att in run.attempts.values():
        if att.verification.independent == "FAIL" or att.verification.public == "FAIL":
            found |= set(att.verification.failure_tags) & {"syntax", "hallucinated-symbol"}
    found |= set(run.terminal_failure_tags) & {"syntax", "hallucinated-symbol"}
    return found


def _eval_missing_symbol_or_syntax(
    runs: Sequence[RunRecord],
    *,
    scope: Literal["exact_cohort", "comparable_cohort_group"],
    cutoff: dict[str, Any],
    thresholds: DetectorThresholds,
) -> dict[str, Any] | None:
    trig: list[RunRecord] = []
    tags: Counter[str] = Counter()
    for run in runs:
        matched = _has_static_failure(run)
        if matched:
            trig.append(run)
            for t in sorted(matched):
                tags[t] += 1
    if len(trig) < thresholds.static_min_failures:
        return None
    wasted = {r.run_id: (r.wall_ms or 0) for r in trig if not r.accepted}
    measurements = {
        "static_failure_runs": len(trig),
        "syntax_failures": tags.get("syntax", 0),
        "hallucinated_symbol_failures": tags.get("hallucinated-symbol", 0),
        "comparable_assignments": len(runs),
    }
    return _make_finding(
        cutoff,
        thresholds,
        "missing_symbol_or_syntax",
        scope,
        _FindingEvidence(
            runs=runs,
            triggered_runs=trig,
            wasted_by_run=wasted,
            tag_counts=tags,
            measurements=measurements,
        ),
    )


def _eval_context_exhaustion(
    runs: Sequence[RunRecord],
    *,
    scope: Literal["exact_cohort", "comparable_cohort_group"],
    cutoff: dict[str, Any],
    thresholds: DetectorThresholds,
) -> dict[str, Any] | None:
    known = [r for r in runs if r.context_exhausted is not None]
    if len(known) < thresholds.context_min_assignments:
        return None
    trig = [r for r in known if r.context_exhausted is True]
    if len(trig) * 10_000 < len(known) * thresholds.context_min_rate_bps:
        return None
    tags = Counter(t for r in trig for t in r.terminal_failure_tags)
    wasted = {r.run_id: (r.wall_ms or 0) for r in trig if not r.accepted}
    measurements = {
        "context_known_assignments": len(known),
        "context_exhausted_runs": len(trig),
        "exhaustion_rate": round(len(trig) / len(known), 6),
    }
    return _make_finding(
        cutoff,
        thresholds,
        "context_exhaustion",
        scope,
        _FindingEvidence(
            runs=known,
            triggered_runs=trig,
            wasted_by_run=wasted,
            tag_counts=tags,
            measurements=measurements,
        ),
    )


def _is_allocation_or_resource_failure(run: RunRecord) -> bool:
    return run.allocation_failure is True or "resource" in run.terminal_failure_tags


def _has_low_headroom(run: RunRecord, thresholds: DetectorThresholds) -> bool:
    return (run.min_free_vram_mib is not None and run.min_free_vram_mib <= thresholds.low_vram_headroom_mib) or (
        run.min_free_ram_mib is not None and run.min_free_ram_mib <= thresholds.low_ram_headroom_mib
    )


def _is_memory_pressured(run: RunRecord, thresholds: DetectorThresholds) -> bool:
    return _is_allocation_or_resource_failure(run) or _has_low_headroom(run, thresholds)


def _min_known(runs: Sequence[RunRecord], attr: str) -> int | None:
    values = [value for value in (getattr(r, attr) for r in runs) if value is not None]
    return min(values) if values else None


def _eval_memory_pressure(
    runs: Sequence[RunRecord],
    *,
    scope: Literal["exact_cohort", "comparable_cohort_group"],
    cutoff: dict[str, Any],
    thresholds: DetectorThresholds,
) -> dict[str, Any] | None:
    alloc_runs = [r for r in runs if _is_allocation_or_resource_failure(r)]
    low_headroom = [r for r in runs if _has_low_headroom(r, thresholds)]
    if (
        len(alloc_runs) < thresholds.memory_min_allocation_failures
        and len(low_headroom) < thresholds.memory_min_low_headroom_runs
    ):
        return None
    trig = [r for r in runs if _is_memory_pressured(r, thresholds)]
    tags = Counter(t for r in trig for t in r.terminal_failure_tags)
    wasted = {r.run_id: (r.wall_ms or 0) for r in trig if not r.accepted}
    measurements = {
        "allocation_or_resource_failure_runs": len(alloc_runs),
        "low_headroom_runs": len(low_headroom),
        "min_observed_free_vram_mib": _min_known(trig, "min_free_vram_mib"),
        "min_observed_free_ram_mib": _min_known(trig, "min_free_ram_mib"),
    }
    return _make_finding(
        cutoff,
        thresholds,
        "memory_pressure",
        scope,
        _FindingEvidence(
            runs=runs,
            triggered_runs=trig,
            wasted_by_run=wasted,
            tag_counts=tags,
            measurements=measurements,
        ),
    )


def _yield_triggers(
    runs: Sequence[RunRecord], failed_runs: Sequence[RunRecord], thresholds: DetectorThresholds
) -> tuple[list[RunRecord], dict[str, int]]:
    if failed_runs:
        return list(failed_runs), {r.run_id: (r.wall_ms or 0) for r in failed_runs}
    cap = thresholds.yield_max_wall_ms_per_accepted
    return list(runs), {r.run_id: max(0, (r.wall_ms or 0) - cap) for r in runs}


def _eval_low_useful_yield(
    runs: Sequence[RunRecord],
    *,
    scope: Literal["exact_cohort", "comparable_cohort_group"],
    cutoff: dict[str, Any],
    thresholds: DetectorThresholds,
) -> dict[str, Any] | None:
    if len(runs) < thresholds.yield_min_assignments:
        return None
    accepted = sum(1 for r in runs if r.accepted)
    total_wall = sum(r.wall_ms or 0 for r in runs)
    floor = thresholds.yield_zero_acceptance_min_wall_ms if accepted == 0 else (
        accepted * thresholds.yield_max_wall_ms_per_accepted
    )
    if total_wall < floor:
        return None

    failed_runs = [r for r in runs if not r.accepted]
    trig, wasted = _yield_triggers(runs, failed_runs, thresholds)

    tags = Counter(t for r in failed_runs for t in r.terminal_failure_tags)
    measurements = {
        "comparable_assignments": len(runs),
        "accepted_assignments": accepted,
        "acceptance_rate": round(accepted / len(runs), 6),
        "total_wall_ms": total_wall,
        "wall_ms_per_accepted": round(total_wall / accepted, 3) if accepted > 0 else None,
    }
    return _make_finding(
        cutoff,
        thresholds,
        "low_useful_yield",
        scope,
        _FindingEvidence(
            runs=runs,
            triggered_runs=trig,
            wasted_by_run=wasted,
            tag_counts=tags,
            measurements=measurements,
        ),
    )


def _replays_by_origin(dataset: ReplayedDataset) -> dict[str, list[AttemptRecord]]:
    replays_by_origin: dict[str, list[AttemptRecord]] = defaultdict(list)
    for rep in dataset.replays:
        if rep.historical is not None and rep.historical.replay_of_run_id is not None:
            replays_by_origin[rep.historical.replay_of_run_id].append(rep)
    return replays_by_origin


def _exact_cohort_findings(
    dataset: ReplayedDataset,
    thresholds: DetectorThresholds,
    replays_by_origin: dict[str, list[AttemptRecord]],
    covered_by_exact: dict[RuleId, set[str]],
) -> list[dict[str, Any]]:
    """Exact stratified cohort evaluation (stage, arm, model, runtime, vessel, profile, protocol, task_family)."""
    by_exact: dict[CohortKey, list[RunRecord]] = defaultdict(list)
    for run in dataset.runs:
        by_exact[run.key].append(run)

    findings: list[dict[str, Any]] = []
    for key in sorted(by_exact):
        c_runs = by_exact[key]
        c_replays = [rep for r in c_runs for rep in replays_by_origin.get(r.run_id, ())]
        scope_args = {"scope": "exact_cohort", "cutoff": dataset.cutoff, "thresholds": thresholds}
        candidates = [
            _eval_pg_ir(c_runs, **scope_args),
            _eval_repeated_green(c_runs, c_replays, **scope_args),
            _eval_missing_symbol_or_syntax(c_runs, **scope_args),
            _eval_context_exhaustion(c_runs, **scope_args),
            _eval_memory_pressure(c_runs, **scope_args),
            _eval_low_useful_yield(c_runs, **scope_args),
        ]
        for item in candidates:
            if item is not None:
                findings.append(item)
                covered_by_exact[item["rule_id"]].update(item["triggering_run_ids"])
                covered_by_exact[item["rule_id"]].update(item["replay_trigger_run_ids"])
    return findings


def _task_group_findings(
    dataset: ReplayedDataset,
    thresholds: DetectorThresholds,
    covered_by_exact: dict[RuleId, set[str]],
) -> list[dict[str, Any]]:
    """Comparable task-family groups (same runtime, vessel, task_family) when single arm cells are smaller."""
    by_task_group: dict[tuple[str, str, str], list[RunRecord]] = defaultdict(list)
    for run in dataset.runs:
        by_task_group[(run.key.runtime, run.key.vessel, run.key.task_family)].append(run)

    findings: list[dict[str, Any]] = []
    for group_key in sorted(by_task_group):
        g_runs = by_task_group[group_key]
        if len({r.key for r in g_runs}) <= 1:
            continue
        for rule_id, evaluator in (
            ("public_green_independent_red", _eval_pg_ir),
            ("missing_symbol_or_syntax", _eval_missing_symbol_or_syntax),
            ("context_exhaustion", _eval_context_exhaustion),
            ("low_useful_yield", _eval_low_useful_yield),
        ):
            unclaimed = [r for r in g_runs if r.run_id not in covered_by_exact[rule_id]]  # type: ignore[index]
            if not unclaimed:
                continue
            item = evaluator(g_runs, scope="comparable_cohort_group", cutoff=dataset.cutoff, thresholds=thresholds)
            if item is not None and not set(item["triggering_run_ids"]).issubset(covered_by_exact[rule_id]):  # type: ignore[index]
                findings.append(item)
    return findings


def _placement_group_findings(
    dataset: ReplayedDataset,
    thresholds: DetectorThresholds,
    covered_by_exact: dict[RuleId, set[str]],
) -> list[dict[str, Any]]:
    """Comparable placement-profile groups (same vessel, profile) for memory pressure."""
    by_placement: dict[tuple[str, str], list[RunRecord]] = defaultdict(list)
    for run in dataset.runs:
        by_placement[(run.key.vessel, run.key.profile)].append(run)

    findings: list[dict[str, Any]] = []
    for place_key in sorted(by_placement):
        p_runs = by_placement[place_key]
        if len({r.key for r in p_runs}) <= 1:
            continue
        item = _eval_memory_pressure(
            p_runs, scope="comparable_cohort_group", cutoff=dataset.cutoff, thresholds=thresholds
        )
        if item is not None and not set(item["triggering_run_ids"]).issubset(covered_by_exact["memory_pressure"]):
            findings.append(item)
    return findings


def _stop_rule_group_findings(
    dataset: ReplayedDataset,
    thresholds: DetectorThresholds,
    replays_by_origin: dict[str, list[AttemptRecord]],
    covered_by_exact: dict[RuleId, set[str]],
) -> list[dict[str, Any]]:
    """Comparable stop-rule evaluation groups (same runtime, vessel) for repeated green checks."""
    by_runtime_vessel: dict[tuple[str, str], list[RunRecord]] = defaultdict(list)
    for run in dataset.runs:
        has_stop_evidence = any(a.verification.stop_mode != "off" for a in run.attempts.values()) or (
            run.run_id in replays_by_origin
        )
        if has_stop_evidence:
            by_runtime_vessel[(run.key.runtime, run.key.vessel)].append(run)

    findings: list[dict[str, Any]] = []
    for rv_key in sorted(by_runtime_vessel):
        rv_runs = by_runtime_vessel[rv_key]
        if len({r.key for r in rv_runs}) <= 1:
            continue
        rv_replays = [rep for r in rv_runs for rep in replays_by_origin.get(r.run_id, ())]
        item = _eval_repeated_green(
            rv_runs, rv_replays, scope="comparable_cohort_group", cutoff=dataset.cutoff, thresholds=thresholds
        )
        if item is not None:
            trig_union = set(item["triggering_run_ids"]) | set(item["replay_trigger_run_ids"])
            if not trig_union.issubset(covered_by_exact["repeated_green_checks"]):
                findings.append(item)
    return findings


def detect_bottlenecks_from_dataset(
    dataset: ReplayedDataset,
    *,
    thresholds: DetectorThresholds = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    """Run all six versioned detection rules over stratified cohorts and rank findings deterministically."""
    replays_by_origin = _replays_by_origin(dataset)
    covered_by_exact: dict[RuleId, set[str]] = defaultdict(set)
    raw_findings = _exact_cohort_findings(dataset, thresholds, replays_by_origin, covered_by_exact)
    raw_findings += _task_group_findings(dataset, thresholds, covered_by_exact)
    raw_findings += _placement_group_findings(dataset, thresholds, covered_by_exact)
    raw_findings += _stop_rule_group_findings(dataset, thresholds, replays_by_origin, covered_by_exact)

    # Deterministic ranking: wasted wall time desc, avoidable frontier USD desc, trigger count desc,
    # comparable assignments desc, then rule_id & finding_id asc.
    raw_findings.sort(
        key=lambda f: (
            -f["wasted_wall_ms"],
            -(f["avoidable_frontier_usd"] if f["avoidable_frontier_usd"] is not None else 0.0),
            -f["trigger_count"],
            -f["comparable_assignments"],
            f["rule_id"],
            f["finding_id"],
        )
    )

    ranked = [
        BottleneckFinding(rank=index, **finding).model_dump(mode="json")
        for index, finding in enumerate(raw_findings, start=1)
    ]

    report: dict[str, Any] = {
        "schema": DETECTOR_SCHEMA,
        "detector_version": DETECTOR_VERSION,
        "cutoff": dataset.cutoff,
        "thresholds": thresholds.model_dump(mode="json"),
        "finding_count": len(ranked),
        "findings": ranked,
    }
    report["report_digest"] = canonical_digest(report)
    return report


def detect_bottlenecks(
    store: EventStore,
    *,
    anchor: ChainCheckpoint | None = None,
    thresholds: DetectorThresholds = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    """Replay an anchored ``EventStore`` prefix and detect ranked coding-leaf bottlenecks."""
    return detect_bottlenecks_from_dataset(replay_dataset(store, anchor=anchor), thresholds=thresholds)


def canonical_bottlenecks_bytes(report: dict[str, Any]) -> bytes:
    return (canonical_json(report) + "\n").encode("utf-8")


def bottlenecks_report_digest(report: dict[str, Any]) -> str:
    return sha256_bytes(canonical_bottlenecks_bytes(report))
