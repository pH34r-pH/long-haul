"""llama.cpp CLI adapter. Its flags stay wholly at this edge."""
from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

from ..bounded_process import run_bounded
from ..models import InferenceProfile
from ..runtime import (
    ExecutionRequest,
    ExecutionResult,
    FailureClass,
    ProfileValidation,
    RuntimeIdentity,
    Timing,
    ValidationDepth,
    ValidationState,
)

# Only the identity subprocess is covered by these limits. Model inference has
# its own request timeout. These are probe budgets, not dependency version pins.
IDENTITY_TIMEOUT_SECONDS = 5.0
IDENTITY_OUTPUT_BYTES = 16 * 1024
INFERENCE_OUTPUT_BYTES = 1024 * 1024
MAX_BINARY_BYTES = 512 * 1024 * 1024
_ACCELERATED_STRATEGIES = {
    "gpu-offload",
    "gpu_offload",
    "cpu-gpu-split",
    "cpu_gpu_split",
    "multi-gpu",
    "multi_gpu",
}


def _probe_environment(platform: str, parent: dict[str, str]) -> dict[str, str]:
    """Minimal version-probe environment; no inference or loader configuration."""
    if platform == "posix":
        return {"PATH": os.defpath, "LC_ALL": "C"}
    if platform == "nt":
        root = parent.get("SystemRoot") or parent.get("SYSTEMROOT")
        if not root or not PureWindowsPath(root).is_absolute():
            raise ValueError("Windows version probe requires an absolute SystemRoot")
        return {"SystemRoot": root, "PATH": str(PureWindowsPath(root) / "System32")}
    raise ValueError("unsupported version-probe platform")


def _parse_version(output: bytes) -> tuple[str, str | None]:
    try:
        version = output.decode("utf-8").strip()
    except UnicodeDecodeError:
        return "unknown-version", None
    if not version or any(ord(c) < 32 and c not in "\n\r\t" for c in version):
        return "unknown-version", None
    return "ready", version


def _version_probe(binary: Path, timeout: float) -> tuple[str, str | None]:
    """Read a bounded version response from the selected executable."""
    try:
        result = run_bounded([str(binary), "--version"], env=_probe_environment(os.name, os.environ),
                             timeout=timeout, max_output_bytes=IDENTITY_OUTPUT_BYTES)
    except FileNotFoundError:
        return "missing", None
    except PermissionError:
        return "denied", None
    except (OSError, ValueError, NotImplementedError):
        return "unusable", None
    if result.status != "completed":
        return result.status.replace("_", "-"), None
    if result.returncode != 0:
        return "unusable", None
    return _parse_version(result.stdout + result.stderr)


def _parse_timings(stderr: str, total_seconds: float) -> Timing:
    timing = Timing(total_seconds=total_seconds)
    for line in stderr.splitlines():
        lowered = line.lower()
        if "load time" in lowered:
            match = re.search(r"load time\s*=\s*([0-9.]+)\s*ms", line, re.IGNORECASE)
            if match:
                timing.load_seconds = float(match.group(1)) / 1000.0
        elif "prompt eval time" in lowered:
            tokens = re.search(r"/\s*(\d+)\s+tokens?", line, re.IGNORECASE)
            rate = re.search(r"([0-9.]+)\s+tokens per second", line, re.IGNORECASE)
            if tokens:
                timing.prompt_tokens = int(tokens.group(1))
            if rate:
                timing.prefill_tps = float(rate.group(1))
        elif "eval time" in lowered:
            tokens = re.search(r"/\s*(\d+)\s+(?:runs?|tokens?)", line, re.IGNORECASE)
            rate = re.search(r"([0-9.]+)\s+tokens per second", line, re.IGNORECASE)
            if tokens:
                timing.generated_tokens = int(tokens.group(1))
            if rate:
                timing.decode_tps = float(rate.group(1))
    return timing


def _accelerated(profile: InferenceProfile) -> bool:
    return profile.strategy in _ACCELERATED_STRATEGIES


def _gpu_layers(profile: InferenceProfile) -> int:
    value = profile.options.get("gpu_layers", 0)
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0



def _resident_validation(profile: InferenceProfile) -> tuple[ValidationState, str]:
    layers = _gpu_layers(profile)
    if layers < 0:
        return ValidationState.UNSUPPORTED, "resident profile requires nonnegative explicit GPU layers"
    if layers > 0:
        return ValidationState.UNKNOWN, "resident profile requests GPU layers; accelerator placement requires measured qualification"
    return ValidationState.SUPPORTED, "CPU resident prerequisites available; model loading and execution remain unverified"


def _positive_option(options: dict, name: str) -> int | None:
    """Reject coercion and sentinel defaults for explicitly selected resource caps."""
    value = options.get(name)
    if name not in options:
        return None
    if type(value) is not int or not 0 < value <= 2147483647:
        raise ValueError(f"{name} must be an explicit positive integer")
    return value


def _context_arguments(request: ExecutionRequest) -> list[str]:
    # Context allocation is bound to profile identity, not an unchecked per-call
    # override of a previously qualified profile. No silent upward/downward fit.
    context = _positive_option(request.profile.options, "context_size")
    if request.context_tokens is not None and request.context_tokens != context:
        raise ValueError("request context must match the profile context_size")
    if request.prompt_mode == "rendered":
        if request.context_tokens is None:
            raise ValueError("rendered prompts require an explicit matching context")
        if request.max_tokens >= context:
            raise ValueError("context must leave room for input and requested output")
    return [] if context is None else ["--ctx-size", str(context)]


def _completion_arguments(request: ExecutionRequest) -> list[str]:
    options = request.profile.options
    command = _context_arguments(request)
    command.extend(_tuning_arguments(request.profile))
    threads = _positive_option(options, "threads")
    batch_threads = _positive_option(options, "threads_batch")
    if request.seed is not None:
        command.extend(["--seed", str(request.seed)])
    if threads is not None:
        command.extend(["--threads", str(threads)])
    if batch_threads is not None:
        command.extend(["--threads-batch", str(batch_threads)])
    elif request.prompt_mode == "rendered" and threads is not None:
        command.extend(["--threads-batch", str(threads)])
    if request.prompt_mode == "rendered":
        command.extend(_rendered_arguments(request, threads))
    return command


def _tuning_arguments(profile: InferenceProfile) -> list[str]:
    """Explicit trial options for binaries supporting the local executor's MoE flags."""
    opts = profile.options
    command = []
    if "kv_cache" in opts:
        cache = opts["kv_cache"]
        if cache not in ("f16", "q8_0"):
            raise ValueError("unsupported KV cache type")
        command.extend(["-ctk", cache, "-ctv", cache])
    if "draft_depth" in opts:
        depth = opts["draft_depth"]
        if type(depth) is not int or depth not in (0, 1, 2):
            raise ValueError("draft depth must be 0, 1 or 2")
        command.extend(["--spec-type", "draft-mtp", "--spec-draft-n-max", str(depth)]
                       if depth else ["--spec-type", "none"])
    if "cpu_moe_layers" in opts or "expert_io" in opts:
        layers = opts.get("cpu_moe_layers")
        if type(layers) is not int or not 0 <= layers <= 32 or not _accelerated(profile):
            raise ValueError("CPU expert layers require an accelerated profile and a count from 0 to 32")
        command.extend(["-ncmoe", str(layers)])
        if "expert_io" in opts:
            if opts["expert_io"] not in ("direct", "mmap") or not layers:
                raise ValueError("expert I/O requires CPU-backed experts and direct or mmap")
            command.extend(["--moe-cache-mib", "1024", "--moe-cache-cpu-share", "0", "--load-mode", "mmap"])
    return command


def _rendered_arguments(request: ExecutionRequest, threads: int | None) -> list[str]:
    if threads is None:
        raise ValueError("rendered prompts require explicit profile threads")
    if request.temperature > 0 and request.seed is None:
        raise ValueError("stochastic rendered requests require an explicit seed")
    layers = request.profile.options.get("gpu_layers", 0)
    if type(layers) is not int or layers < 0:
        raise ValueError("rendered profile gpu_layers must be a nonnegative integer")
    if request.profile.strategy == "resident" and layers:
        raise ValueError("CPU resident profile cannot request GPU layers")
    # Prepared prompts must not be wrapped, unescaped, echoed, or silently
    # context-shifted. Qualify this exact completion executable before model use.
    return ["--no-conversation", "--no-display-prompt", "--no-escape",
            "--no-context-shift", "--fit", "off"]


def _device_environment(options: dict) -> dict[str, str]:
    env = {}
    visible = options.get("cuda_visible_devices")
    if visible is not None:
        if type(visible) is int and 0 <= visible <= 2147483647:
            visible = str(visible)
        if (not isinstance(visible, str) or len(visible) > 512
                or (visible and visible != "-1" and not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", item)
                                        for item in visible.split(",")))):
            raise ValueError("cuda_visible_devices must be an ordinal or comma-separated device identifiers")
        env["CUDA_VISIBLE_DEVICES"] = visible
    order = options.get("cuda_device_order")
    if order is not None:
        if order not in ("FASTEST_FIRST", "PCI_BUS_ID"):
            raise ValueError("cuda_device_order must be FASTEST_FIRST or PCI_BUS_ID")
        env["CUDA_DEVICE_ORDER"] = order
    return env


def _inference_environment(request: ExecutionRequest) -> dict[str, str]:
    env = _probe_environment(os.name, os.environ) | _device_environment(request.profile.options)
    if "expert_io" in request.profile.options:
        env["LLAMA_MOE_CACHE_DIRECT_IO"] = "1" if request.profile.options["expert_io"] == "direct" else "0"
    return env



def _completion_result(request: ExecutionRequest, runtime: RuntimeIdentity,
                       run: subprocess.CompletedProcess[str], elapsed: float) -> ExecutionResult:
    """Interpret a completed process without changing invocation or timing scope."""
    timings = _parse_timings(run.stderr, elapsed)
    if run.returncode:
        return ExecutionResult(
            request_id=request.request_id,
            runtime=runtime,
            success=False,
            error_class=FailureClass.EXECUTION,
            error_detail=run.stderr[-1000:],
            raw_exit_code=run.returncode,
            timings=timings,
        )
    # In rendered mode stdout is completion-only. A generated prefix equal
    # to the input is real output, not an echo to heuristically remove.
    output = (run.stdout if request.prompt_mode == "rendered"
              else run.stdout.removeprefix(request.prompt).strip())
    return ExecutionResult(
        request_id=request.request_id,
        runtime=runtime,
        success=True,
        output=output,
        timings=timings,
    )


class LlamaCppAdapter:
    runtime_id = "llama.cpp"

    def __init__(
        self,
        binary: str | Path,
        *,
        identity_timeout_seconds: float = IDENTITY_TIMEOUT_SECONDS,
    ):
        if (
            isinstance(identity_timeout_seconds, bool)
            or not math.isfinite(identity_timeout_seconds)
            or not 0 < identity_timeout_seconds <= IDENTITY_TIMEOUT_SECONDS
        ):
            raise ValueError("identity timeout must be finite, positive and at most five seconds")
        # Path('./llama-cli') drops './'; use an absolute path so the version
        # probe and execution address the selected file rather than search PATH.
        self.binary = Path(binary).absolute()
        self.identity_timeout_seconds = identity_timeout_seconds

    def identity(self) -> RuntimeIdentity:
        def unavailable(status: str) -> RuntimeIdentity:
            return RuntimeIdentity(
                runtime_id=self.runtime_id,
                binary_path=str(self.binary),
                capabilities={"identity_probe": status, "resident": False, "identity_probe_environment": "minimal-v1", "inference_environment": "minimal-v1", "process_io": "bounded-v1", "placement_policy": "resident-zero-offload-v1"},
            )

        try:
            before = self.binary.stat()
            if not stat.S_ISREG(before.st_mode):
                return unavailable("unusable")
            if not os.access(self.binary, os.X_OK):
                return unavailable("denied")
            if before.st_size > MAX_BINARY_BYTES:
                return unavailable("binary-size-limit")
            digest = hashlib.sha256()
            with self.binary.open("rb") as stream:
                read_bytes = 0
                while chunk := stream.read(1024 * 1024):
                    read_bytes += len(chunk)
                    if read_bytes > MAX_BINARY_BYTES:
                        return unavailable("binary-size-limit")
                    digest.update(chunk)
            status, version = _version_probe(self.binary, self.identity_timeout_seconds)
            if status != "ready":
                return unavailable(status)
            after = self.binary.stat()
            if (
                (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            ):
                return unavailable("binary-changed")
        except FileNotFoundError:
            return unavailable("missing")
        except PermissionError:
            return unavailable("denied")
        except OSError:
            return unavailable("unusable")
        return RuntimeIdentity(
            runtime_id=self.runtime_id,
            version=version,
            build_id=digest.hexdigest()[:16],
            binary_path=str(self.binary),
            backends=["cpu"],
            capabilities={"resident": True, "identity_probe": "ready", "identity_probe_environment": "minimal-v1", "inference_environment": "minimal-v1", "process_io": "bounded-v1", "placement_policy": "resident-zero-offload-v1"},
        )

    def validate(self, profile: InferenceProfile) -> ProfileValidation:
        runtime = self.identity()
        try:
            _device_environment(profile.options)
            _tuning_arguments(profile)
            option_error = None
        except ValueError as exc:
            option_error = str(exc)
        if option_error:
            state, rationale = ValidationState.UNSUPPORTED, option_error
        elif profile.runtime_id != self.runtime_id:
            state, rationale = ValidationState.UNSUPPORTED, "profile names a different runtime"
        elif runtime.capabilities.get("identity_probe") != "ready":
            state = ValidationState.UNKNOWN
            rationale = "llama.cpp identity probe: " + str(
                runtime.capabilities.get("identity_probe", "unknown")
            )
        elif not profile.options.get("model_path"):
            state, rationale = ValidationState.UNKNOWN, "profile has no adapter model_path option"
        elif not Path(str(profile.options["model_path"])).is_file():
            state, rationale = ValidationState.UNSUPPORTED, "GGUF model artifact is missing"
        elif profile.strategy == "resident":
            state, rationale = _resident_validation(profile)
            if state is ValidationState.SUPPORTED and _tuning_arguments(profile):
                state, rationale = ValidationState.UNKNOWN, "explicit tuning flags require measured qualification"
        elif _accelerated(profile):
            if _gpu_layers(profile) <= 0:
                state = ValidationState.UNSUPPORTED
                rationale = "accelerated profile requires a positive gpu_layers option"
            else:
                state = ValidationState.UNKNOWN
                rationale = (
                    "accelerated profile requires measured execution qualification; "
                    "preflight does not infer CUDA support from GPU presence"
                )
        else:
            state, rationale = (
                ValidationState.UNSUPPORTED,
                "reference adapter does not implement the requested inference strategy",
            )
        return ProfileValidation.for_profile(
            profile, runtime=runtime,
            state=state,
            depth=ValidationDepth.PREFLIGHT,
            rationale=rationale,
            provenance="probe",
        )

    def _command(self, request: ExecutionRequest) -> list[str]:
        options = request.profile.options
        command = [
            str(self.binary),
            "-m",
            str(options["model_path"]),
            "-p",
            request.prompt,
            "-n",
            str(request.max_tokens),
            "--temp",
            str(request.temperature),
        ]
        command.extend(_completion_arguments(request))
        if options.get("no_warmup", True):
            command.append("--no-warmup")
        gpu_layers = _gpu_layers(request.profile)
        if gpu_layers > 0 or request.prompt_mode == "rendered" or request.profile.strategy == "resident":
            command.extend(["-ngl", str(gpu_layers)])
        split_mode = options.get("split_mode")
        if split_mode:
            command.extend(["--split-mode", str(split_mode)])
        tensor_split = options.get("tensor_split")
        if tensor_split:
            if isinstance(tensor_split, (list, tuple)):
                tensor_split = ",".join(str(value) for value in tensor_split)
            command.extend(["--tensor-split", str(tensor_split)])
        main_gpu = options.get("main_gpu")
        if main_gpu is not None and not isinstance(main_gpu, bool):
            command.extend(["--main-gpu", str(main_gpu)])
        return command

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        validation = self.validate(request.profile)
        runtime = validation.runtime
        if not validation.matches(request.profile, as_of=datetime.now(UTC)):
            return ExecutionResult(request_id=request.request_id, runtime=runtime, success=False,
                                   error_class=FailureClass.RUNTIME,
                                   error_detail="validation unavailable for this profile and time")
        if validation.state is ValidationState.UNSUPPORTED or (
            validation.state is ValidationState.UNKNOWN and not request.allow_unknown_runtime
        ):
            return ExecutionResult(
                request_id=request.request_id,
                runtime=runtime,
                success=False,
                error_class=FailureClass.RUNTIME,
                error_detail=validation.rationale,
            )
        started = time.monotonic()
        try:
            command = self._command(request)
            env = _inference_environment(request)
        except ValueError as exc:
            return ExecutionResult(
                request_id=request.request_id, runtime=runtime, success=False,
                error_class=FailureClass.RUNTIME, error_detail=str(exc),
                timings=Timing(total_seconds=time.monotonic() - started),
            )
        try:
            bounded = run_bounded(command, env=env, timeout=request.timeout_seconds, max_output_bytes=INFERENCE_OUTPUT_BYTES)
            if bounded.status != "completed":
                failure = {"timeout": FailureClass.TIMEOUT, "output_limit": FailureClass.RESOURCE}.get(
                    bounded.status, FailureClass.SYSTEM
                )
                return ExecutionResult(request_id=request.request_id, runtime=runtime, success=False,
                                       error_class=failure, error_detail="llama.cpp " + bounded.status,
                                       timings=Timing(total_seconds=time.monotonic() - started))
            run = subprocess.CompletedProcess(command, bounded.returncode,
                                              bounded.stdout.decode("utf-8"), bounded.stderr.decode("utf-8"))
        except UnicodeError:
            return ExecutionResult(request_id=request.request_id, runtime=runtime, success=False,
                                   error_class=FailureClass.EXECUTION, error_detail="llama.cpp output encoding is invalid",
                                   timings=Timing(total_seconds=time.monotonic() - started))
        except (OSError, ValueError, NotImplementedError) as exc:
            return ExecutionResult(request_id=request.request_id, runtime=runtime, success=False,
                                   error_class=FailureClass.RESOURCE, error_detail=f"llama.cpp process failed: {exc}",
                                   timings=Timing(total_seconds=time.monotonic() - started))
        return _completion_result(request, runtime, run, time.monotonic() - started)
