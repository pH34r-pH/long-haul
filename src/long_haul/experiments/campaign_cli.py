"""Explicit local calibration, cross-runtime campaigns and offline review."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ..adapters.llama_cpp import LlamaCppAdapter
from ..adapters.magnitude import MagnitudeAdapter
from ..benchmarks.campaign import (
    CampaignTarget,
    MatrixWorkload,
    crew_workloads,
    run_campaign,
)
from ..hardware import hardware_fingerprint
from ..models import InferenceProfile, Link, Vessel, canonical_json
from ..provider.backends import SlotLock
from ..runtime import ProfileValidation, RuntimeIdentity, ValidationState
from .calibration import Calibration, TransferDemand, calibrate, estimate_transfers
from .testbed import _document, _unique_object, _write
from .tuning import Review, SearchGrid, recommend


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: InferenceProfile
    binary: Path | None = None
    runtime: RuntimeIdentity | None = None
    grid: SearchGrid | None = None
    explore_unknown: bool = Field(default=False, strict=True)

    def build(self, vessel: Vessel) -> list[CampaignTarget]:
        profile = self.profile
        if len(set(profile.participating_resources)) != len(profile.participating_resources):
            raise ValueError("duplicate profile resource")
        hardware = hardware_fingerprint([vessel], profile.participating_resources)
        if profile.runtime_id == "llama.cpp" and self.binary and self.runtime is None:
            adapter = LlamaCppAdapter(self.binary)
        elif profile.runtime_id == "magnitude" and self.runtime and self.binary is None:
            port = profile.options.get("server_port")
            binding = ProfileValidation.for_profile(
                profile, runtime=self.runtime, hardware_fingerprint=hardware,
                state=ValidationState.UNKNOWN, rationale="owner-declared Magnitude service, unverified placement",
            )
            adapter = MagnitudeAdapter(port, binding)
        else:
            raise ValueError("specify llama.cpp with binary or magnitude with an owner-supplied runtime")
        trials = self.grid.expand(profile) if self.grid else [profile]
        return [CampaignTarget(adapter, p, self.explore_unknown, hardware) for p in trials]


class Campaign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    mode: Literal["comparison", "model-switch"] = "comparison"
    targets: list[Target] = Field(min_length=1, max_length=32)
    workloads: list[MatrixWorkload] = Field(default_factory=crew_workloads, min_length=1, max_length=512)
    parallelism: int = Field(default=1, ge=1, le=8, strict=True)
    max_requests: int = Field(default=4096, ge=1, le=4096, strict=True)
    timeout_seconds: float = Field(default=120, gt=0, le=86400, allow_inf_nan=False)
    budget_seconds: float = Field(default=3600, gt=0, le=86400, allow_inf_nan=False)


def _check_model_switch(config: Campaign, pinned: bool, artifacts: set) -> None:
    if (len(config.targets) != 2 or any(t.grid for t in config.targets)
            or not pinned or len(artifacts) != 2 or config.parallelism != 1
            or len(config.workloads) != 1 or config.workloads[0].repetitions < 4):
        raise ValueError("model-switch needs two distinct pinned artifacts and one serial workload repeated >=4 times")
    first, second = config.targets
    key = "model_path" if first.binary else "model_id"
    exclude = {"profile": {"id": True, "artifact": True, "options": {key}}}
    if (first.model_dump(exclude=exclude) != second.model_dump(exclude=exclude)
            or not all(t.profile.options.get(key) for t in config.targets)
            or first.profile.options[key] == second.profile.options[key]):
        raise ValueError("model-switch needs distinct model selectors with identical runtime and placement settings")


def _workloads(config: Campaign, targets: list[CampaignTarget]) -> list[MatrixWorkload]:
    pinned = all((t.profile.artifact.revision or "").strip() for t in targets)
    artifacts = {t.profile.artifact.key for t in targets}
    if config.mode == "model-switch":
        _check_model_switch(config, pinned, artifacts)
        return [config.workloads[0].model_copy(update={"shape": "model-switch"})]
    if len(artifacts) != 1 or not pinned:
        raise ValueError("comparison requires one exact versioned artifact across profiles")
    return config.workloads


def compare(config: Campaign, vessel: Vessel, output: Path) -> dict:
    targets = [trial for spec in config.targets for trial in spec.build(vessel)]
    workloads = _workloads(config, targets)
    if config.parallelism > 1 and any(t.profile.runtime_id == "llama.cpp" for t in targets):
        raise ValueError("process-per-request llama.cpp campaigns require parallelism=1")
    slot = SlotLock()
    if not slot.try_acquire():
        raise RuntimeError("another local session owns the workstation model slot")
    try:
        output.mkdir(parents=True, mode=0o700, exist_ok=False)
        _write(output, "vessel.json", vessel.model_dump(mode="json"))
        _write(output, "design.json", config.model_dump(mode="json"))
        report = run_campaign(targets, workloads, output, parallelism=config.parallelism,
                              timeout_seconds=config.timeout_seconds, max_requests=config.max_requests,
                              budget_seconds=config.budget_seconds)
    finally:
        slot.release()
    recommendation = recommend(report)
    _write(output, "recommendation.json", recommendation)
    return {k: report[k] for k in ("status", "planned", "failed", "skipped", "completed", "plan_digest")} | {
        "candidate_for_retest": recommendation["candidate_for_retest"], "promotion": "none"}


def _check_journal(path: Path, report: dict) -> None:
    """Bind preflights, returned results and batch costs to the original append-only history."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected the original campaign journal")
    preflights = {p["profile"]["id"]: {**p, "runs": []} for p in report["profiles"]}
    runs = {run["request_id"]: run for p in report["profiles"] for run in p["runs"]}
    with path.open("rb") as stream:
        while line := stream.readline(8 * 1024 * 1024 + 1):
            if not line.endswith(b"\n"):
                raise ValueError("incomplete or oversized journal entry")
            event = json.loads(line, object_pairs_hook=_unique_object)
            kind = event.pop("event")
            if kind == "preflight":
                expected = preflights.pop(event["profile"]["id"], None)
            elif kind == "finished":
                expected = runs.pop(event["request_id"], None)
            elif kind in {"started", "skipped"}:
                continue
            else:
                raise ValueError("unexpected or interrupted campaign journal")
            if canonical_json(event) != canonical_json(expected):
                raise ValueError("report differs from campaign journal")
    if runs or preflights:
        raise ValueError("missing results or preflights in campaign journal")


def _check_preflight(preflight: ProfileValidation, profile: InferenceProfile, target: dict) -> None:
    if (preflight.profile_fingerprint != profile.fingerprint or preflight.timestamp is None
            or not preflight.matches(profile, as_of=preflight.timestamp)
            or preflight.hardware_fingerprint not in (None, target["hardware_fingerprint"])
            or preflight.state is ValidationState.UNSUPPORTED
            or (preflight.state is ValidationState.UNKNOWN and not target["explore_unknown"])):
        raise ValueError("profile differs from preflight")


def _check_profile_runs(entry: dict, profile: InferenceProfile, target: dict, plan_simulated: bool,
                        order: list[dict]) -> None:
    preflight = ProfileValidation.model_validate(entry["preflight"])
    _check_preflight(preflight, profile, target)
    simulated = plan_simulated or preflight.provenance == "simulated"
    for run in entry["runs"]:
        i = run["ordinal"]
        if (type(i) is not int or not 1 <= i <= len(order)
                or canonical_json(order[i-1]) != canonical_json({k: run[k] for k in order[i-1]})
                or run["provenance"] != ("simulated" if simulated else "measured")
                or canonical_json(run["result"]["runtime"]) != canonical_json(preflight.runtime.model_dump(mode="json"))):
            raise ValueError("run differs from assignment, provenance or runtime")


def _checked_report(path: Path) -> dict:
    """Check the assignment and preflight before joining reviews to a retained run."""
    report = _document(path)
    plan = _document(path.with_name("campaign-plan.json"))
    digest = plan.pop("plan_digest")
    if (report["schema"] != "long-haul-campaign/v1" or plan["schema"] != "long-haul-campaign-plan/v1"
            or hashlib.sha256(canonical_json(plan).encode()).hexdigest() != digest or report["plan_digest"] != digest):
        raise ValueError("campaign report differs from plan")
    targets = {t["profile"]["id"]: t for t in plan["targets"]}
    order = plan["execution_order"]
    if len(targets) != len(plan["targets"]) or len(order) != report["planned"]:
        raise ValueError("invalid campaign plan")
    counts = Counter((row["profile_id"], row["workload"]) for row in order)
    if counts != {(s["profile_id"], s["workload"]): s["planned"] for s in report["summary"]}:
        raise ValueError("assignment differs from plan")
    for entry in report["profiles"]:
        profile = InferenceProfile.model_validate(entry["profile"])
        target = targets.pop(profile.id)
        if canonical_json(entry["profile"]) != canonical_json(target["profile"]):
            raise ValueError("profile differs from plan")
        if entry["runs"]:
            _check_profile_runs(entry, profile, target, plan["simulated"], order)
    if targets:
        raise ValueError("missing planned profile")
    _check_journal(path.with_name("campaign-runs.jsonl"), report)
    return report


def add_commands(sub):
    calibration = sub.add_parser("calibrate", help="measure local copy and optional device and file costs")
    calibration.add_argument("output", type=Path)
    calibration.add_argument("--storage", type=Path, help="directory for a temporary buffered-read probe")
    calibration.add_argument("--network", type=Path, help="outbound measured Link JSON")
    calibration.add_argument("--cuda-library", type=Path)
    calibration.add_argument("--gpu", help="local GPU resource ID")
    calibration.add_argument("--peer", help="optional peer GPU resource ID")
    campaign = sub.add_parser("campaign", help="compare bounded inference profiles on this vessel")
    campaign.add_argument("config", type=Path)
    campaign.add_argument("output", type=Path)
    for command in (calibration, campaign):
        command.add_argument("--vessel-id", default="local")
        command.add_argument("--resource-prefix")
    estimate = sub.add_parser("estimate-transfers", help="price a sequence of transfers offline")
    estimate.add_argument("calibration", type=Path)
    estimate.add_argument("demands", type=Path)
    review = sub.add_parser("review-campaign", help="join independent diagnostics to a campaign")
    review.add_argument("report", type=Path)
    review.add_argument("reviews", type=Path)
    review.add_argument("output", type=Path)


def run(args, discover):
    if args.command == "calibrate":
        vessel = discover(args)
        link = Link.model_validate(_document(args.network)) if args.network else None
        args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
        _write(args.output, "vessel.json", vessel.model_dump(mode="json"))
        sample = calibrate(vessel, storage=args.storage, network=link, cuda_library=args.cuda_library,
                           gpu=args.gpu, peer=args.peer)
        _write(args.output, "calibration.json", sample.model_dump(mode="json"))
        return {"channels": list(sample.rates()), "failures": sample.failures,
                "hardware_fingerprint": sample.hardware_fingerprint}
    if args.command == "estimate-transfers":
        calibration = Calibration.model_validate(_document(args.calibration))
        demands = TypeAdapter(list[TransferDemand]).validate_python(_document(args.demands))
        return estimate_transfers(calibration, demands)
    if args.command == "review-campaign":
        reviews = TypeAdapter(list[Review]).validate_python(_document(args.reviews))
        results = recommend(_checked_report(args.report), reviews)
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(canonical_json(results) + "\n")
        return {"candidate_for_retest": results["candidate_for_retest"], "promotion": "none"}
    return compare(Campaign.model_validate(_document(args.config)), discover(args), args.output)
