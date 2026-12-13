"""Bounded, counterbalanced comparisons on a single vessel."""
from __future__ import annotations

import hashlib
import math
import os
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from uuid import uuid4

from pydantic import TypeAdapter

from ..hardware import HardwareFingerprint
from ..models import ExecutionMode, InferenceProfile, canonical_json
from ..runtime import (
    ExecutionRequest,
    ExecutionResult,
    FailureClass,
    ProfileValidation,
    RuntimeAdapter,
    ValidationState,
)
from .store import BenchmarkObservation, BenchmarkStore
from .workloads import MatrixWorkload, crew_workloads

__all__ = ["CampaignTarget", "MatrixWorkload", "crew_workloads", "run_campaign"]


@dataclass(frozen=True)
class CampaignTarget:
    adapter: RuntimeAdapter
    profile: InferenceProfile
    explore_unknown: bool = False
    hardware_fingerprint: HardwareFingerprint | None = None

    def __post_init__(self):
        if type(self.explore_unknown) is not bool:
            raise ValueError("explore_unknown must be a boolean")
        TypeAdapter(HardwareFingerprint | None).validate_python(self.hardware_fingerprint)


def _batches(ids: list[str], workloads: Sequence[MatrixWorkload], parallelism: int) -> list[list[dict]]:
    batches: list[list[dict]] = []
    ordinal = 0
    for block in range(max(work.repetitions for work in workloads)):
        start = block % len(ids)
        for profile_id in ids[start:] + ids[:start]:
            previous = None
            for work in workloads:
                if block < work.repetitions:
                    if (work.shape not in ("independent", "shared-prefix")
                            or previous != work.shape or len(batches[-1]) >= parallelism):
                        batches.append([])
                    previous = work.shape
                    ordinal += 1
                    batches[-1].append({"ordinal": ordinal, "profile_id": profile_id,
                                        "workload": work.name, "repetition": block + 1, "batch": len(batches)})
    return batches


def _write(path: Path, record: dict, *, append: bool = False) -> None:
    with path.open("a" if append else "x", encoding="utf-8", newline="\n") as stream:
        stream.write(canonical_json(record) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _preflight(target: CampaignTarget) -> ProfileValidation:
    validation = target.adapter.validate(target.profile.model_copy(deep=True)).model_copy(deep=True)
    if (not validation.matches(target.profile, as_of=datetime.now(UTC))
            or target.adapter.identity() != validation.runtime
            or validation.hardware_fingerprint not in (None, target.hardware_fingerprint)):
        raise ValueError("validation differs from current profile, hardware or runtime")
    return validation


def _execute(target: CampaignTarget, request: ExecutionRequest, validation: ProfileValidation) -> ExecutionResult:
    try:
        result = target.adapter.execute(request.model_copy(deep=True)).model_copy(deep=True)
        if result.request_id != request.request_id or result.runtime != validation.runtime:
            raise ValueError("execution returned a different request or runtime identity")
        if any(value < 0 or not math.isfinite(value) for value in result.timings.model_dump(exclude_none=True).values()):
            raise ValueError("invalid timing or token count")
        if any(value < 0 or not math.isfinite(value) for value in result.diagnostics.values()):
            raise ValueError("invalid diagnostic counter")
        if result.success and (result.error_class is not None or result.error_detail is not None):
            raise ValueError("execution reported both success and error")
        return result
    except Exception as exc:  # noqa: BLE001 - record an injected adapter crash and retire the target
        # A throwing adapter or mismatched result cannot supply a measurement.
        return ExecutionResult(request_id=request.request_id, runtime=validation.runtime, success=False,
                               error_class=FailureClass.SYSTEM, error_detail=f"{type(exc).__name__}: {exc}")


def _observation(profile: InferenceProfile, workload: MatrixWorkload, result: ExecutionResult, *,
                 unverified: bool = True, simulated: bool = False, width: int = 1,
                 hardware_fingerprint: HardwareFingerprint | None = None) -> BenchmarkObservation:
    error = None
    if not result.success:
        label = result.error_class.value if result.error_class else "FAIL"
        error = f"{label}: {result.error_detail or 'execution failed'}"
    return BenchmarkObservation(
        schema_version=3 if unverified else 2,
        placement_evidence="unverified" if unverified else None,
        hardware_fingerprint=hardware_fingerprint,
        runtime=result.runtime,
        profile=profile,
        plan_mode=ExecutionMode.LOCAL,
        resources=profile.participating_resources,
        workload=workload.observed(result.timings, width=width),
        provenance="simulated" if simulated else "measured",
        load_seconds=result.timings.load_seconds,
        ttft_seconds=result.timings.ttft_seconds,
        prefill_tps=result.timings.prefill_tps,
        decode_tps=result.timings.decode_tps,
        error=error,
    )


def _measure_batch(batch: list[dict], cases: dict[str, MatrixWorkload], target: CampaignTarget,
                   validation: ProfileValidation, journal: Path, timeout: float):
    requests = [ExecutionRequest(request_id=str(uuid4()), profile=target.profile, timeout_seconds=timeout,
                                 allow_unknown_runtime=target.explore_unknown, **cases[row["workload"]].request_fields)
                for row in batch]
    runs = [{**row, "request_id": request.request_id, "timeout_seconds": timeout, "width": len(batch)}
            for row, request in zip(batch, requests, strict=True)]
    for run in runs:
        _write(journal, {"event": "started", **run}, append=True)

    def invoke(request):
        started = time.monotonic()
        try:
            result = _execute(target, request, validation)
        except (KeyboardInterrupt, SystemExit) as exc:
            # Persist peer results from the same batch before propagating.
            return exc, time.monotonic() - started
        return result, time.monotonic() - started

    before = time.monotonic()
    try:
        if len(batch) == 1:
            outcomes = [invoke(requests[0])]
        else:
            with ThreadPoolExecutor(max_workers=len(batch)) as workers:
                outcomes = list(workers.map(invoke, requests))
    except (KeyboardInterrupt, SystemExit):
        for run in runs:
            _write(journal, {"event": "interrupted", **run}, append=True)
        raise
    wall = time.monotonic() - before
    interruption = None
    for run, (result, elapsed) in zip(runs, outcomes, strict=True):
        if isinstance(result, (KeyboardInterrupt, SystemExit)):
            _write(journal, {"event": "interrupted", **run}, append=True)
            interruption = result
            continue
        run.update(batch_wall_seconds=wall, elapsed_seconds=elapsed, result=result.model_dump(mode="json"))
        yield run, result
    if interruption is not None:
        raise interruption


def _summary(profiles: dict, cases: dict[str, MatrixWorkload]) -> list[dict]:
    """Only successful requests contribute timings. Keep every failure and skip in the denominator."""
    rows = []
    for profile_id, record in profiles.items():
        grouped = {name: [] for name in cases}
        for run in record["runs"]:
            grouped[run["workload"]].append(run)
        for name, runs in grouped.items():
            valid = [r for r in runs if r["result"]["success"]]
            rows.append({
                "profile_id": profile_id, "workload": name, "shape": cases[name].shape,
                "planned": cases[name].repetitions, "successful": len(valid),
                "failed": len(runs) - len(valid), "skipped": cases[name].repetitions - len(runs),
                "median_elapsed_seconds": median(r["elapsed_seconds"] for r in valid) if valid else None,
            })
    return rows


def run_campaign(targets: Sequence[CampaignTarget], workloads: Sequence[MatrixWorkload],
                 output_dir: str | Path, *, timeout_seconds: float = 120, simulated: bool = False,
                 max_requests: int = 4096, budget_seconds: float = 3600, parallelism: int = 1) -> dict:
    """Compare the same offered requests. A successful call never verifies placement or task completion."""
    shaped = [work if work.shape else work.model_copy(update={"shape": "independent"}) for work in workloads]
    return _run(targets, shaped, Path(output_dir), timeout_seconds, simulated, max_requests, budget_seconds,
                parallelism=parallelism)


def _run(targets: Sequence[CampaignTarget], workloads: Sequence[MatrixWorkload], out: Path,
         timeout_seconds: float, simulated: bool, max_requests: int, budget_seconds: float, *,
         parallelism: int = 1, matrix: dict | None = None, observe: Callable[..., BenchmarkObservation] = _observation,
         validate_execution: Callable[..., ProfileValidation] | None = None) -> dict:
    if type(simulated) is not bool or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                                         for v in (budget_seconds, timeout_seconds)):
        raise ValueError("finite positive time budgets and a boolean simulation flag required")
    if type(parallelism) is not int or not 1 <= parallelism <= 8:
        raise ValueError("parallelism must be an integer from 1 to 8")
    total = len(targets) * sum(work.repetitions for work in workloads)
    if type(max_requests) is not int or not 0 < total <= max_requests:
        raise ValueError("campaign must fit its nonempty request budget")
    by_id = {t.profile.id: replace(t, profile=t.profile.model_copy(deep=True)) for t in targets}
    cases = {work.name: work for work in workloads}
    if (len(by_id) != len(targets) or len(cases) != len(workloads)
            or not all(name.strip() for name in [*by_id, *cases])):
        raise ValueError("campaign needs unique nonblank profile IDs and workload names")
    batches = _batches(list(by_id), workloads, parallelism)
    plan = {
        "schema": "long-haul-campaign-plan/v1", "simulated": simulated,
        "timeout_seconds": timeout_seconds, "budget_seconds": budget_seconds, "max_requests": max_requests,
        "targets": [{"profile": t.profile.model_dump(mode="json"), "explore_unknown": t.explore_unknown,
                     "hardware_fingerprint": t.hardware_fingerprint} for t in by_id.values()],
        "workloads": [w.model_dump(mode="json") for w in workloads], "parallelism": parallelism,
        "execution_order": [entry for batch in batches for entry in batch],
    }
    if matrix is not None:
        plan["matrix"] = matrix
    digest = hashlib.sha256(canonical_json(plan).encode()).hexdigest()
    out.mkdir(parents=True, exist_ok=True)
    journal = out / "campaign-runs.jsonl"
    store = BenchmarkStore(out / "benchmarks.jsonl")
    if any(p.exists() for p in (journal, store.path, out / "campaign-report.json", out / "matrix-report.json")):
        raise FileExistsError("use a fresh output directory for each campaign")
    _write(out / "campaign-plan.json", {**plan, "plan_digest": digest})

    started = time.monotonic()
    deadline = started + budget_seconds
    profiles = {}
    validations = {}
    blocked = {}
    for profile_id, target in by_id.items():
        profile = {"profile": target.profile.model_dump(mode="json"), "preflight": None, "runs": []}
        profiles[profile_id] = profile
        if time.monotonic() >= deadline:
            blocked[profile_id] = "campaign budget exhausted"
        else:
            try:
                check = _preflight(target)
            except Exception as exc:  # noqa: BLE001 - keep a failed adapter preflight in the journal
                blocked[profile_id] = f"{type(exc).__name__}: {exc}"
            else:
                validations[profile_id] = check
                profile["preflight"] = check.model_dump(mode="json")
                if check.state == ValidationState.UNSUPPORTED or (
                        check.state == ValidationState.UNKNOWN and not target.explore_unknown):
                    blocked[profile_id] = check.rationale
        if profile_id in blocked:
            profile["skip_reason"] = blocked[profile_id]
        _write(journal, {"event": "preflight", **profile}, append=True)

    completed = failed = 0
    for batch in batches:
        profile_id = batch[0]["profile_id"]
        target = by_id[profile_id]
        remaining = deadline - time.monotonic()
        if profile_id in blocked or remaining <= 0:
            reason = blocked.get(profile_id, "campaign budget exhausted")
            for entry in batch:
                _write(journal, {"event": "skipped", **entry, "reason": reason}, append=True)
            continue
        validation = validations[profile_id]
        for run, result in _measure_batch(batch, cases, target, validation, journal, min(timeout_seconds, remaining)):
            observation = observe(target.profile, cases[run["workload"]], result, width=len(batch),
                                  hardware_fingerprint=target.hardware_fingerprint,
                                  simulated=simulated or validation.provenance == "simulated")
            store.append(observation)
            run.update(observation_id=observation.id, provenance=observation.provenance)
            _write(journal, {"event": "finished", **run}, append=True)
            profiles[profile_id]["runs"].append(run)
            completed += 1
            if result.success and validate_execution is not None and observation.provenance == "measured":
                measured = validate_execution(target.profile, result, hardware_fingerprint=target.hardware_fingerprint)
                profiles[profile_id]["measured_validation"] = measured.model_dump(mode="json")
            if not result.success:
                failed += 1
                if target.profile.strategy == "managed" and result.error_class in (
                        FailureClass.SYSTEM, FailureClass.RUNTIME, FailureClass.TIMEOUT, FailureClass.INTERRUPTION):
                    # A transport failure can leave work running on this vessel.
                    # Stop admission across profiles until the owner reconciles it.
                    for key in by_id:
                        blocked.setdefault(key, "managed service requires reconciliation")
                if validation.state == ValidationState.UNKNOWN or result.error_class in (
                        FailureClass.SYSTEM, FailureClass.RUNTIME, FailureClass.TIMEOUT, FailureClass.INTERRUPTION):
                    blocked[profile_id] = "prior attempt requires reconciliation"

    report = {
        "schema": "long-haul-campaign/v1", "plan_digest": digest, "benchmark_store": str(store.path),
        "status": "completed" if completed == total and not failed else "partial",
        "planned": total, "completed": completed, "failed": failed, "skipped": total - completed,
        "profiles": list(profiles.values()), "summary": _summary(profiles, cases),
        "elapsed_seconds": time.monotonic() - started,
    }
    _write(out / "campaign-report.json", report)
    return report
