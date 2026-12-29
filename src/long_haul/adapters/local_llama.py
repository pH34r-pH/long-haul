"""Explicitly owned single-slot llama-server on a Windows workstation."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..models import InferenceProfile, ModelArtifact
from ..runtime import ExecutionRequest, ProfileValidation, ValidationState
from ..windows_bounded_process import _create_job
from .llama_cpp import LlamaCppAdapter, _device_environment, _probe_environment
from .llama_server import LlamaServerAdapter

CONTEXT = 8192
PROFILES = ("resident-mtp2", "partial-mmap-mtp2", "single-cuda", "cpu")
TEMPLATE = {"enable_thinking": False, "conversational_mode": False}


@dataclass(frozen=True)
class SingleCudaOptions:
    cpu_moe_layers: int | None = None
    draft_depth: int | None = None
    kv_cache: str | None = None
    expert_io: str | None = None


_DEFAULT_CUDA_OPTIONS = SingleCudaOptions()


def _shards(model: Path) -> list[Path]:
    split = re.fullmatch(r"(.+)-(\d{5})-of-(\d{5})\.gguf", model.name)
    if not split:
        return [model]
    if split[2] != "00001" or not 1 <= int(split[3]) <= 128:
        raise ValueError("select the first GGUF shard")
    return [model.with_name(f"{split[1]}-{part:05d}-of-{split[3]}.gguf") for part in range(1, int(split[3]) + 1)]


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@contextmanager
def _lease():
    import msvcrt

    store = Path(os.environ["LOCALAPPDATA"]) / "LongHaul"
    store.mkdir(parents=True, exist_ok=True)
    with (store / "llama-slot.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("a Long Haul local model session already owns this workstation slot") from error
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _owns_listener(port: int, pid: int) -> bool:
    api = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    api.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_bool,
                    ctypes.c_ulong, ctypes.c_uint, ctypes.c_ulong]
    api.restype = ctypes.c_ulong
    size = ctypes.c_ulong()
    # AF_INET, TCP_TABLE_OWNER_PID_LISTENER
    if api(None, ctypes.byref(size), False, 2, 3, 0) != 122:
        raise RuntimeError("could not query Windows listener ownership")
    result = ctypes.create_string_buffer(size.value)
    if api(result, ctypes.byref(size), False, 2, 3, 0) != 0:
        return False  # Connections may change while sizing the table.
    values = memoryview(result).cast("B").cast("I")
    address = int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
    return any(values[row + 1] == address and socket.ntohs(values[row + 2] & 65535) == port and values[row + 5] == pid
               for row in range(1, 1 + 6 * values[0], 6))


def _cuda_devices(strategy: str, devices: str | None) -> list[str]:
    single = strategy == "single-cuda"
    resources = (devices or ("0" if single else "0,1")).split(",")
    required = 1 if single else 2
    if len(resources) != required or len(set(resources)) != required or not all(resources):
        raise ValueError(f"{strategy} requires {required} distinct CUDA device ID(s)")
    return resources


@dataclass(frozen=True)
class _ServerSettings:
    context: int = CONTEXT
    cpu_mmap: bool = False


def _cuda_parameters(options, strategy):
    layers = options.cpu_moe_layers
    if layers is None:
        layers = {"single-cuda": 32, "partial-mmap-mtp2": 16}.get(strategy, 0)
    depth = 2 if options.draft_depth is None else options.draft_depth
    cache = options.kv_cache or "f16"
    if options.expert_io and not layers:
        raise ValueError("--expert-io requires CPU-backed experts")
    return layers, depth, cache


def _server_config(binary, model, port, strategy, devices, options: SingleCudaOptions = _DEFAULT_CUDA_OPTIONS,
                   **settings):
    config = _ServerSettings(**settings)
    context, cpu_mmap = config.context, config.cpu_mmap
    if cpu_mmap and strategy != "cpu":
        raise ValueError("CPU mmap requires the CPU strategy")
    single = strategy == "single-cuda"
    if not single and options != _DEFAULT_CUDA_OPTIONS:
        raise ValueError("expert placement, MTP depth, KV cache and expert I/O overrides require --profile single-cuda")
    args = [str(binary), "-m", str(model), "--host", "127.0.0.1", "--port", str(port), "--alias", "long-haul-local",
            "--no-webui", "-c", str(context), "-np", "1", "--no-context-shift", "--no-warmup",
            "--jinja", "--reasoning", "off", "--cache-ram", "0", "--fit", "off", "-t", "6"]
    if strategy == "cpu":
        args += ["--device", "none", "-ngl", "0"]
        if cpu_mmap:
            args += ["--no-repack", "--load-mode", "mmap", "-b", "64", "-ub", "64"]
        return args, [], {}
    resources = _cuda_devices(strategy, devices)
    layers, depth, cache = _cuda_parameters(options, strategy)
    args += ["-ngl", "99", "-b", "256", "-ub", "256", "-tb", "6", "-fa", "on", "-ctk", cache, "-ctv", cache,
             "--load-mode", "mmap", "--lazy-mode", "on", "-ot", "per_layer_token_embd=CPU"]
    args += ["-sm", "none"] if single else ["-sm", "layer", "-ts", "48,52"]
    args += ["--spec-type", "draft-mtp", "--spec-draft-n-max", str(depth)] if depth else ["--spec-type", "none"]
    placement_env = {}
    if layers:
        args += ["-ncmoe", str(layers), "--moe-cache-mib", "1024", "--moe-cache-cpu-share", "0"]
        if single:
            placement_env["LLAMA_MOE_CACHE_DIRECT_IO"] = "1" if options.expert_io == "direct" else "0"
    return args, resources, placement_env


class LocalCompletion:
    def __init__(self, adapter: LlamaServerAdapter, profile: InferenceProfile, deadline: float):
        self.adapter = adapter
        self.profile = profile
        self.deadline = deadline
        self.generation = {}
        self.adapter.observe = self.observe

    def observe(self, path, reply):
        if path == "/completion":
            self.generation = {"finish": reply.get("stop_type")}

    def prepare(self, messages):
        prompt = self.adapter.apply_template(messages, deadline=self.deadline, template_kwargs=TEMPLATE)
        return prompt, len(self.adapter.tokenize(prompt, deadline=self.deadline))

    def _constrained(self, schema: dict) -> tuple[LlamaServerAdapter, InferenceProfile]:
        # Each grammar changes the profile fingerprint. Only the local owner can
        # create this unqualified binding. Never inherit a measured validation.
        if self.adapter.validate(self.profile).state is not ValidationState.UNKNOWN:
            raise ValueError("schema changes require an owned unqualified local profile")
        profile = self.profile.model_copy(deep=True)
        profile.options["json_schema"] = schema
        binding = ProfileValidation.for_profile(
            profile, runtime=self.adapter.identity(), state=ValidationState.UNKNOWN,
            rationale="request-specific grammar on the owned local server, unverified placement",
        )
        return LlamaServerAdapter(self.adapter.port, binding, observe=self.adapter.observe,
                                  max_json_bytes=self.adapter.max_json_bytes), profile

    def complete(self, prompt: str, prompt_tokens: int, *, max_output: int | None = None,
                 json_schema: dict | None = None, seed: int = 83) -> tuple[str, dict]:
        available = min(4096, CONTEXT - prompt_tokens)
        if max_output is not None:
            available = min(available, max_output)
        adapter, profile = ((self.adapter, self.profile) if json_schema is None else self._constrained(json_schema))
        request = ExecutionRequest(
            request_id=uuid.uuid4().hex, profile=profile, prompt=prompt, prompt_mode="rendered",
            context_tokens=CONTEXT, max_tokens=available, temperature=.6, seed=seed,
            timeout_seconds=min(240, max(.001, self.deadline - time.monotonic())), allow_unknown_runtime=True,
        )
        self.generation = {}
        result = adapter.execute(request)
        if not result.success or result.output is None:
            raise RuntimeError(result.error_detail or "local Qwen inference failed")
        if self.generation.get("finish") != "eos":
            raise RuntimeError("the model did not reach a natural stop; narrow the task")
        timing = result.timings.model_dump() | self.generation
        if json_schema is not None:
            timing["profile_fingerprint"] = adapter.binding.profile_fingerprint
            timing["schema_sha256"] = hashlib.sha256(json.dumps(json_schema, sort_keys=True).encode()).hexdigest()
        return result.output, timing


@contextmanager
def _ready_server(args, env, log_path: Path, adapter: LlamaServerAdapter, port: int, deadline: float):
    with log_path.open("wb") as log:
        kernel, job = _create_job()
        process = None
        try:
            process = subprocess.Popen(args, env=env, stdout=log, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            if not kernel.AssignProcessToJobObject(job, int(process._handle)):
                process.kill()
                raise ctypes.WinError(ctypes.get_last_error())
            while process.poll() is None and time.monotonic() < deadline:
                if _owns_listener(port, process.pid):
                    try:
                        # /tokenize is available only when the requested model loaded.
                        adapter.tokenize("ready", deadline=min(deadline, time.monotonic() + 2))
                    except (OSError, ValueError):
                        pass
                    else:
                        yield
                        return
                time.sleep(.2)
            raise RuntimeError("the owned llama-server did not become ready; see llama-server.log")
        finally:
            closed = bool(kernel.CloseHandle(job))
            if process is not None:
                if not closed:
                    process.kill()
                process.wait(timeout=10)
            if not closed:
                raise OSError("could not close the llama-server process job")


@contextmanager
def local_completion(*, binary: Path, model: Path, strategy: str, devices: str | None,
                     out: Path, deadline: float, **settings) -> Iterator[LocalCompletion]:
    options = settings.pop("options", _DEFAULT_CUDA_OPTIONS)
    if strategy not in PROFILES:
        raise ValueError(f"unknown local profile {strategy}")
    binary, model = binary.resolve(strict=True), model.resolve(strict=True)
    with _lease():
        identity = LlamaCppAdapter(binary).identity()
        if not identity.build_id:
            raise RuntimeError(f"llama-server identity probe failed: {identity.capabilities}")
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        args, resources, placement_env = _server_config(binary, model, port, strategy, devices, options,
                                                        **settings)
        env = _probe_environment("nt", os.environ) | _device_environment(
            {"cuda_visible_devices": ",".join(resources) if resources else "-1"}) | placement_env
        shards = {path.name: _digest(path) for path in _shards(model)}
        # A received answer does not certify accelerator placement.
        identity = identity.model_copy(update={"backends": [], "capabilities": {
            **identity.capabilities, "resident": False, "placement_policy": "local-server-unverified-v1"}})
        profile = InferenceProfile(
            id=strategy, runtime_id="llama.cpp", strategy=strategy, participating_resources=resources or ["cpu"],
            artifact=ModelArtifact(foundation=model.name, auxiliary_artifacts=list(shards.values())),
            options={"transport": "llama-server", "server_port": port, "context_size": CONTEXT, "argv": args[1:],
                     **({"placement_environment": placement_env} if placement_env else {})},
        )
        binding = ProfileValidation.for_profile(
            profile, runtime=identity, state=ValidationState.UNKNOWN,
            rationale="explicit local execution with unverified placement",
        )
        adapter = LlamaServerAdapter(port, binding, max_json_bytes=4 * 1024 * 1024)
        (out / "runtime.json").write_text(json.dumps({"binding": binding.model_dump(mode="json"), "shards": shards},
                                                     indent=2) + "\n", encoding="utf-8")
        with _ready_server(args, env, out / "llama-server.log", adapter, port, deadline):
            yield LocalCompletion(adapter, profile, deadline)
