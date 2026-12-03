"""Frozen, explicitly selected evidence for offline held-out transfer experiments.

This is a data boundary for cooperative offline policies, not a sandbox: callers
must withhold the underlying store and held-out observations from the policy.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..benchmarks import BenchmarkObservation, BenchmarkStore
from ..models import Vessel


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
    facts_json: str
    digest: str

    def stable_facts(self) -> list[dict]:
        """Return a fresh copy of the reviewed nominal inventory projection."""
        return json.loads(self.facts_json)

    def observations(self) -> tuple[list[BenchmarkObservation], list[BenchmarkObservation]]:
        return ([BenchmarkObservation.model_validate_json(value) for value in self.source_json],
                [BenchmarkObservation.model_validate_json(value) for value in self.calibration_json])


def _ownership(vessels: tuple[Vessel, ...], target_vessel_id: str) -> dict[str, str]:
    owners: dict[str, str] = {}
    vessel_ids: set[str] = set()
    for vessel in vessels:
        if not vessel.id or vessel.id in vessel_ids:
            raise ValueError("inventory vessel IDs must be unique and nonempty")
        vessel_ids.add(vessel.id)
        for resource in vessel.resources:
            if not resource.id or resource.id in owners:
                raise ValueError("inventory resource ownership must be unambiguous")
            owners[resource.id] = vessel.id
    if target_vessel_id not in vessel_ids or target_vessel_id not in owners.values():
        raise ValueError("target vessel must exist and have resources")
    return owners


def _stable_facts(vessels: tuple[Vessel, ...]) -> list[dict]:
    """Project nominal hardware and in-vessel edges, excluding measured state."""
    facts = []
    for vessel in sorted(vessels, key=lambda item: item.id):
        resources = []
        for resource in sorted(vessel.resources, key=lambda item: item.id):
            capacities = sorted((capacity.model_dump(mode="json") for capacity in resource.capacities),
                                key=lambda item: item["kind"])
            resources.append({"id": resource.id, "kind": resource.kind.value, "model": resource.model,
                              "architecture": resource.architecture, "capacities": capacities})
        links = [{"source": link.source, "target": link.target, "kind": link.kind, "direct": link.direct}
                 for link in vessel.links]
        links.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")))
        facts.append({"id": vessel.id, "class_name": vessel.class_name, "resources": resources, "links": links})
    return facts


def _selected_observations(store: BenchmarkStore, ids: tuple[str, ...]) -> dict[str, BenchmarkObservation]:
    if len(set(ids)) != len(ids) or any(not item for item in ids):
        raise ValueError("selected observation IDs must be unique and nonempty")
    observations = store.query()
    by_id = {observation.id: observation for observation in observations}
    if len(by_id) != len(observations) or not set(ids) <= by_id.keys():
        raise ValueError("store has duplicate IDs or selected observations are missing")
    selected = {item: by_id[item] for item in ids}
    for observation in selected.values():
        _bound(observation)
    return selected


def _selected_owners(observation: BenchmarkObservation, owners: dict[str, str]) -> set[str]:
    try:
        return {owners[resource] for resource in observation.resources}
    except KeyError as exc:
        raise ValueError("selected observation has unknown resource ownership") from exc


def freeze_transfer_view(store: BenchmarkStore, *, vessels: tuple[Vessel, ...], target_vessel_id: str,
                         source_ids: tuple[str, ...], calibration_ids: tuple[str, ...],
                         calibration_budget: int) -> TransferView:
    """Freeze approved IDs; the budget counts target observations, not execution time.

    The same ordered ID lists and budget must be used for every compared policy.
    Unselected store records, including target evaluation results, are not returned.
    """
    owners = _ownership(vessels, target_vessel_id)
    if type(calibration_budget) is not int or calibration_budget < 0 or len(calibration_ids) > calibration_budget:
        raise ValueError("invalid or exceeded calibration budget")
    by_id = _selected_observations(store, source_ids + calibration_ids)
    for item in source_ids:
        if target_vessel_id in _selected_owners(by_id[item], owners):
            raise ValueError("source observations cannot involve the target vessel")
    for item in calibration_ids:
        if _selected_owners(by_id[item], owners) != {target_vessel_id}:
            raise ValueError("calibration observations must use only target vessel resources")
    source = tuple(_canonical(by_id[item]) for item in source_ids)
    calibration = tuple(_canonical(by_id[item]) for item in calibration_ids)
    facts = json.dumps(_stable_facts(vessels), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    payload = json.dumps({"target_vessel_id": target_vessel_id, "resource_owners": owners, "stable_facts": facts, "budget": calibration_budget,
                          "source": source, "calibration": calibration}, sort_keys=True, separators=(",", ":"))
    return TransferView(source, calibration, facts, "sha256:" + hashlib.sha256(payload.encode()).hexdigest())
