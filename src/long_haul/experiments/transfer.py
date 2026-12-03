"""Frozen, explicitly selected evidence for offline held-out transfer experiments.

This is a data boundary for cooperative offline policies, not a sandbox: callers
must withhold the underlying store and held-out observations from the policy.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..benchmarks import BenchmarkObservation, BenchmarkStore


def _canonical(observation: BenchmarkObservation) -> str:
    return json.dumps(observation.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def _bound(observation: BenchmarkObservation) -> None:
    runtime = observation.runtime
    if (not observation.id or not runtime or not runtime.runtime_id or not runtime.version or not runtime.build_id
            or runtime.runtime_id != observation.profile.runtime_id
            or not observation.profile.artifact.revision or not observation.resources
            or observation.resources != observation.profile.participating_resources):
        raise ValueError("observation needs exact runtime, artifact and resource identities")


@dataclass(frozen=True)
class TransferView:
    """Immutable serialized observation copies available to one offline policy."""
    source_json: tuple[str, ...]
    calibration_json: tuple[str, ...]
    digest: str

    def observations(self) -> tuple[list[BenchmarkObservation], list[BenchmarkObservation]]:
        return ([BenchmarkObservation.model_validate_json(value) for value in self.source_json],
                [BenchmarkObservation.model_validate_json(value) for value in self.calibration_json])


def freeze_transfer_view(store: BenchmarkStore, *, target_resources: frozenset[str],
                         source_ids: tuple[str, ...], calibration_ids: tuple[str, ...],
                         calibration_budget: int) -> TransferView:
    """Freeze approved IDs; the budget counts target observations, not execution time.

    The same ordered ID lists and budget must be used for every compared policy.
    Unselected store records, including target evaluation results, are not returned.
    """
    if not target_resources or any(not item for item in target_resources):
        raise ValueError("target resources must be nonempty")
    if type(calibration_budget) is not int or calibration_budget < 0 or len(calibration_ids) > calibration_budget:
        raise ValueError("invalid or exceeded calibration budget")
    ids = source_ids + calibration_ids
    if len(set(ids)) != len(ids) or any(not item for item in ids):
        raise ValueError("selected observation IDs must be unique and nonempty")
    observations = store.query()
    by_id = {observation.id: observation for observation in observations}
    if len(by_id) != len(observations) or not set(ids) <= by_id.keys():
        raise ValueError("store has duplicate IDs or selected observations are missing")
    for item in ids:
        _bound(by_id[item])
    if any(target_resources.intersection(by_id[item].resources) for item in source_ids):
        raise ValueError("source observations cannot involve target resources")
    if any(set(by_id[item].resources) != target_resources for item in calibration_ids):
        raise ValueError("calibration observations must match target resources exactly")
    source = tuple(_canonical(by_id[item]) for item in source_ids)
    calibration = tuple(_canonical(by_id[item]) for item in calibration_ids)
    payload = json.dumps({"target_resources": sorted(target_resources), "budget": calibration_budget,
                          "source": source, "calibration": calibration}, sort_keys=True, separators=(",", ":"))
    return TransferView(source, calibration, "sha256:" + hashlib.sha256(payload.encode()).hexdigest())
