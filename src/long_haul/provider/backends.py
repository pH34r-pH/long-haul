"""Model server processes behind the gateway: launch commands, readiness, and the shared GPU slot."""
from __future__ import annotations

import http.client
import os
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters.llama_cpp import _device_environment, _probe_environment
from ..adapters.local_llama import SingleCudaOptions, _server_config
from .config import LlamaServerBackend, ModelEntry

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class BackendFailed(RuntimeError):
    pass


def default_slot_path() -> Path:
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "LongHaul" / "llama-slot.lock"
    return Path.home() / ".local" / "state" / "long-haul" / "llama-slot.lock"


class SlotLock:
    """The workstation's single local-model slot.

    It is the same lock `long-haul local` holds while its owned llama-server runs, so a T3 session and
    a native task run never load models onto the same GPUs at once.
    """

    def __init__(self, path: Path | None = None):
        self.path = path or default_slot_path()
        self._file = None

    @property
    def held(self) -> bool:
        return self._file is not None

    def try_acquire(self) -> bool:
        if self._file is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._file = handle
        return True

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


@dataclass(frozen=True)
class Launch:
    argv: list[str]
    environment: dict[str, str]
    working_directory: Path | None
    health_path: str


def _fill(text: str, values: dict[str, str]) -> str:
    for placeholder, value in values.items():
        text = text.replace(placeholder, value)
    return text


def launch_spec(entry: ModelEntry, port: int, key_file: Path, api_key: str) -> Launch:
    backend = entry.backend
    if isinstance(backend, LlamaServerBackend):
        if backend.profile == "generic":
            cache = backend.kv_cache or "q8_0"
            argv = [str(backend.server), "-m", str(backend.model), "--host", "127.0.0.1", "--port", str(port),
                    "-c", str(entry.context), "-np", "1", "-ngl", str(backend.gpu_layers), "-fa", "on",
                    "-ctk", cache, "-ctv", cache, "--jinja", "--no-webui",
                    # A model Pi is told cannot reason must not spend the reply budget on hidden thinking.
                    "--reasoning", "auto" if entry.reasoning else "off"]
            resources = backend.devices.split(",") if backend.devices else []
            placement: dict[str, str] = {}
        else:
            options = SingleCudaOptions(cpu_moe_layers=backend.cpu_moe_layers, draft_depth=backend.draft_depth,
                                        kv_cache=backend.kv_cache)
            argv, resources, placement = _server_config(backend.server, backend.model, port, backend.profile,
                                                        backend.devices, options, context=entry.context)
        argv = [*argv, "--api-key-file", str(key_file), *backend.extra_args]
        environment = _probe_environment("nt" if os.name == "nt" else "posix", dict(os.environ))
        if backend.library_path:
            search = "PATH" if os.name == "nt" else "LD_LIBRARY_PATH"
            environment[search] = os.pathsep.join([*map(str, backend.library_path),
                                                   *filter(None, [environment.get(search)])])
        if resources:
            environment |= _device_environment({"cuda_visible_devices": ",".join(resources)})
        elif backend.profile == "cpu":
            environment["CUDA_VISIBLE_DEVICES"] = "-1"
        return Launch(argv, environment | placement, None, "/health")
    values = {"{port}": str(port), "{context}": str(entry.context)}
    argv = [_fill(part, values) for part in backend.command]  # never put the key on a command line
    environment = dict(os.environ) | {name: _fill(value, values | {"{api_key}": api_key})
                                       for name, value in backend.environment.items()}
    if backend.api_key_environment:
        environment[backend.api_key_environment] = api_key
    return Launch(argv, environment, backend.working_directory, backend.health_path)


def cuda_devices(launch: Launch, timeout: float = 60) -> list[str]:
    """The CUDA devices llama-server can use in `launch`'s environment (`--list-devices`).

    A CUDA build whose cudart/cuBLAS libraries are not found loads no CUDA backend and silently runs
    on the CPU, so callers compare this list with what the profile needs before starting it.
    """
    try:
        done = subprocess.run([launch.argv[0], "--list-devices"], env=launch.environment, capture_output=True,
                              text=True, errors="replace", timeout=timeout, creationflags=_NO_WINDOW, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BackendFailed(f"could not list devices with {launch.argv[0]}: {error}") from error
    return [line.split(":", 1)[0].strip() for line in (done.stdout + done.stderr).splitlines()
            if line.strip().startswith("CUDA") and ":" in line]


def require_cuda(entry: ModelEntry, launch: Launch) -> list[str]:
    """Refuse a CUDA profile that would fall back to the CPU. Returns the visible CUDA devices."""
    backend = entry.backend
    needed = backend.cuda_devices_required if isinstance(backend, LlamaServerBackend) else 0
    if not needed:
        return []
    found = cuda_devices(launch)
    if len(found) < needed:
        raise BackendFailed(
            f"{entry.id}: llama-server sees {len(found)} CUDA device(s) but profile {backend.profile} needs {needed}. "
            "Put the matching cudart and cuBLAS libraries next to llama-server, or list their folder in "
            "backend.library_path, and check the backend's devices")
    return found


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@dataclass
class BackendProcess:
    model_id: str
    process: subprocess.Popen
    port: int
    api_key: str
    log_path: Path
    health_path: str
    started: float = field(default_factory=time.monotonic)
    started_wall: float = field(default_factory=time.time)
    ready_seconds: float | None = None

    def alive(self) -> bool:
        return self.process.poll() is None


def start(model_id: str, launch: Launch, port: int, api_key: str, log_path: Path, job=None) -> BackendProcess:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and log_path.stat().st_size > 32 * 1024 * 1024:
        log_path.replace(log_path.with_suffix(log_path.suffix + ".1"))
    with log_path.open("ab") as log:
        log.write(f"\n== {time.strftime('%Y-%m-%dT%H:%M:%S')} start {model_id} on port {port}\n".encode())
        log.flush()
        process = subprocess.Popen(launch.argv, env=launch.environment, cwd=launch.working_directory,
                                   stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=_NO_WINDOW, start_new_session=os.name != "nt")
    if job is not None:
        kernel, handle = job
        if not kernel.AssignProcessToJobObject(handle, int(process._handle)):
            process.kill()
            process.wait(timeout=10)
            raise BackendFailed(f"could not place {model_id} in the provider's process job")
    return BackendProcess(model_id, process, port, api_key, log_path, launch.health_path)


def _health(port: int, path: str, api_key: str) -> int | None:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {api_key}"})
        response = connection.getresponse()
        response.read()
        return response.status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def wait_ready(backend: BackendProcess, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not backend.alive():
            raise BackendFailed(f"{backend.model_id} exited with code {backend.process.returncode}; "
                                f"see {backend.log_path}")
        if _health(backend.port, backend.health_path, backend.api_key) == 200:
            backend.ready_seconds = round(time.monotonic() - backend.started, 3)
            return
        time.sleep(0.5)
    raise BackendFailed(f"{backend.model_id} was not ready after {timeout:.0f} s; see {backend.log_path}")


def stop(backend: BackendProcess, timeout: float = 15) -> None:
    if backend.alive():
        backend.process.terminate()
        try:
            backend.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            backend.process.kill()
            backend.process.wait(timeout=5)
