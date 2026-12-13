"""Bounded, counterbalanced comparisons on a single vessel."""
from __future__ import annotations

import hashlib
import math
import os
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import TypedDict, Unpack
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


@dataclass(frozen=True)
class CampaignLimits:
    """Time, request and concurrency bounds for one campaign."""

    timeout_seconds: float = 120
    simulated: bool = False
    max_requests: int = 4096
    budget_seconds: float = 3600
    parallelism: int = 1


class CampaignOptions(TypedDict, total=False):
    timeout_seconds: float
    simulated: bool
    max_requests: int
    budget_seconds: float
    parallelism: int


def run_campaign(targets: Sequence[CampaignTarget], workloads: Sequence[MatrixWorkload],
                 output_dir: str | Path, **options: Unpack[CampaignOptions]) -> dict:
    """Compare the same offered requests. A successful call never verifies placement or task completion.

    ``options`` are the :class:`CampaignLimits` fields (``timeout_seconds``, ``simulated``,
    ``max_requests``, ``budget_seconds`` and ``parallelism``).
    """
    shaped = [work if work.shape else work.model_copy(update={"shape": "independent"}) for work in workloads]
    return _run(targets, shaped, Path(output_dir), CampaignLimits(**options))


@dataclass
class _CampaignState:
    """Mutable bookkeeping shared by the stages of one campaign run."""

    by_id: dict[str, CampaignTarget]
    cases: dict[str, MatrixWorkload]
    limits: CampaignLimits
    journal: Path
    store: BenchmarkStore
    deadline: float
    observe: Callable[..., BenchmarkObservation]
    validate_execution: Callable[..., ProfileValidation] | None
    profiles: dict = field(default_factory=dict)
    validations: dict = field(default_factory=dict)
    blocked: dict = field(default_factory=dict)
    completed: int = 0
    failed: int = 0


_TRANSPORT_FAILURES = (FailureClass.SYSTEM, FailureClass.RUNTIME, FailureClass.TIMEOUT, FailureClass.INTERRUPTION)


def _validate_limits(limits: CampaignLimits) -> None:
    if type(limits.simulated) is not bool or any(
            type(v) not in (int, float) or not math.isfinite(v) or v <= 0
            for v in (limits.budget_seconds, limits.timeout_seconds)):
        raise ValueError("finite positive time budgets and a boolean simulation flag required")
    if type(limits.parallelism) is not int or not 1 <= limits.parallelism <= 8:
        raise ValueError("parallelism must be an integer from 1 to 8")


def _validate_campaign(targets: Sequence[CampaignTarget], workloads: Sequence[MatrixWorkload],
                       limits: CampaignLimits) -> tuple[dict[str, CampaignTarget], dict[str, MatrixWorkload], int]:
    _validate_limits(limits)
    total = len(targets) * sum(work.repetitions for work in workloads)
    if type(limits.max_requests) is not int or not 0 < total <= limits.max_requests:
        raise ValueError("campaign must fit its nonempty request budget")
    by_id = {t.profile.id: replace(t, profile=t.profile.model_copy(deep=True)) for t in targets}
    cases = {work.name: work for work in workloads}
    if (len(by_id) != len(targets) or len(cases) != len(workloads)
            or not all(name.strip() for name in [*by_id, *cases])):
        raise ValueError("campaign needs unique nonblank profile IDs and workload names")
    return by_id, cases, total


def _build_plan(by_id: dict[str, CampaignTarget], workloads: Sequence[MatrixWorkload],
                batches: list[list[dict]], limits: CampaignLimits, matrix: dict | None) -> dict:
    plan = {
        "schema": "long-haul-campaign-plan/v1", "simulated": limits.simulated,
        "timeout_seconds": limits.timeout_seconds, "budget_seconds": limits.budget_seconds,
        "max_requests": limits.max_requests,
        "targets": [{"profile": t.profile.model_dump(mode="json"), "explore_unknown": t.explore_unknown,
                     "hardware_fingerprint": t.hardware_fingerprint} for t in by_id.values()],
        "workloads": [w.model_dump(mode="json") for w in workloads], "parallelism": limits.parallelism,
        "execution_order": [entry for batch in batches for entry in batch],
    }
    if matrix is not None:
        plan["matrix"] = matrix
    return plan


def _prepare_output(out: Path, plan: dict) -> tuple[str, Path, BenchmarkStore]:
    digest = hashlib.sha256(canonical_json(plan).encode()).hexdigest()
    out.mkdir(parents=True, exist_ok=True)
    journal = out / "campaign-runs.jsonl"
    store = BenchmarkStore(out / "benchmarks.jsonl")
    if any(p.exists() for p in (journal, store.path, out / "campaign-report.json", out / "matrix-report.json")):
        raise FileExistsError("use a fresh output directory for each campaign")
    _write(out / "campaign-plan.json", {**plan, "plan_digest": digest})
    return digest, journal, store


def _preflight_target(state: _CampaignState, profile_id: str, profile: dict) -> None:
    target = state.by_id[profile_id]
    try:
        check = _preflight(target)
    except Exception as exc:  # noqa: BLE001 - keep a failed adapter preflight in the journal
        state.blocked[profile_id] = f"{type(exc).__name__}: {exc}"
        return
    state.validations[profile_id] = check
    profile["preflight"] = check.model_dump(mode="json")
    if check.state == ValidationState.UNSUPPORTED or (
            check.state == ValidationState.UNKNOWN and not target.explore_unknown):
        state.blocked[profile_id] = check.rationale


def _preflight_all(state: _CampaignState) -> None:
    for profile_id, target in state.by_id.items():
        profile = {"profile": target.profile.model_dump(mode="json"), "preflight": None, "runs": []}
        state.profiles[profile_id] = profile
        if time.monotonic() >= state.deadline:
            state.blocked[profile_id] = "campaign budget exhausted"
        else:
            _preflight_target(state, profile_id, profile)
        if profile_id in state.blocked:
            profile["skip_reason"] = state.blocked[profile_id]
        _write(state.journal, {"event": "preflight", **profile}, append=True)


def _note_failure(state: _CampaignState, profile_id: str, validation: ProfileValidation,
                  result: ExecutionResult) -> None:
    state.failed += 1
    if state.by_id[profile_id].profile.strategy == "managed" and result.error_class in _TRANSPORT_FAILURES:
        # A transport failure can leave work running on this vessel.
        # Stop admission across profiles until the owner reconciles it.
        for key in state.by_id:
            state.blocked.setdefault(key, "managed service requires reconciliation")
    if validation.state == ValidationState.UNKNOWN or result.error_class in _TRANSPORT_FAILURES:
        state.blocked[profile_id] = "prior attempt requires reconciliation"


def _run_batch(state: _CampaignState, batch: list[dict], profile_id: str, remaining: float) -> None:
    target = state.by_id[profile_id]
    validation = state.validations[profile_id]
    timeout = min(state.limits.timeout_seconds, remaining)
    for run, result in _measure_batch(batch, state.cases, target, validation, state.journal, timeout):
        observation = state.observe(
            target.profile, state.cases[run["workload"]], result, width=len(batch),
            hardware_fingerprint=target.hardware_fingerprint,
            simulated=state.limits.simulated or validation.provenance == "simulated")
        state.store.append(observation)
        run.update(observation_id=observation.id, provenance=observation.provenance)
        _write(state.journal, {"event": "finished", **run}, append=True)
        state.profiles[profile_id]["runs"].append(run)
        state.completed += 1
        if result.success and state.validate_execution is not None and observation.provenance == "measured":
            measured = state.validate_execution(
                target.profile, result, hardware_fingerprint=target.hardware_fingerprint)
            state.profiles[profile_id]["measured_validation"] = measured.model_dump(mode="json")
        if not result.success:
            _note_failure(state, profile_id, validation, result)


def _run_batches(state: _CampaignState, batches: list[list[dict]]) -> None:
    for batch in batches:
        profile_id = batch[0]["profile_id"]
        remaining = state.deadline - time.monotonic()
        if profile_id in state.blocked or remaining <= 0:
            reason = state.blocked.get(profile_id, "campaign budget exhausted")
            for entry in batch:
                _write(state.journal, {"event": "skipped", **entry, "reason": reason}, append=True)
            continue
        _run_batch(state, batch, profile_id, remaining)


def _final_report(state: _CampaignState, digest: str, total: int, started: float) -> dict:
    return {
        "schema": "long-haul-campaign/v1", "plan_digest": digest, "benchmark_store": str(state.store.path),
        "status": "completed" if state.completed == total and not state.failed else "partial",
        "planned": total, "completed": state.completed, "failed": state.failed,
        "skipped": total - state.completed,
        "profiles": list(state.profiles.values()), "summary": _summary(state.profiles, state.cases),
        "elapsed_seconds": time.monotonic() - started,
    }


def _run(targets: Sequence[CampaignTarget], workloads: Sequence[MatrixWorkload], out: Path,
         limits: CampaignLimits, *, matrix: dict | None = None,
         observe: Callable[..., BenchmarkObservation] = _observation,
         validate_execution: Callable[..., ProfileValidation] | None = None) -> dict:
    by_id, cases, total = _validate_campaign(targets, workloads, limits)
    batches = _batches(list(by_id), workloads, limits.parallelism)
    plan = _build_plan(by_id, workloads, batches, limits, matrix)
    digest, journal, store = _prepare_output(out, plan)

    started = time.monotonic()
    state = _CampaignState(by_id, cases, limits, journal, store, started + limits.budget_seconds,
                           observe, validate_execution)
    _preflight_all(state)
    _run_batches(state, batches)
    report = _final_report(state, digest, total, started)
    _write(out / "campaign-report.json", report)
    return report
