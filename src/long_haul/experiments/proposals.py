"""Deterministic source-owned proposal synthesizer for the Long Haul Experiment Engine.

Converts ranked bottleneck findings and cohort metrics from an anchored :class:`EventStore` prefix into preregistered,
zero-attempt protocol drafts ready for Experiment Compiler ``#128`` handoff.

* Proposal identity is derived deterministically from ``(detector_version, evidence_cutoff, cohort_inventory,
  protocol_sha256)``.
* The six Phase E3 transfer-study fixture reservations (``transfer-package-1..2``, ``transfer-format-1..2``,
  ``transfer-algorithm-1..2``) are structurally preserved and excluded from all pilot workloads.
* Engine-originated proposals carry selection provenance only; scientific hypothesis, protocol, evaluator,
  data-boundary, and budget approval remain reserved for the scientific source owner.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..events.integrity import ChainCheckpoint
from ..events.store import EventStore
from ..models import canonical_json
from .bottlenecks import (
     DEFAULT_THRESHOLDS,
    DetectorThresholds,
    RuleId,
    detect_bottlenecks_from_dataset,
)
from .leaf_history import Digest, canonical_digest, sha256_bytes
from .leaf_metrics import build_cohort_metrics, replay_dataset

PROPOSAL_SCHEMA = "long-haul-experiment-proposal/v1"
SYNTHESIZER_VERSION = "astra-6.3-proposals-v1"

E3_RESERVED_FIXTURES: tuple[str, ...] = (
    "transfer-package-1",
    "transfer-package-2",
    "transfer-format-1",
    "transfer-format-2",
    "transfer-algorithm-1",
    "transfer-algorithm-2",
)

_RECIPE_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
_SLUG_CLEAN = re.compile(r"[^a-z0-9]+")


def _clean_slug_part(text: str) -> str:
    cleaned = _SLUG_CLEAN.sub("-", text.lower()).strip("-")
    return cleaned or "cohort"


class ProposalDraft(BaseModel):
    """Complete source-owned preregistered draft ready for Experiment Compiler #128 packaging."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    schema_name: Literal["long-haul-experiment-proposal/v1"] = Field(default=PROPOSAL_SCHEMA, alias="schema")
    synthesizer_version: str = SYNTHESIZER_VERSION
    proposal_id: str
    proposal_digest: Digest
    recipe_id: str
    title: str
    question: str
    finding_id: Digest
    finding_rank: int
    rule_id: RuleId
    detector_version: str
    evidence_cutoff: dict[str, Any]
    e3_reserved_fixtures: list[str]
    pilot_fixtures: list[str]
    protocol_sha256: Digest
    protocol_md: str
    analysis_plan: dict[str, Any]
    selection: dict[str, Any]
    evidence_inventory: dict[str, Any]
    workload: dict[str, Any]
    acceptance: dict[str, Any]
    environment: dict[str, Any]
    resource_budget: dict[str, Any]
    grader_contract: dict[str, Any]

    @model_validator(mode="after")
    def _validate_invariants(self) -> ProposalDraft:
        if not _RECIPE_SLUG.fullmatch(self.recipe_id):
            raise ValueError(f"recipe_id must be a portable lowercase EC slug, got {self.recipe_id!r}")
        if set(E3_RESERVED_FIXTURES) - set(self.e3_reserved_fixtures):
            raise ValueError("all six Phase E3 fixture reservations must be preserved")
        overlap = set(self.pilot_fixtures) & set(self.e3_reserved_fixtures)
        if overlap:
            raise ValueError(f"pilot workload collides with reserved Phase E3 fixtures: {sorted(overlap)}")
        if len(self.pilot_fixtures) != len(set(self.pilot_fixtures)) or not self.pilot_fixtures:
            raise ValueError("pilot_fixtures must be nonempty and unique")
        actual_proto_sha = sha256_bytes(self.protocol_md.encode("utf-8"))
        if self.protocol_sha256 != actual_proto_sha:
            raise ValueError("protocol_sha256 does not match protocol_md bytes")
        return self

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)

    def canonical_bytes(self) -> bytes:
        return (canonical_json(self.to_dict()) + "\n").encode("utf-8")


def compute_proposal_identity(
    *,
    detector_version: str,
    evidence_cutoff: dict[str, Any],
    cohort_inventory: Sequence[dict[str, Any]],
    protocol_bytes: bytes,
    synthesizer_version: str = SYNTHESIZER_VERSION,
) -> tuple[str, str, str]:
    """Derive ``(proposal_id, proposal_digest, protocol_sha256)`` from the four blueprint inputs."""
    protocol_sha256 = sha256_bytes(protocol_bytes)
    normalized_cohorts = sorted(
        (
            {
                "cohort_id": c["cohort_id"],
                "stratum": c["stratum"],
                "assignments": c["assignments"],
                "accepted": c["accepted"],
                "trigger_count": c["trigger_count"],
            }
            for c in cohort_inventory
        ),
        key=lambda item: item["cohort_id"],
    )
    digest = canonical_digest(
        {
            "synthesizer_version": synthesizer_version,
            "detector_version": detector_version,
            "evidence_cutoff": evidence_cutoff,
            "cohort_inventory": normalized_cohorts,
            "protocol_sha256": protocol_sha256,
        }
    )
    proposal_id = f"proposal-v1:{digest.removeprefix('sha256:')[:16]}"
    return proposal_id, digest, protocol_sha256


def _corroborating_e1_boundary_cohorts(metrics_report: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract E1 literal-output repair cohorts (``cli-numbers``) that corroborate boundary feedback."""
    corroborating: list[dict[str, Any]] = []
    for cohort in metrics_report.get("cohorts", ()):
        stratum = cohort["stratum"]
        m = cohort["metrics"]
        if stratum.get("stage") == "E1" and (
            stratum.get("task_family") == "cli-numbers" or "boundary" in m["failure_tags"]["by_attempt"]
        ):
            corroborating.append(
                {
                    "cohort_id": cohort["cohort_id"],
                    "stratum": stratum,
                    "assignments": m["assignments"]["runs"],
                    "first_pass_accepted": m["first_pass"]["accepted"],
                    "repair_attempts": m["repair"]["attempts"],
                    "repair_rescued": m["repair"]["rescued"],
                    "final_accepted": m["final"]["accepted"],
                    "boundary_attempt_failures": m["failure_tags"]["by_attempt"].get("boundary", 0),
                    "sources": cohort["sources"],
                }
            )
    return sorted(corroborating, key=lambda c: c["cohort_id"])


def _is_boundary_feedback_finding(finding: dict[str, Any]) -> bool:
    return (
        finding["rule_id"] == "public_green_independent_red"
        and (
            finding.get("primary_failure_tag") == "boundary"
            or finding.get("failure_tags", {}).get("boundary", 0) > 0
        )
    )


def _base_slug_for_finding(finding: dict[str, Any]) -> str:
    if _is_boundary_feedback_finding(finding):
        return "leaf-boundary-feedback-v1"
    rule: RuleId = finding["rule_id"]
    family = _clean_slug_part(finding["stratum"].get("task_family", "cohort"))
    if rule == "public_green_independent_red":
        return f"leaf-public-invariants-{family}-v1"[:80].rstrip("-")
    if rule == "repeated_green_checks":
        return "leaf-stop-rule-v1"
    if rule == "missing_symbol_or_syntax":
        return f"leaf-static-diagnostics-{family}-v1"[:80].rstrip("-")
    if rule == "context_exhaustion":
        return f"leaf-context-packing-{family}-v1"[:80].rstrip("-")
    if rule == "memory_pressure":
        profile = _clean_slug_part(finding["stratum"].get("profile", "placement"))
        return f"leaf-memory-placement-{profile}-v1"[:80].rstrip("-")
    return f"leaf-task-scope-{family}-v1"[:80].rstrip("-")


def _boundary_feedback_template() -> dict[str, Any]:
    fixtures = [f"boundary-format-{i:02d}" for i in range(1, 13)]
    return {
        "title": "Deterministic public boundary examples for verified formatting leaves",
        "question": "Does deterministic boundary feedback improve first-pass acceptance on unfamiliar formatting tasks?",
        "hypothesis": (
            "Adding independently authored deterministic public boundary examples (covering exact-fit length limits "
            "and delimiter edge runs) to the frozen aligned-tools packet increases first-pass independent acceptance "
            "without regressing previously passing tasks or revealing sealed held-out grader checks."
        ),
        "control_arm": {
            "arm_id": "control-aligned-baseline",
            "description": "Frozen aligned-tools profile with existing public request examples only.",
        },
        "treatment_arm": {
            "arm_id": "treatment-boundary-examples",
            "description": (
                "Identical model artifact, runtime, vessel, and 600-second single-repair budget with additional "
                "independently authored deterministic public boundary examples."
            ),
        },
        "fixtures": fixtures,
        "task_domain": "unfamiliar-formatting",
        "primary_outcome": "independently_accepted_first_submissions_per_assigned_task",
    }


def _template_public_green_independent_red(stratum: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"Deterministic public scaling and invariant checks for {stratum['task_family']} leaves",
        "question": (
            f"Do deterministic public invariant and scaling checks reduce public-green, independent-red failures on "
            f"unfamiliar {stratum['task_family']} tasks?"
        ),
        "hypothesis": (
            "Exposing bounded public invariant and asymptotic growth checks before submission reduces hidden-only "
            "rejections while keeping held-out grading sealed."
        ),
        "control_arm": {
            "arm_id": "control-existing-public-checks",
            "description": "Frozen aligned profile with existing visible unit examples.",
        },
        "treatment_arm": {
            "arm_id": "treatment-public-invariants",
            "description": "Identical model, runtime, and budget with deterministic public invariant checks.",
        },
        "task_domain": stratum["task_family"],
        "primary_outcome": "independently_accepted_first_submissions_per_assigned_task",
    }


def _template_repeated_green_checks(stratum: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": "E2.1 deterministic stop rule shadow versus enabled on structured coding leaves",
        "question": (
            "Does enabling the E2.1 two-consecutive-green-check stop rule reduce post-trigger time and token waste "
            "without lowering independent acceptance?"
        ),
        "hypothesis": (
            "Terminating structured Pi tool loops after two consecutive identical-digest complete public passes "
            "eliminates redundant post-trigger requests while preserving independent verification accuracy."
        ),
        "control_arm": {
            "arm_id": "control-stop-shadow",
            "description": "Structured coding-leaf profile with E2.1 stop rule in shadow observation mode.",
        },
        "treatment_arm": {
            "arm_id": "treatment-stop-enabled",
            "description": "Identical model, runtime, and budget with E2.1 stop rule enabled for submission settlement.",
        },
        "task_domain": "structured-tool-sessions",
        "primary_outcome": "evaluated_and_generated_tokens_per_independently_accepted_change",
    }


def _template_missing_symbol_or_syntax(stratum: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"Pre-repair deterministic static syntax and symbol diagnostics on {stratum['task_family']}",
        "question": (
            "Do deterministic AST syntax and symbol-resolution diagnostics before repair reduce syntax and "
            "hallucinated-symbol failures?"
        ),
        "hypothesis": (
            "Running deterministic static syntax and import/symbol checks prior to consuming the single repair budget "
            "increases final independent acceptance on tasks exhibiting syntax or missing-symbol errors."
        ),
        "control_arm": {
            "arm_id": "control-public-test-only",
            "description": "Frozen aligned profile with standard public test runner feedback.",
        },
        "treatment_arm": {
            "arm_id": "treatment-static-precheck",
            "description": "Identical model, runtime, and budget with deterministic static syntax/symbol diagnostics.",
        },
        "task_domain": stratum["task_family"],
        "primary_outcome": "independently_accepted_final_submissions_per_assigned_task",
    }


def _template_context_exhaustion(stratum: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"Direct versus deterministic ranked excerpt packing on {stratum['task_family']}",
        "question": (
            "Does deterministic ranked excerpt packing reduce context exhaustion and improve independent acceptance "
            "within an 8,192-token window?"
        ),
        "hypothesis": (
            "Bounding input context to 4,096 tokens with deterministic verbatim excerpt ranking and a 2,048-token "
            "output reserve lowers compaction/truncation frequency without discarding mandatory core files."
        ),
        "control_arm": {
            "arm_id": "control-direct-context",
            "description": "Direct context inclusion up to window limit.",
        },
        "treatment_arm": {
            "arm_id": "treatment-deterministic-packing",
            "description": "Tokenizer-counted 4,096-token deterministic excerpt packing with 2,048-token reserve.",
        },
        "task_domain": stratum["task_family"],
        "primary_outcome": "independently_accepted_final_submissions_per_assigned_task",
    }


def _template_memory_pressure(stratum: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"Resident versus partial placement qualification for {stratum['profile']}",
        "question": (
            "Does partial mmap/offload placement restore safe VRAM headroom without degrading independent coding-leaf "
            "acceptance?"
        ),
        "hypothesis": (
            "Switching from low-headroom placement to a qualified partial placement preserves >=1,500 MiB free VRAM "
            "with zero allocation failures and equivalent independent acceptance."
        ),
        "control_arm": {
            "arm_id": "control-current-placement",
            "description": f"Current placement profile ({stratum['profile']}) under admitted slot lock.",
        },
        "treatment_arm": {
            "arm_id": "treatment-partial-placement",
            "description": "Matched model artifact and sampling settings under partial-mmap placement.",
        },
        "task_domain": "memory-headroom-qualification",
        "primary_outcome": "independent_acceptance_with_safe_memory_headroom",
    }


def _template_low_useful_yield(stratum: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"Narrowed single-file leaf decomposition for {stratum['task_family']}",
        "question": (
            f"Does narrowing delegated leaf contracts on {stratum['task_family']} lower wall time per "
            "independently accepted change?"
        ),
        "hypothesis": (
            "Restricting local delegation to bounded single-responsibility contracts with explicit frontier handback "
            "reduces wasted local wall time per accepted change."
        ),
        "control_arm": {
            "arm_id": "control-unrestricted-leaf",
            "description": "Current leaf delegation contract and 600-second cap.",
        },
        "treatment_arm": {
            "arm_id": "treatment-narrowed-contract",
            "description": "Bounded single-file contract packet with early handback predicate.",
        },
        "task_domain": stratum["task_family"],
        "primary_outcome": "wall_seconds_per_independently_accepted_change",
    }


_TEMPLATES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "public_green_independent_red": _template_public_green_independent_red,
    "repeated_green_checks": _template_repeated_green_checks,
    "missing_symbol_or_syntax": _template_missing_symbol_or_syntax,
    "context_exhaustion": _template_context_exhaustion,
    "memory_pressure": _template_memory_pressure,
    "low_useful_yield": _template_low_useful_yield,
}


def _design_template(finding: dict[str, Any], recipe_id: str) -> dict[str, Any]:
    """Return rule-specific scientific question, arms, and paired fixture naming."""
    if recipe_id == "leaf-boundary-feedback-v1" or _is_boundary_feedback_finding(finding):
        return _boundary_feedback_template()

    rule: RuleId = finding["rule_id"]
    family = _clean_slug_part(finding["stratum"].get("task_family", "leaf"))
    prefix = family[:24].rstrip("-") or "leaf"
    chosen = dict(_TEMPLATES[rule](finding["stratum"]))
    chosen["fixtures"] = [f"{prefix}-pilot-{i:02d}" for i in range(1, 13)]
    return chosen


def _protocol_overview_lines(recipe_id: str, design: dict[str, Any], finding: dict[str, Any], cutoff: dict[str, Any]) -> list[str]:
    return [
        f"# Prospective protocol: {design['title']}",
        "",
        f"- **Recipe ID:** `{recipe_id}`",
        "- **Lifecycle status:** `Draft` (zero execution attempts; prospective plan only)",
        (
            "- **Governance boundary:** Experiment Compiler `#128` — Engine-originated proposal and selection provenance; "
            "scientific hypothesis, protocol, evaluator, data-boundary, and budget approval remain reserved for the "
            "scientific source owner."
        ),
        f"- **Detector revision:** `{finding['detector_version']}`",
        f"- **Triggering finding:** `{finding['finding_id']}` (`{finding['rule_id']}`, rank {finding['rank']})",
        (
            f"- **Anchored EventStore cutoff:** `log_id={cutoff.get('log_id')}`, `seq={cutoff.get('seq')}`, "
            f"`head_hash={cutoff.get('head_hash')}`"
        ),
        "",
        "## Question",
        "",
        design["question"],
        "",
        "## Hypothesis and status",
        "",
        design["hypothesis"],
        "",
        (
            "This document is an unexecuted `Draft` proposal synthesized deterministically from anchored historical coding-leaf "
            "telemetry. No live trial, GPU execution, or scientific conclusion is claimed in this package."
        ),
    ]


def _protocol_motivation_lines(finding: dict[str, Any], e1_line: str) -> list[str]:
    return [
        "",
        "## Empirical motivation",
        "",
        f"- Triggering signal: **{finding['signal']}** (`{finding['rule_id']}`).",
        (
            f"- Observed frequency: **{finding['trigger_count']}** triggering cases across "
            f"**{finding['comparable_assignments']}** comparable independent assignments "
            f"({finding['accepted_assignments']} independently accepted; {finding['wasted_wall_ms']} ms measured wasted wall time)."
            + e1_line
        ),
        "- Offline `E2.1-replay` observations are excluded from assignment denominators.",
    ]


def _protocol_method_lines(design: dict[str, Any]) -> list[str]:
    return [
        "",
        "## Method",
        "",
        f"- **Control (`{design['control_arm']['arm_id']}`):** {design['control_arm']['description']}",
        f"- **Treatment (`{design['treatment_arm']['arm_id']}`):** {design['treatment_arm']['description']}",
        (
            "- **Paired design:** 12 fresh paired fixtures (`24` total assignments), counterbalanced `AB` / `BA` arm order "
            "across fixture pairs in fresh isolated workspaces."
        ),
        "- **Per-assignment cap:** 600 wall-clock seconds maximum including at most one public-diagnostic repair attempt.",
        (
            "- **Campaign cap:** 14,400 wall-clock seconds (4 hours) maximum total assignment time, plus separately capped "
            "setup (1,800 s) and independent post-settlement scoring (1,800 s)."
        ),
        (
            "- **Context contract:** tokenizer-counted 8,192-token context window, 4,096-token bounded input target, and "
            "2,048-token output reserve."
        ),
    ]


def _protocol_units_lines(design: dict[str, Any]) -> list[str]:
    reserved_csv = ", ".join(f"`{item}`" for item in E3_RESERVED_FIXTURES)
    fixtures_csv = ", ".join(f"`{item}`" for item in design["fixtures"])
    return [
        "",
        "## Experimental units and selection",
        "",
        f"- **Planned fresh pilot fixtures (12):** {fixtures_csv}.",
        f"- **Preserved Phase E3 transfer reservations (excluded and untouched):** {reserved_csv}.",
        (
            "- Freeze all 12 fresh fixtures, starter snapshots, known-good reference solutions, and sealed held-out grader "
            "suites outside the worker workspace before any pilot assignment begins."
        ),
    ]


def _protocol_stopping_lines(design: dict[str, Any]) -> list[str]:
    return [
        "",
        "## Stopping, invalidation, and decisions",
        "",
        (
            f"- **Primary outcome:** `{design['primary_outcome']}` (independently accepted first submissions per assigned task "
            "for boundary-feedback pilots)."
        ),
        (
            "- **Secondary outcomes:** final independent acceptance, first-to-final regressions, frontier escalation rate, "
            "total wall-clock seconds per accepted change, and evaluated-plus-generated tokens per accepted change."
        ),
        (
            "- **Pilot advancement rule:** require at least **2** additional paired first-pass independent wins for treatment "
            "over control, **0** lost previously passing fixtures, and **0** scope-violation, stale-evidence, or "
            "false-verification incidents."
        ),
        (
            "- **Grading isolation:** sealed independent evaluator and held-out cases; verify starter fails and known-good "
            "reference implementation passes before admission; disclose zero hidden diagnostics during repair."
        ),
    ]


def _protocol_prerequisite_lines() -> list[str]:
    return [
        "",
        "## Prerequisites and readiness gate",
        "",
        (
            "1. Scientific source-owner review and freeze of the hypothesis, 12 fresh paired fixtures, and sealed grader "
            "suites per Experiment Compiler `#128`."
        ),
        (
            "2. Pre-flight verification that every starter tree fails and every known-good reference solution passes both "
            "public and sealed checks without touch or leakage of the six reserved Phase E3 transfer fixtures."
        ),
        "3. Pinned model weights, runtime binary digest, and admitted workstation slot under Long Haul operating windows.",
        (
            "4. Separate compilation of an execution-ready revision once unavailable fixture bytes and runner bindings are "
            "frozen by the source owner."
        ),
    ]


def _e1_corroboration_line(corroborating_e1: list[dict[str, Any]]) -> str:
    if not corroborating_e1:
        return ""
    e1_runs = sum(c["assignments"] for c in corroborating_e1)
    e1_rescued = sum(c["repair_rescued"] for c in corroborating_e1)
    e1_b_fails = sum(c["boundary_attempt_failures"] for c in corroborating_e1)
    return (
        f"\n- Corroborating Phase E1 literal-output repair evidence: {e1_runs} `cli-numbers` assignments with "
        f"{e1_b_fails} boundary attempt failures and {e1_rescued} literal-diagnostic repair rescues."
    )


def _render_protocol_markdown(
    *,
    recipe_id: str,
    design: dict[str, Any],
    finding: dict[str, Any],
    cutoff: dict[str, Any],
    corroborating_e1: list[dict[str, Any]],
) -> str:
    lines = [
        *_protocol_overview_lines(recipe_id, design, finding, cutoff),
        *_protocol_motivation_lines(finding, _e1_corroboration_line(corroborating_e1)),
        *_protocol_method_lines(design),
        *_protocol_units_lines(design),
        *_protocol_stopping_lines(design),
        *_protocol_prerequisite_lines(),
    ]
    return "\n".join(lines) + "\n"


def _assignments_schedule(fixtures: list[str], design: dict[str, Any]) -> list[dict[str, Any]]:
    assignments_schedule = []
    for idx, fixture_id in enumerate(fixtures, start=1):
        arms = (
            [design["control_arm"]["arm_id"], design["treatment_arm"]["arm_id"]]
            if idx % 2 == 1
            else [design["treatment_arm"]["arm_id"], design["control_arm"]["arm_id"]]
        )
        for slot, arm_id in enumerate(arms, start=1):
            assignments_schedule.append(
                {
                    "assignment_order": (idx - 1) * 2 + slot,
                    "pair_index": idx,
                    "slot_in_pair": slot,
                    "fixture_id": fixture_id,
                    "arm_id": arm_id,
                    "max_wall_seconds": 600,
                    "max_attempts": 2,
                }
            )
    return assignments_schedule


def _receipt_sources(finding: dict[str, Any], corroborating_e1: list[dict[str, Any]]) -> list[dict[str, str]]:
    all_sources: dict[tuple[str, str, str], dict[str, str]] = {}
    for src in finding["sources"]:
        all_sources[(src["role"], src["name"], src["sha256"])] = src
    for e1_cohort in corroborating_e1:
        for src in e1_cohort["sources"]:
            all_sources[(src["role"], src["name"], src["sha256"])] = src
    return [all_sources[k] for k in sorted(all_sources)]


def _selection_document(finding: dict[str, Any], recipe_id: str, cutoff: dict[str, Any], identity: tuple[str, str, str]) -> dict[str, Any]:
    return {
        "schema": "long-haul-ec128-selection/v1",
        "ec_issue_boundary": "https://github.com/pH34r-pH/experiment-compiler/issues/128",
        "origin": "long-haul-experiment-engine",
        "synthesizer_version": SYNTHESIZER_VERSION,
        "proposal_id": identity[0],
        "proposal_digest": identity[1],
        "recipe_id": recipe_id,
        "protocol_sha256": identity[2],
        "detector_version": finding["detector_version"],
        "finding_id": finding["finding_id"],
        "finding_rank": finding["rank"],
        "rule_id": finding["rule_id"],
        "signal": finding["signal"],
        "candidate_experiment": finding["candidate_experiment"],
        "evidence_cutoff": cutoff,
        "source_owner_review_required": [
            "hypothesis",
            "protocol",
            "evaluator",
            "data_boundary",
            "resource_budget",
        ],
        "automatic_execution_authorized": False,
    }


def _evidence_inventory(finding: dict[str, Any], metrics_report: dict[str, Any], cohort_inventory: list[dict[str, Any]], corroborating_e1: list[dict[str, Any]]) -> dict[str, Any]:
    cutoff = metrics_report["cutoff"]
    return {
        "schema": "long-haul-evidence-inventory/v1",
        "metrics_report_digest": metrics_report["report_digest"],
        "evidence_cutoff": cutoff,
        "replay_exclusion_enforced": True,
        "triggering_finding": {
            "finding_id": finding["finding_id"],
            "rule_id": finding["rule_id"],
            "scope": finding["scope"],
            "comparable_assignments": finding["comparable_assignments"],
            "accepted_assignments": finding["accepted_assignments"],
            "trigger_count": finding["trigger_count"],
            "wasted_wall_ms": finding["wasted_wall_ms"],
            "avoidable_frontier_usd": finding["avoidable_frontier_usd"],
            "avoidable_frontier_tokens": finding["avoidable_frontier_tokens"],
            "primary_failure_tag": finding["primary_failure_tag"],
            "failure_tags": finding["failure_tags"],
            "triggering_run_ids": finding["triggering_run_ids"],
            "replay_trigger_run_ids": finding["replay_trigger_run_ids"],
            "measurements": finding["measurements"],
        },
        "cohort_inventory": cohort_inventory,
        "corroborating_e1_boundary_cohorts": corroborating_e1,
        "immutable_receipt_sources": _receipt_sources(finding, corroborating_e1),
    }


def _analysis_plan(design: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": "long-haul-analysis-plan/v1",
        "question": design["question"],
        "hypothesis": design["hypothesis"],
        "estimand": "paired_within_fixture_treatment_minus_control_difference",
        "unit_of_analysis": "paired_fixture_assignment",
        "arms": [design["control_arm"], design["treatment_arm"]],
        "primary_outcome": {
            "metric": design["primary_outcome"],
            "definition": "Independently accepted first-pass submissions divided by assigned tasks per arm.",
        },
        "secondary_outcomes": [
            "final_independent_acceptance_rate",
            "first_to_final_regressions",
            "frontier_escalation_rate",
            "total_wall_seconds_per_independently_accepted_change",
            "evaluated_plus_generated_tokens_per_independently_accepted_change",
        ],
        "intent_to_treat": "All 24 assigned runs count, including timeouts, stalls, and zero-submission caps.",
        "counterfactual_savings_policy": (
            "Report frontier token/USD savings only against a versioned matched baseline; preserve negative savings "
            "and record absent baselines as null."
        ),
    }


def _pilot_workload(design: dict[str, Any], fixtures: list[str], schedule: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": "long-haul-pilot-workload/v1",
        "task_domain": design["task_domain"],
        "paired_fixture_count": len(fixtures),
        "total_assignments": len(schedule),
        "counterbalancing": "AB_on_odd_pairs_BA_on_even_pairs",
        "pilot_fixtures": fixtures,
        "fixture_closure_status": "prospective-unauthored-pending-source-owner-freeze",
        "phase_e3_reservation_guard": {
            "policy": "exclude-and-preserve-for-phase-e3-transfer-study",
            "reserved_fixtures": list(E3_RESERVED_FIXTURES),
        },
        "context_contract": {
            "window_tokens": 8192,
            "bounded_input_target_tokens": 4096,
            "output_reserve_tokens": 2048,
        },
        "schedule": schedule,
    }


def _pilot_acceptance() -> dict[str, Any]:
    return {
        "schema": "long-haul-pilot-acceptance/v1",
        "pilot_decision_rule": {
            "min_additional_paired_first_pass_wins": 2,
            "max_lost_previously_passing_fixtures": 0,
            "max_scope_violations": 0,
            "max_stale_evidence_incidents": 0,
            "max_false_verification_incidents": 0,
        },
        "automatic_production_rollout": False,
        "on_fail_or_inconclusive": "retain_frozen_control_profile_and_archive_negative_or_inconclusive_attempt",
    }


def _pilot_environment(finding: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": "long-haul-pilot-environment/v1",
        "target_stratum": finding["stratum"],
        "isolation": {
            "workspace": "fresh_disposable_aligned_git_worktree_per_assignment",
            "network_access": False,
            "loopback_inference_only": True,
            "shared_workstation_model_slot_required": True,
        },
        "admission_schedule": {
            "weekday_pacific": "18:00-23:00",
            "weekend_and_holiday_pacific": "07:00-20:00",
            "defer_on_slot_contention_or_policy_refusal": True,
        },
    }


def _pilot_resource_budget(total_assignments: int) -> dict[str, Any]:
    return {
        "schema": "long-haul-pilot-resource-budget/v1",
        "max_wall_seconds_per_assignment": 600,
        "max_attempts_per_assignment": 2,
        "max_repairs_per_assignment": 1,
        "max_tokens_per_attempt": 2048,
        "max_total_assignment_wall_seconds": 14400,
        "max_setup_wall_seconds": 1800,
        "max_scoring_wall_seconds": 1800,
        "total_assignments": total_assignments,
        "measured_execution_usage": "unknown_unexecuted_draft",
    }


def _grader_contract() -> dict[str, Any]:
    return {
        "schema": "long-haul-sealed-grader-contract/v1",
        "public_vs_sealed_separation": "strict",
        "repair_feedback_source": "public_checks_only",
        "hidden_feedback_to_worker": "forbidden",
        "preflight_gates": {
            "starter_snapshot_must_fail": True,
            "known_good_reference_must_pass": True,
            "evidence_invalidated_on_candidate_byte_change": True,
            "one_observation_per_predicate_required": True,
        },
        "dispositions": ["ACCEPTED", "REJECTED", "INCOMPLETE"],
        "sealed_suite_status": "pending_independent_source_owner_sealing",
    }


def synthesize_proposal_for_finding(
    finding: dict[str, Any],
    metrics_report: dict[str, Any],
    *,
    recipe_id_override: str | None = None,
) -> ProposalDraft:
    """ deterministically convert one ranked :class:`BottleneckFinding` dict into a :class:`ProposalDraft`."""
    cutoff = metrics_report["cutoff"]
    recipe_id = recipe_id_override or _base_slug_for_finding(finding)
    design = _design_template(finding, recipe_id)
    corroborating_e1 = _corroborating_e1_boundary_cohorts(metrics_report) if _is_boundary_feedback_finding(finding) else []

    protocol_md = _render_protocol_markdown(
        recipe_id=recipe_id,
        design=design,
        finding=finding,
        cutoff=cutoff,
        corroborating_e1=corroborating_e1,
    )

    cohort_inventory = list(finding["constituent_cohorts"])
    proposal_id, proposal_digest, protocol_sha256 = compute_proposal_identity(
        detector_version=finding["detector_version"],
        evidence_cutoff=cutoff,
        cohort_inventory=cohort_inventory,
        protocol_bytes=protocol_md.encode("utf-8"),
    )

    fixtures: list[str] = list(design["fixtures"])
    assignments_schedule = _assignments_schedule(fixtures, design)
    selection = _selection_document(finding, recipe_id, cutoff, (proposal_id, proposal_digest, protocol_sha256))
    evidence_inventory = _evidence_inventory(finding, metrics_report, cohort_inventory, corroborating_e1)
    analysis_plan = _analysis_plan(design)
    workload = _pilot_workload(design, fixtures, assignments_schedule)
    acceptance = _pilot_acceptance()
    environment = _pilot_environment(finding)
    resource_budget = _pilot_resource_budget(len(assignments_schedule))
    grader_contract = _grader_contract()

    return ProposalDraft(
        synthesizer_version=SYNTHESIZER_VERSION,
        proposal_id=proposal_id,
        proposal_digest=proposal_digest,
        recipe_id=recipe_id,
        title=design["title"],
        question=design["question"],
        finding_id=finding["finding_id"],
        finding_rank=finding["rank"],
        rule_id=finding["rule_id"],
        detector_version=finding["detector_version"],
        evidence_cutoff=cutoff,
        e3_reserved_fixtures=list(E3_RESERVED_FIXTURES),
        pilot_fixtures=fixtures,
        protocol_sha256=protocol_sha256,
        protocol_md=protocol_md,
        analysis_plan=analysis_plan,
        selection=selection,
        evidence_inventory=evidence_inventory,
        workload=workload,
        acceptance=acceptance,
        environment=environment,
        resource_budget=resource_budget,
        grader_contract=grader_contract,
    )


def synthesize_proposals_from_reports(
    metrics_report: dict[str, Any],
    bottlenecks_report: dict[str, Any],
) -> list[ProposalDraft]:
    """Synthesize deterministic preregistered drafts for all ranked findings with unique EC recipe slugs."""
    if metrics_report["cutoff"] != bottlenecks_report["cutoff"]:
        raise ValueError("metrics and bottleneck reports must share the exact anchored EventStore cutoff")

    used_slugs: set[str] = set()
    drafts: list[ProposalDraft] = []
    for finding in bottlenecks_report["findings"]:
        base_slug = _base_slug_for_finding(finding)
        slug = base_slug
        if slug in used_slugs:
            suffix = finding["finding_id"].removeprefix("sha256:")[:8]
            trimmed = base_slug[: 80 - len(suffix) - 1].rstrip("-")
            slug = f"{trimmed}-{suffix}"
        used_slugs.add(slug)
        drafts.append(synthesize_proposal_for_finding(finding, metrics_report, recipe_id_override=slug))
    return drafts


def synthesize_proposals(
    store: EventStore,
    *,
    anchor: ChainCheckpoint | None = None,
    thresholds: DetectorThresholds = DEFAULT_THRESHOLDS,
) -> list[ProposalDraft]:
    """Replay an anchored ``EventStore`` prefix once, reduce metrics, detect bottlenecks, and synthesize proposals."""
    dataset = replay_dataset(store, anchor=anchor)
    metrics_report = build_cohort_metrics(dataset)
    bottlenecks_report = detect_bottlenecks_from_dataset(dataset, thresholds=thresholds)
    return synthesize_proposals_from_reports(metrics_report, bottlenecks_report)


def select_proposal(
    proposals: Sequence[ProposalDraft],
    *,
    recipe_id: str | None = None,
    finding_id: str | None = None,
) -> ProposalDraft:
    """Select one synthesized proposal by ``recipe_id`` (e.g. ``leaf-boundary-feedback-v1``) or ``finding_id``."""
    if not proposals:
        raise ValueError("no proposals available to select")
    if recipe_id is not None:
        for draft in proposals:
            if draft.recipe_id == recipe_id:
                return draft
        raise ValueError(f"proposal with recipe_id={recipe_id!r} not found in {[p.recipe_id for p in proposals]}")
    if finding_id is not None:
        for draft in proposals:
            if draft.finding_id == finding_id:
                return draft
        raise ValueError(f"proposal with finding_id={finding_id!r} not found")
    return proposals[0]
