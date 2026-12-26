"""Device-free checks for the optional isolated CUDA experiment."""
import ctypes as ct
import json
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from long_haul import bounded_process
from long_haul.bounded_process import BoundedResult
from long_haul.experiments import cuda_probe as probe

A = "gpu-01234567-89ab-cdef-0123-456789abcdef"
B = "gpu-11234567-89ab-cdef-0123-456789abcdef"
RATES = {"host_to_device": 1.0, "device_to_host": 2.0, "device_copy": 3.0}


def test_probe_requires_explicit_library_and_distinct_complete_uuids(monkeypatch):
    runner = Mock()
    monkeypatch.setattr(bounded_process, "run_bounded", runner)
    with pytest.raises(ValueError, match="absolute"):
        probe.measure_cuda(library=Path("cudart.dll"), device_uuid=A)
    for source, peer in (("0", B), (A, A.upper()), (A[:12], None)):
        with pytest.raises(ValueError, match="UUID"):
            probe.measure_cuda(library=Path(__file__), device_uuid=source, peer_uuid=peer)
    runner.assert_not_called()


def test_worker_is_bounded_and_validates_every_requested_rate(monkeypatch):
    runner = Mock()
    monkeypatch.setattr(bounded_process, "run_bounded", runner)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1,0")
    monkeypatch.setenv("PYTHONPATH", "unrelated")
    library = Path(__file__)
    runner.return_value = BoundedResult("completed", json.dumps(RATES).encode(), b"", 0)
    assert probe.measure_cuda(library=library, device_uuid=A.upper()) == RATES
    argv, = runner.call_args.args
    kwargs = runner.call_args.kwargs
    assert argv[1:3] == ["-I", "-S"] and argv[-2:] == [str(library), A]
    assert kwargs["env"]["CUDA_VISIBLE_DEVICES"] == "1,0" and "PYTHONPATH" not in kwargs["env"]
    assert 0 < kwargs["timeout"] <= 20 and 0 < kwargs["max_output_bytes"] <= 4096
    with pytest.raises(RuntimeError, match="rates"):
        probe.measure_cuda(library=library, device_uuid=A, peer_uuid=B)
    for rate in (True, 0.0, -1.0, float("nan"), float("inf")):
        payload = json.dumps(RATES | {"device_copy": rate}).encode()
        runner.return_value = BoundedResult("completed", payload, b"", 0)
        with pytest.raises(RuntimeError, match="rates"):
            probe.measure_cuda(library=library, device_uuid=A)
    runner.return_value = BoundedResult("timeout", b"", b"", None)
    with pytest.raises(RuntimeError, match="timeout"):
        probe.measure_cuda(library=library, device_uuid=A)


def test_unloadable_runtime_fails_in_child(tmp_path):
    library = tmp_path / "invalid-cuda-library"
    library.write_bytes(b"fixture")
    with pytest.raises(RuntimeError, match="CUDA calibration failed"):
        probe.measure_cuda(library=library, device_uuid=A)


def test_driver_uuids_resolve_visible_ordinals_and_refuse_mismatches(monkeypatch):
    cuda = Mock()

    def set_count(out):
        out._obj.value = 2
        return 0

    def device(out, index):
        out._obj.value = index + 3
        return 0

    def identify(out, handle):
        out.raw = UUID((B, A)[handle.value - 3][4:]).bytes
        return 0

    cuda.cudaGetDeviceCount = set_count
    monkeypatch.setattr(probe, "_driver", lambda _, name: {"cuDeviceGet": device, "cuDeviceGetUuid": identify}[name])
    assert probe._ordinals(cuda, [A, B]) == [1, 0]
    with pytest.raises(RuntimeError, match="not visible"):
        probe._ordinals(cuda, [A.replace("0123", "0124")])


def test_peer_probe_requires_access_and_synchronizes_each_batch(monkeypatch):
    monkeypatch.setattr(probe, "_ordinals", lambda cuda, ids: [1, 0])
    monkeypatch.setattr(probe, "_SIZE", 64)
    cuda = Mock()
    cuda.cudaDeviceCanAccessPeer.return_value = 0
    with pytest.raises(RuntimeError, match="peer access unavailable"):
        probe._measure(cuda, [A, B])
    cuda.cudaMalloc.assert_not_called()

    def can_access(out, device, peer):
        assert (device, peer) == (1, 0)
        out._obj.value = 1
        return 0

    host = ct.create_string_buffer(64)

    def pin(out, size):
        out._obj.value = ct.addressof(host)
        return 0

    cuda.cudaDeviceCanAccessPeer = can_access
    cuda.cudaMallocHost = pin
    for method in ("cudaMalloc", "cudaSetDevice", "cudaFree", "cudaFreeHost", "cudaMemcpy", "cudaMemcpyPeer",
                   "cudaDeviceSynchronize", "cudaDeviceEnablePeerAccess", "cudaDeviceDisablePeerAccess"):
        getattr(cuda, method).return_value = 0
    rates = probe._measure(cuda, [A, B])
    assert rates.keys() == RATES.keys() | {"peer_copy"}
    assert all(v > 0 for v in rates.values())
    assert cuda.cudaMemcpyPeer.call_count == 1 + probe._REPEATS
    assert cuda.cudaMemcpyPeer.call_args.args[1:4:2] == (0, 1)
    assert cuda.cudaDeviceSynchronize.call_count == 8
    assert cuda.cudaFree.call_count == 3 and cuda.cudaFreeHost.call_count == 1
    cuda.cudaDeviceDisablePeerAccess.assert_called_once_with(0)
