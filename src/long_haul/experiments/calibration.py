"""Bounded vessel microbenchmarks. Cost estimates never become scheduler evidence."""
from __future__ import annotations

import math
import os
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from ..hardware import HardwareFingerprint, hardware_fingerprint
from ..models import Link, Vessel

Rate = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Seconds = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
Channel = Literal["host_copy", "device_copy", "host_to_device", "device_to_host", "peer_copy",
                  "buffered_read", "network"]
_GPU = {"device_copy", "host_to_device", "device_to_host", "peer_copy"}


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class Sample(_Record):
    channel: Channel
    bytes_per_second: tuple[Rate, ...] = Field(min_length=1, max_length=100)
    latency_seconds: Seconds | None = None
    source: str = Field(pattern=r"\S")


class Calibration(_Record):
    schema_version: Literal[1] = 1
    vessel_id: str
    hardware_fingerprint: HardwareFingerprint
    timestamp: AwareDatetime
    provenance: Literal["measured", "simulated"]
    samples: tuple[Sample, ...] = Field(min_length=1, max_length=7)
    failures: tuple[str, ...] = ()

    @model_validator(mode="after")
    def distinct(self):
        if len({s.channel for s in self.samples}) != len(self.samples):
            raise ValueError("duplicate calibration channel")
        if not all(math.isfinite(rate) for rate in self.rates().values()):
            raise ValueError("nonfinite calibration rate")
        return self

    def check(self, vessel: Vessel) -> None:
        if (self.vessel_id != vessel.id
                or self.hardware_fingerprint != hardware_fingerprint([vessel], [r.id for r in vessel.resources])):
            raise ValueError("calibration differs from current vessel hardware")

    def rates(self) -> dict[str, float]:
        return {s.channel: median(s.bytes_per_second) for s in self.samples}


class TransferDemand(_Record):
    channel: Channel
    total_bytes: int = Field(strict=True, gt=0, le=2**63-1)
    operations: int = Field(strict=True, ge=1, le=2**31-1)


def estimate_transfers(calibration: Calibration, demands: list[TransferDemand]) -> dict:
    """Serial, no overlap. Missing startup costs make the estimate partial."""
    if not demands:
        raise ValueError("expected at least one transfer")
    channels = {s.channel: s for s in calibration.samples}
    parts, missing = [], set()
    for demand in demands:
        sample = channels.get(demand.channel)
        if sample is None:
            missing.add(demand.channel)
            continue
        seconds = demand.total_bytes / median(sample.bytes_per_second)
        if sample.latency_seconds is None:
            missing.add(demand.channel + ".latency")
        else:
            seconds += demand.operations * sample.latency_seconds
        if not math.isfinite(seconds):
            raise ValueError("transfer estimate exceeds finite range")
        parts.append({"channel": demand.channel, "seconds": seconds})
    try:
        total = None if missing else math.fsum(p["seconds"] for p in parts)
    except OverflowError:
        raise ValueError("transfer estimate exceeds finite range") from None
    return {"provenance": "estimated", "source": calibration.provenance, "parts": parts,
            "missing": sorted(missing), "seconds": total,
            "eligible_for_dispatch": False}


def _times(operation: Callable[[], object]) -> tuple[float, ...]:
    operation()  # fault in pages and initialize buffers outside the timed samples
    samples = []
    for _ in range(7):
        start = time.perf_counter_ns()
        operation()
        elapsed = time.perf_counter_ns() - start
        if elapsed <= 0:
            raise RuntimeError("probe timer did not advance")
        samples.append(elapsed * 1e-9)
    return tuple(samples)


def _host_copy() -> Sample:
    size = 32 * 2**20
    source, target = bytearray(size), bytearray(size)
    seconds = _times(lambda: target.__setitem__(slice(None), source))
    return Sample(channel="host_copy", bytes_per_second=tuple(size / t for t in seconds),
                  source="bytearray-copy-32MiB/v1")


def _storage(directory: Path) -> Sample:
    # The filesystem cache is intentional. This does not measure direct NVMe I/O.
    size = 8 * 2**20
    with tempfile.TemporaryFile(dir=directory, buffering=0) as stream:
        data = bytearray(os.urandom(size))
        if stream.write(data) != size:
            raise OSError("short calibration write")
        os.fsync(stream.fileno())

        def read(buffer):
            stream.seek(0)
            if stream.readinto(buffer) != len(buffer):
                raise OSError("short calibration read")

        small = memoryview(data)[:4096]
        short = median(_times(lambda: read(small)))
        large = _times(lambda: read(data))
        if min(large) <= short:
            raise ValueError("unresolved buffered read cost")
        rates = tuple((size - len(small)) / (t - short) for t in large)
        intercept = short - len(small) / median(rates)
        return Sample(channel="buffered_read", bytes_per_second=rates,
                      latency_seconds=intercept if intercept >= 0 else None,
                      source=f"warm-read-4KiB-8MiB/v1 {directory.resolve()}")


def network_sample(link: Link, vessel_id: str) -> Sample:
    if (not link.measured or link.kind not in {"tailscale", "ethernet"} or link.source != vessel_id
            or not link.target or link.target == vessel_id or not link.throughput_mbps or link.latency_ms is None):
        raise ValueError("network calibration requires an outbound measured link with latency and throughput")
    return Sample(channel="network", bytes_per_second=(link.throughput_mbps * 125000,),
                  latency_seconds=link.latency_ms / 1000, source=f"{link.kind} to {link.target} via {link.path}")


def _cuda_samples(vessel: Vessel, cuda_library: Path, gpu: str | None, peer: str | None) -> tuple[list[Sample], list[str]]:
    from .cuda_probe import measure_cuda

    uuids = {r.id: r.metadata.get("device_uuid") for r in vessel.resources if r.kind.value == "gpu"}
    if not uuids.get(gpu) or (peer is not None and (not uuids.get(peer) or uuids[peer] == uuids[gpu])):
        raise ValueError("CUDA probes require distinct discovered GPUs with UUIDs")
    try:
        rates = measure_cuda(library=cuda_library, device_uuid=uuids[gpu], peer_uuid=uuids.get(peer))
        if rates.keys() != (_GPU if peer else _GPU - {"peer_copy"}):
            raise ValueError("incomplete CUDA measurement")
        return [Sample(channel=k, bytes_per_second=(v,), source=f"cuda-copy/v1 {gpu} {peer or ''}".strip())
                for k, v in sorted(rates.items())], []
    except (OSError, RuntimeError, ValueError) as exc:
        return [], [f"cuda: {exc}"]


def calibrate(vessel: Vessel, *, storage: Path | None = None, network: Link | None = None,
              cuda_library: Path | None = None, gpu: str | None = None, peer: str | None = None) -> Calibration:
    """The caller supplies freshly discovered local inventory. Optional probes do not run implicitly."""
    if (not gpu) != (cuda_library is None) or (peer and not gpu):
        raise ValueError("specify both CUDA library and GPU resource")
    samples = [_host_copy()]
    failures = []
    if storage is not None:
        try:
            samples.append(_storage(storage))
        except (OSError, RuntimeError, ValueError) as exc:
            failures.append(f"buffered_read: {exc}")
    if network is not None:
        samples.append(network_sample(network, vessel.id))
    if cuda_library is not None:
        cuda_samples, cuda_failures = _cuda_samples(vessel, cuda_library, gpu, peer)
        samples.extend(cuda_samples)
        failures.extend(cuda_failures)
    return Calibration(vessel_id=vessel.id, timestamp=datetime.now(UTC), provenance="measured",
                       hardware_fingerprint=hardware_fingerprint([vessel], [r.id for r in vessel.resources]),
                       samples=tuple(samples), failures=tuple(failures))
