"""Opt-in CUDA copy timings in a bounded, dependency-free child interpreter."""
from __future__ import annotations

import ctypes as ct
import json
import math
import os
import re
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import UUID

_SIZE = 4 * 2**20
_REPEATS = 16
_UUID = re.compile(r"gpu-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.ASCII | re.IGNORECASE)
_H2D, _D2H, _D2D = 1, 2, 3  # cudaMemcpyKind


def _checked_ids(library: Path, device_uuid: str, peer_uuid: str | None) -> list[str]:
    if not library.is_absolute() or not library.is_file():
        raise ValueError("CUDA calibration requires an absolute path to an existing trusted runtime library")
    ids = [device_uuid] if peer_uuid is None else [device_uuid, peer_uuid]
    if not all(isinstance(key, str) and _UUID.fullmatch(key) for key in ids):
        raise ValueError("CUDA calibration requires full GPU UUIDs")
    ids = [key.lower() for key in ids]
    if len(set(ids)) != len(ids):
        raise ValueError("peer calibration requires two distinct GPU UUIDs")
    return ids


def _parse_rates(stdout: bytes, expected: set[str]) -> dict[str, float]:
    try:
        rates = json.loads(stdout)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError("invalid CUDA calibration output") from exc
    if (not isinstance(rates, dict) or rates.keys() != expected
            or any(type(rate) is not float or not math.isfinite(rate) or rate <= 0 for rate in rates.values())):
        raise RuntimeError("invalid CUDA calibration rates")
    return rates


def measure_cuda(*, library: Path, device_uuid: str, peer_uuid: str | None = None) -> dict[str, float]:
    """Time synchronized payload bytes/s. Peer copies go from device_uuid to peer_uuid."""
    from ..bounded_process import run_bounded

    ids = _checked_ids(library, device_uuid, peer_uuid)
    # Respect the caller's existing device mask. The child verifies UUIDs before allocating.
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "TEMP", "TMP", "CUDA_VISIBLE_DEVICES",
                                          "CUDA_DEVICE_ORDER") if key in os.environ}
    argv = [sys.executable, "-I", "-S", str(Path(__file__).resolve()), str(library), *ids]
    result = run_bounded(argv, env=env, timeout=20.0, max_output_bytes=4096)
    if result.status != "completed":
        raise RuntimeError(f"CUDA calibration worker: {result.status}")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()[:256] or f"exit {result.returncode}"
        raise RuntimeError(f"CUDA calibration failed: {detail}")
    expected = {"host_to_device", "device_to_host", "device_copy"}
    if peer_uuid is not None:
        expected.add("peer_copy")
    return _parse_rates(result.stdout, expected)


def _call(function, *args):
    code = function(*args)
    if code:
        raise RuntimeError(f"{function.__name__} returned CUDA error {code}")


def _driver(cuda, name):
    # Resolve the two (output pointer, int) functions through this runtime. Avoid
    # guessing the size/layout of a version-specific cudaDeviceProp structure.
    pointer = ct.c_void_p()
    args = (name.encode(), ct.byref(pointer))
    if hasattr(cuda, "cudaGetDriverEntryPointByVersion"):
        _call(cuda.cudaGetDriverEntryPointByVersion, *args, 12000, ct.c_ulonglong(0), None)
    else:
        _call(cuda.cudaGetDriverEntryPoint, *args, ct.c_ulonglong(0), None)
    if not pointer.value:
        raise RuntimeError(f"CUDA driver lacks {name}")
    function = ct.CFUNCTYPE(ct.c_int, ct.c_void_p, ct.c_int)(pointer.value)
    function.__name__ = name
    return function


def _ordinals(cuda, ids):
    count = ct.c_int()
    _call(cuda.cudaGetDeviceCount, ct.byref(count))
    device = _driver(cuda, "cuDeviceGet")
    identify = _driver(cuda, "cuDeviceGetUuid")
    found = {}
    for index in range(count.value):
        handle, raw = ct.c_int(), ct.create_string_buffer(16)
        _call(device, ct.byref(handle), index)
        _call(identify, raw, handle)
        key = "gpu-" + str(UUID(bytes=raw.raw))
        if key in found:
            raise RuntimeError("ambiguous CUDA device UUID")
        found[key] = index
    if any(key not in found for key in ids):
        raise RuntimeError("requested GPU UUID not visible to CUDA")
    return [found[key] for key in ids]


def _rate(cuda, function, *args):
    _call(function, *args)
    _call(cuda.cudaDeviceSynchronize)
    start = time.perf_counter_ns()
    for _ in range(_REPEATS):
        _call(function, *args)
    _call(cuda.cudaDeviceSynchronize)
    elapsed = time.perf_counter_ns() - start
    if elapsed <= 0:
        raise RuntimeError("invalid CUDA timing")
    return _SIZE * _REPEATS * 1e9 / elapsed


def _measure(cuda, ids):
    device, *peers = _ordinals(cuda, ids)
    size = ct.c_size_t(_SIZE)
    with ExitStack() as cleanup:
        def buffer(index):
            _call(cuda.cudaSetDevice, index)
            pointer = ct.c_void_p()
            _call(cuda.cudaMalloc, ct.byref(pointer), size)
            cleanup.callback(_call, cuda.cudaFree, pointer)
            cleanup.callback(_call, cuda.cudaSetDevice, index)
            return pointer

        if peers:
            peer, = peers
            supported = ct.c_int()
            _call(cuda.cudaDeviceCanAccessPeer, ct.byref(supported), device, peer)
            if supported.value != 1:
                raise RuntimeError("direct CUDA peer access unavailable")
            destination = buffer(peer)
            _call(cuda.cudaSetDevice, device)
            _call(cuda.cudaDeviceEnablePeerAccess, peer, 0)
            cleanup.callback(_call, cuda.cudaDeviceDisablePeerAccess, peer)
        source, target = buffer(device), buffer(device)
        host = ct.c_void_p()
        _call(cuda.cudaMallocHost, ct.byref(host), size)
        cleanup.callback(_call, cuda.cudaFreeHost, host)
        ct.memset(host, 0x5A, _SIZE)
        rates = {
            "host_to_device": _rate(cuda, cuda.cudaMemcpy, source, host, size, _H2D),
            "device_copy": _rate(cuda, cuda.cudaMemcpy, target, source, size, _D2D),
            "device_to_host": _rate(cuda, cuda.cudaMemcpy, host, target, size, _D2H),
        }
        if peers:
            rates["peer_copy"] = _rate(cuda, cuda.cudaMemcpyPeer, destination, peer, source, device, size)
        return rates


if __name__ == "__main__":
    try:
        print(json.dumps(_measure(ct.CDLL(sys.argv[1]), sys.argv[2:]), allow_nan=False))
    except (OSError, RuntimeError, AttributeError, ValueError) as exc:
        sys.exit(str(exc)[:256])
