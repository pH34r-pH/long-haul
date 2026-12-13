"""Finite profile search. Recommendations are experimental and never grant admission."""
from __future__ import annotations

import hashlib
import itertools
import math
from collections import defaultdict
from copy import deepcopy
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from ..models import InferenceProfile, canonical_json

Knob = Literal["threads", "context_size", "gpu_layers", "cpu_moe_layers", "draft_depth", "kv_cache", "expert_io"]


class SearchGrid(BaseModel):
    model_config = ConfigDict(extra="forbid")
    axes: dict[Knob, list[StrictInt | StrictStr]] = Field(min_length=1)
    budget: int = Field(strict=True, ge=1, le=128)
    seed: int = Field(default=7, strict=True)

    def expand(self, profile: InferenceProfile) -> list[InferenceProfile]:
        """Select a seeded subset without replacement, independent of JSON key order."""
        if profile.runtime_id != "llama.cpp":
            raise ValueError("launch controls require a llama.cpp profile")
        names = sorted(self.axes)
        if math.prod(len(values) for values in self.axes.values()) > 4096:
            raise ValueError("trial grid exceeds 4096 combinations")
        limits = {"draft_depth": (0, 2), "gpu_layers": (0, 999), "cpu_moe_layers": (0, 32),
                  "threads": (1, 1024), "context_size": (1, 2**31 - 1)}
        choices = {"kv_cache": ("f16", "q8_0"), "expert_io": ("direct", "mmap")}
        for key, values in self.axes.items():
            if not values or len(set(values)) != len(values):
                raise ValueError(f"expected distinct nonempty settings for {key}")
            for value in values:
                if key in limits:
                    lo, hi = limits[key]
                    if type(value) is not int or not lo <= value <= hi:
                        raise ValueError(f"invalid {key}")
                elif value not in choices[key]:
                    raise ValueError(f"invalid {key}")
        trials = []
        for combination in itertools.product(*(self.axes[name] for name in names)):
            options = deepcopy(profile.options) | dict(zip(names, combination, strict=True))
            if "expert_io" in options and not options.get("cpu_moe_layers"):
                continue
            tag = hashlib.sha256(canonical_json(options).encode()).hexdigest()
            trial = profile.model_copy(deep=True, update={"options": options, "id": f"{profile.id}-{tag[:12]}"})
            trials.append((hashlib.sha256(f"{self.seed}:{tag}".encode()).digest(), trial))
        if not trials:
            raise ValueError("no viable combination in grid")
        return [trial for _, trial in sorted(trials)[:self.budget]]


class Review(BaseModel):
    """Caller-approved diagnostic join on one exact completed response."""
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str
    result_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    evaluator: str = Field(pattern=r"\S")
    passed: bool
    verification_seconds: float = Field(ge=0, allow_inf_nan=False)
    # Optional native counters. An unavailable counter stays absent.
    expert_cache_hit_rate: float | None = Field(default=None, ge=0, le=1)
    expert_transfer_bytes: int | None = Field(default=None, ge=0)
    prefetch_accuracy: float | None = Field(default=None, ge=0, le=1)
    storage_stall_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    memory_wait_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    kv_pressure: float | None = Field(default=None, ge=0, le=1)
    speculative_acceptance_rate: float | None = Field(default=None, ge=0, le=1)


def _switch_costs(report: dict, rows: list[dict]) -> list[dict]:
    """Measure changes in the requested model without assuming a cache hit or a reload."""
    if (len(rows) != 2 or len(report["summary"]) != 2
            or any(s["shape"] != "model-switch" for s in report["summary"])):
        raise ValueError("mixed artifacts require a dedicated model-switch experiment")
    if any(row["median_round_seconds"] is None for row in rows):
        return []
    runs = sorted((r for p in report["profiles"] for r in p["runs"]), key=lambda r: r["ordinal"])
    groups = defaultdict(list)
    previous = None
    for ordinal, run in enumerate(runs, start=1):
        if run["ordinal"] != ordinal or run["width"] != 1:
            raise ValueError("expected consecutive serial requests for model-switch")
        current = run["profile_id"]
        if previous is not None:
            groups[current, current != previous].append(run["batch_wall_seconds"])
        previous = current
    costs = []
    for row in rows:
        name = row["profile_id"]
        repeat, switch = groups[name, False], groups[name, True]
        if repeat and switch:
            costs.append({"profile_id": name, "repeats": len(repeat), "switches": len(switch),
                          "median_repeat_seconds": median(repeat), "median_switch_seconds": median(switch),
                          "difference_seconds": median(switch) - median(repeat)})
    return costs


def recommend(report: dict, reviews: list[Review] | None = None) -> dict:
    """Minimize median full-round elapsed time, counting a concurrent batch once."""
    checks = {review.request_id: review for review in reviews or ()}
    if len(checks) != len(reviews or ()) or len({r.evaluator for r in checks.values()}) > 1:
        raise ValueError("duplicate or inconsistent external reviews")
    rows, scores, digests = [], [], {}
    required = defaultdict(set)
    origins = set()
    artifacts = set()
    for entry in report["summary"]:
        if type(entry["planned"]) is not int or not 1 <= entry["planned"] <= 100:
            raise ValueError("invalid campaign size")
        if (entry["workload"], 1) in required[entry["profile_id"]]:
            raise ValueError("duplicate workload assignment")
        required[entry["profile_id"]].update((entry["workload"], i) for i in range(1, entry["planned"] + 1))
    ids = [t["profile"]["id"] for t in report["profiles"]]
    if (not required or len({frozenset(keys) for keys in required.values()}) != 1
            or set(ids) != required.keys() or len(ids) != len(required)):
        raise ValueError("unequal workload assignments")
    for target in report["profiles"]:
        profile = InferenceProfile.model_validate(target["profile"])
        artifacts.add(profile.artifact.key)
        batches, verified, observed = {}, {}, set()
        good = True
        for run in target["runs"]:
            key = (run["workload"], run["repetition"])
            request = run["request_id"]
            result = run["result"]
            origins.add(run.get("provenance"))
            if len(origins) != 1 or not origins <= {"simulated", "measured"}:
                raise ValueError("invalid or mixed campaign provenance")
            if (key not in required[profile.id] or key in observed or request in digests
                    or run["profile_id"] != profile.id or result["request_id"] != request):
                raise ValueError("ambiguous attempt")
            observed.add(key)
            digest = hashlib.sha256(canonical_json(result).encode()).hexdigest()
            digests[request] = digest
            good &= result["success"] is True and bool((result.get("output") or "").strip())
            batch = (key[1], run["batch"])
            wall = run["batch_wall_seconds"]
            if type(wall) not in (int, float) or not math.isfinite(wall) or wall < 0 or batches.setdefault(batch, wall) != wall:
                raise ValueError("invalid batch timing")
            if reviews is not None:
                review = checks.pop(request, None)
                if not review or review.result_sha256 != digest:
                    raise ValueError("missing or mismatched external review")
                good &= review.passed
                verified[batch] = verified.get(batch, 0) + review.verification_seconds
        rounds = defaultdict(float)
        for batch, seconds in batches.items():
            rounds[batch[0]] += seconds + verified.get(batch, 0)
            if not math.isfinite(rounds[batch[0]]):
                raise ValueError("nonfinite round time")
        complete = bool(rounds) and observed == required[profile.id]
        score = median(rounds.values()) if complete and good else None
        if score is not None and not math.isfinite(score):
            raise ValueError("nonfinite median round time")
        if score is not None:
            scores.append((score, profile.id))
        rows.append({"profile_id": profile.id, "profile_fingerprint": profile.fingerprint,
                     "complete": complete, "median_round_seconds": score})
    if checks:
        raise ValueError("unrelated review")
    scores.sort()
    winner = None
    extra = {}
    if len(artifacts) > 1:
        extra["model_switch"] = _switch_costs(report, rows)
    elif len(scores) >= 2 and scores[0][0] < scores[1][0]:
        winner = scores[0][1]
    return {"plan_digest": report["plan_digest"], "promotion": "none", "eligible_for_dispatch": False,
            "provenance": next(iter(origins), None),
            "basis": "elapsed" if reviews is None else "elapsed_plus_external_checks",
            "profiles": rows, "result_sha256": digests, "candidate_for_retest": winner,
            "reviews": [review.model_dump(exclude_none=True) for review in reviews or ()], **extra}
