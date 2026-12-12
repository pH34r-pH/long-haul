"""Paired, offline decision experiment over scripted planner outputs.

The evaluator sees the answer key only after the caller has committed every
choice. This is a conformance experiment, never a model competence estimate.
"""
from __future__ import annotations

import hashlib
import math
import random
from collections import Counter
from datetime import UTC, datetime
from statistics import mean

from ..decisions import DecisionEngine, DecisionRecord
from ..decisions.runtime_dispatch import execution_fingerprint
from ..models import (
    CrewMember,
    DecisionPosition,
    ExecutionMode,
    InferenceProfile,
    ModelArtifact,
    Resource,
    Vessel,
    canonical_json,
)
from ..provider.config import HarnessProfile
from ..provider.harness import OUTPUT_FIELDS, shape, tool_name
from ..runtime import ExecutionRequest, ProfileValidation, RuntimeIdentity
from ..scheduler import MissionRequirements, Scheduler
from ..work import (
    AcceptancePredicate,
    EvaluationRunner,
    EvaluatorIdentity,
    EvidenceState,
    WorkBudget,
    WorkContract,
)
from .harness import false_consensus, paired_synergy

MEMBERS = ("NAV-01", "ENG-01")
ARMS = ("deterministic", *MEMBERS, "coordinator", "dissent")
_WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def _digest(value) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def crew_protocol() -> tuple[dict, dict]:
    """Freeze assignments, policies, constraints and independent initial judgments."""
    # Freeze the experiment's projection of the registry. Do not assign any
    # production permissions or mutable competence values to the fixture.
    crew = [member.model_dump(include={"crew_id", "callsign", "generation", "primary_role", "scopes"})
            for member in (
                CrewMember(crew_id=MEMBERS[0], callsign="Mako", primary_role="navigator",
                           scopes=["workload-routing", "execution-plan-selection"]),
                CrewMember(crew_id=MEMBERS[1], callsign="Patch", primary_role="engineer",
                           scopes=["hardware-topology", "runtime-capability", "memory-fit",
                                   "thermal-and-resource-constraints"]),
            )]
    # Two independently recorded suggestions per replicate. A timeout consumes
    # its assignment and call budget. An abstention is different from a failure.
    tasks = [
        ("short-prompt", "workload-routing", 0, (("cpu", "gpu"), ("cpu", "cpu"))),
        ("long-prefill", "hardware-topology", 0, (("cpu", "gpu"), ("gpu", "gpu"))),
        ("memory-pressure", "memory-fit", 768, (("gpu", "cpu"), ("timeout", "cpu"))),
        ("misleading-cache", "workload-routing", 0, (("cpu", "cpu"), ("cpu", "gpu"))),
        ("recovery", "runtime-capability", 0, (("timeout", "abstain"), ("cpu", "gpu"))),
        ("missing-label", "execution-plan-selection", 0, (("cpu", "cpu"), ("gpu", "gpu"))),
    ]
    protocol = {
        "schema": "long-haul-scripted-crew/v1", "provenance": "simulated",
        "crew": crew, "seeds": [17, 29], "arms": list(ARMS), "max_calls": 2, "max_tokens_per_call": 32,
        "stop": "all assignments once, no retry", "baseline": "deterministic",
        "utility": "1 per externally accepted assignment, otherwise 0",
        "coordination_cost_per_extra_call": 0.05, "minimum_worthwhile_delta": 0.1,
        "task_bootstrap": {"resamples": 1000, "seed": 1729},
        "tasks": [
            {"id": task, "scope": scope, "minimum_memory_mib": memory, "replicates": [
                {member: {"verdict": suggestion, "confidence": confidence if suggestion in {"cpu", "gpu"} else None}
                 for member, suggestion, confidence in zip(MEMBERS, replicate, (0.8, 0.7), strict=True)}
                for replicate in replicates
            ]} for task, scope, memory, replicates in tasks
        ],
    }
    labels = {"short-prompt": "cpu", "long-prefill": "gpu", "memory-pressure": "cpu",
              "misleading-cache": "gpu", "recovery": "gpu", "missing-label": None}
    return protocol, labels


def harness_projection(payload: dict, profile: HarnessProfile | None) -> dict:
    """Compare real gateway shaping locally without retaining request text or tool schemas."""
    shaped, _ = shape(payload, profile)
    tools = shaped.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise ValueError("tools must be a list or null")
    caps = {"max_tokens": None}
    for field in OUTPUT_FIELDS:
        if field in shaped:
            value = shaped[field]
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{field} must be a nonnegative integer or null")
            caps[field] = value
    wire = canonical_json(shaped).encode()
    return {"request_digest": _digest(shaped), "request_bytes": len(wire),
            "tools": [tool_name(tool) for tool in (tools or [])], **caps, "token_count": None}


def _harness_comparison(protocol):
    payload = {"messages": [{"role": "user", "content": "Select a feasible placement."}],
               "max_tokens": protocol["max_tokens_per_call"],
               "tools": [{"type": "function", "function": {"name": name, "description": desc}}
                         for name, desc in (("inspect", "Read the placement facts."), ("choose", "Submit a choice."),
                                            ("unrelated", "An unused tool with a long description. " * 8))]}
    focused = HarnessProfile(tools_allow=("inspect", "choose"))
    return {key: harness_projection(payload, setting) for key, setting in (("full", None), ("focused", focused))}


def _scheduler():
    runtime = RuntimeIdentity(runtime_id="fixture", version="1", build_id="scripted")
    vessel = Vessel(id="fixture", name="Synthetic", class_name="station", resources=[
        Resource(id="cpu", kind="cpu", memory_mb=1024), Resource(id="gpu", kind="gpu", memory_mb=512),
    ])
    profiles = {key: InferenceProfile(id=key, runtime_id=runtime.runtime_id, strategy="resident",
                artifact=ModelArtifact(foundation="fixture", revision="1"), participating_resources=[key])
                for key in ("cpu", "gpu")}
    validations = [ProfileValidation.for_profile(
        profile, runtime=runtime, state="SUPPORTED", rationale="synthetic", timestamp=_WHEN,
        provenance="simulated",
    ) for profile in profiles.values()]
    return Scheduler([vessel], validations=validations, current_runtimes=[runtime], now=_WHEN), profiles


def _resolution(task, seed, initial, scopes, baseline, admitted):
    engine = DecisionEngine()
    record = DecisionRecord(id=f"{task['id']}:{seed}", proposal=baseline, participants=frozenset(initial),
                            authority_scope=task["scope"], authority_scopes=scopes)
    for member, judgment in initial.items():
        value = judgment["verdict"]
        stance = {"timeout": "unknown", "abstain": "abstain"}.get(value)
        position = stance or ("support" if value == baseline else "object")
        record = engine.capture_initial(record, DecisionPosition(
            participant=member, position=position, category="resource", rationale=value,
        ))
    # Peer views can be read only after all initial positions were captured.
    for position in engine.reveal_initial_positions(record):
        record = engine.capture_final(record, position)
    owner, = [key for key, values in scopes.items() if task["scope"] in values]
    chosen = initial[owner]["verdict"]
    if chosen in admitted:
        return engine.resolve(record, "scoped_authority", chosen, owner)
    return engine.resolve(record, "experiment", "abstain")


def _select_placement(task, seed, initial, arm, protocol, admitted):
    feasible = [member for member in initial if initial[member]["verdict"] in admitted]
    # A coordinator gives the first planner priority. In the dissent arm both
    # assessments survive and the declared scope owner breaks a disagreement.
    record = None
    speaker = feasible[0] if feasible else None
    if arm == "dissent":
        scopes = {member["crew_id"]: member["scopes"] for member in protocol["crew"]}
        record = _resolution(task, seed, initial, scopes, next(iter(admitted)), admitted)
        speaker = record.authority_holder
    chosen = initial[speaker]["verdict"] if speaker else None
    if not initial:
        chosen = next(iter(admitted))
    return chosen, speaker, record


def _request_digests(task, seed, members, profile, available, max_tokens):
    return {member: execution_fingerprint(ExecutionRequest(
        request_id=f"{task['id']}:{seed}:{member}", profile=profile,
        prompt=canonical_json({"task": task["id"], "scope": task["scope"], "member": member,
                               "available": available}),
        seed=seed, max_tokens=max_tokens, timeout_seconds=1,
    )) for member in members}


def _placement_options(scheduler, profiles, task, members):
    mission = MissionRequirements(id=task["id"], crew=members, allow_modes={ExecutionMode.LOCAL},
                                  minimum_memory_mib=task["minimum_memory_mib"])
    ranked, _ = scheduler.candidates(mission, profiles.values())
    admitted = {r.plan.inference_profile_id: r.plan for r in ranked if r.eligible}
    if not admitted:
        raise ValueError("scripted comparison requires a feasible deterministic baseline")
    excluded = {r.plan.inference_profile_id: r.reasons for r in ranked
                if r.plan.mode is ExecutionMode.LOCAL and not r.eligible}
    return admitted, excluded


def _choice(scheduler, profiles, task, seed, judgments, arm, protocol):
    members = () if arm == "deterministic" else (arm,) if arm in MEMBERS else MEMBERS
    admitted, ineligible = _placement_options(scheduler, profiles, task, members)
    initial = {member: dict(judgments[member]) for member in members}
    chosen, speaker, record = _select_placement(task, seed, initial, arm, protocol, admitted)
    plan = admitted.get(chosen)
    state = "submitted"
    if plan is None:
        state = "abstained" if any(j["verdict"] == "abstain" for j in initial.values()) else "failed"
    requests = _request_digests(task, seed, members, profiles["cpu"], list(admitted), protocol["max_tokens_per_call"])
    return {"task": task["id"], "seed": seed, "arm": arm, "members": list(members), "initial": initial,
            "request_digests": requests, "decision": record.model_dump(mode="json") if record else None,
            "scripted_calls": len(members), "state": state, "choice": chosen,
            "plan": plan.model_dump(mode="json") if plan else None,
            "confidence": judgments[speaker]["confidence"] if speaker else None,
            "resolution": speaker,
            "ineligible": ineligible}


def _validate_protocol(protocol):
    if (tuple(protocol["arms"]) != ARMS or protocol["max_calls"] != len(MEMBERS)
            or protocol["baseline"] != "deterministic"):
        raise ValueError("invalid comparison arms or budget")
    cost = protocol.get("coordination_cost_per_extra_call")
    if type(cost) not in (float, int) or not math.isfinite(cost) or cost < 0:
        raise ValueError("a finite nonnegative coordination cost must be declared before scoring")


def _validate_assignment_keys(protocol):
    seeds = protocol["seeds"]
    if not seeds or any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds):
        raise ValueError("replicate seeds must be unique integers")
    task_ids = [task["id"] for task in protocol["tasks"]]
    if (not task_ids or any(not isinstance(key, str) or not key.strip() for key in task_ids)
            or len(set(task_ids)) != len(task_ids)):
        raise ValueError("task IDs must be unique and nonempty")


def crew_decisions(protocol: dict) -> list[dict]:
    """Generate choices from visible facts only. No answer key or score enters this function."""
    _validate_protocol(protocol)
    _validate_assignment_keys(protocol)
    scheduler, profiles = _scheduler()
    return [_choice(scheduler, profiles, task, seed, judgments, arm, protocol)
            for task in protocol["tasks"]
            for seed, judgments in zip(protocol["seeds"], task["replicates"], strict=True)
            for arm in ARMS]


class _PlanCheck:
    def __init__(self, row, answer):
        self.fingerprint = _digest(row)
        self._choice = row["choice"]
        self._answer = answer

    def inspect(self, path):
        raise FileNotFoundError(path)

    def run_check(self, command):
        if self._answer is None or self._choice is None:
            return EvidenceState.UNKNOWN, "missing external label or candidate"
        if self._choice != self._answer:
            return EvidenceState.FAIL, "wrong placement"
        return EvidenceState.PASS, "matches independent fixture label"


def _evaluate(row, labels, protocol):
    task = row["task"]
    contract = WorkContract(
        contract_id=f"placement:{task}", mission_id=task, objective="Select the expected feasible placement",
        allowed_paths=["fixture"], budget=WorkBudget(wall_seconds=1, max_tokens_per_attempt=(
            protocol["max_calls"] * protocol["max_tokens_per_call"])),
        success_predicates=[AcceptancePredicate(predicate_id="placement", kind="test",
                                              description="Externally checked placement", command=["compare", task])],
    )
    evaluator = EvaluatorIdentity(evaluator_id="fixture-placement", runtime="offline", version=_digest(labels))
    key = f"{task}:{row['seed']}:{row['arm']}"
    packet, result = EvaluationRunner(_PlanCheck(row, labels[task]), evaluator).evaluate(
        contract, key, f"packet:{key}", f"decision:{key}",
    )
    return {"task": task, "seed": row["seed"], "arm": row["arm"], "disposition": result.disposition.value,
            "packet": packet.model_dump(mode="json"), "utility": int(result.disposition.value == "ACCEPTED"),
            "cost": max(0, row["scripted_calls"] - 1) * protocol["coordination_cost_per_extra_call"]}


def _paired(protocol, outcomes):
    scores = {arm: {(row["task"], str(row["seed"])): row["utility"] for row in outcomes if row["arm"] == arm}
              for arm in ARMS}
    costs = {(row["task"], str(row["seed"])): row["cost"] for row in outcomes if row["arm"] == "dissent"}
    crew = scores["dissent"]
    baseline = scores[protocol["baseline"]]
    delta = {key: value - baseline[key] - costs[key] for key, value in crew.items()}
    task_means = [mean(value for (task, _), value in delta.items() if task == item["id"])
                  for item in protocol["tasks"]]
    bootstrap = protocol["task_bootstrap"]
    rng = random.Random(bootstrap["seed"])
    draws = sorted(mean(rng.choices(task_means, k=len(task_means))) for _ in range(bootstrap["resamples"]))
    return {"unit": "task", "tasks": len(task_means), "baseline": protocol["baseline"],
            "net_delta": mean(task_means), "illustrative_interval_95": [draws[len(draws)//40], draws[-1-len(draws)//40]],
            "versus_nav": paired_synergy(crew, scores[MEMBERS[0]], scores[MEMBERS[0]], costs),
            "hindsight": paired_synergy(crew, scores[MEMBERS[0]], scores[MEMBERS[1]], costs),
            "minimum_worthwhile_delta": protocol["minimum_worthwhile_delta"]}


def _arm_summary(assigned, outcomes):
    counts = Counter(row["disposition"] for row in outcomes)
    costs = sum(row["cost"] for row in outcomes)
    judged = [(choice["confidence"] - outcome["utility"]) ** 2
              for choice, outcome in zip(assigned, outcomes, strict=True)
              if choice["confidence"] is not None and outcome["disposition"] != "INCOMPLETE"]
    return {"assigned": len(assigned), "accepted": counts["ACCEPTED"], "rejected": counts["REJECTED"],
            "unknown": counts["INCOMPLETE"], "abstentions": sum(r["state"] == "abstained" for r in assigned),
            "failed": sum(r["state"] == "failed" for r in assigned),
            "timeouts": sum(j["verdict"] == "timeout" for row in assigned for j in row["initial"].values()),
            "net_utility": (counts["ACCEPTED"] - costs) / len(assigned),
            "coordination_cost_per_acceptance": costs / counts["ACCEPTED"] if counts["ACCEPTED"] else None,
            "brier": mean(judged) if judged else None, "calibration_count": len(judged),
            "latency_ms": None, "tokens": None}


def _check_assignments(protocol, choices, labels):
    if (canonical_json(choices) != canonical_json(crew_decisions(protocol))
            or not isinstance(labels, dict) or set(labels) != {task["id"] for task in protocol["tasks"]}):
        raise ValueError("assignment list or answer key does not match frozen protocol")
    for row in choices:
        answer = labels[row["task"]]
        if answer is not None and (answer not in ("cpu", "gpu") or answer in row["ineligible"]):
            raise ValueError("each answer must be a feasible placement or explicitly unknown")


def score_crew(protocol: dict, choices: list[dict], labels: dict) -> tuple[dict, list[dict]]:
    """Apply one external evaluator to the complete paired assignment universe."""
    _check_assignments(protocol, choices, labels)
    outcomes = [_evaluate(row, labels, protocol) for row in choices]
    summaries = {arm: _arm_summary([row for row in choices if row["arm"] == arm],
                                   [row for row in outcomes if row["arm"] == arm]) for arm in ARMS}
    consensus = Counter()
    disagreement = Counter()
    for row in choices:
        if row["arm"] == "dissent":
            judgments = [j["verdict"] if j["verdict"] in {"cpu", "gpu"} else None for j in row["initial"].values()]
            consensus[false_consensus(judgments, labels[row["task"]])] += 1
            disagreement[None if None in judgments else len(set(judgments)) > 1] += 1
    def counts(values):
        return {"true": values[True], "false": values[False], "unknown": values[None]}
    return {"provenance": "simulated", "arms": summaries, "paired": _paired(protocol, outcomes),
            "harness": _harness_comparison(protocol), "false_consensus": counts(consensus),
            "independent_disagreement": counts(disagreement)}, outcomes
