"""Bounded chat requests to a trusted owner's loopback Magnitude gateway.

The host supplies the build, artifact and resource binding. The served model
listing is a consistency check only. Neither it nor successful text generation
establishes placement, qualification, or cancellation after a timeout.
"""
from __future__ import annotations

import http.client
import json
import math
import time
from datetime import UTC, datetime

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
from .llama_server import _read_json, _remaining


def _count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 2**32 - 1:
        raise ValueError("invalid token count")
    return value


def _context(listing: dict, model_id: str, request: ExecutionRequest) -> int:
    models = listing.get("data")
    if listing.get("object") != "list" or not isinstance(models, list):
        raise ValueError("invalid model listing")
    matches = [item for item in models if isinstance(item, dict) and item.get("id") == model_id]
    if len(matches) != 1 or matches[0].get("object") != "model":
        raise ValueError("expected one exact model")
    model = matches[0]
    context = _count(model.get("context_length"))
    if request.max_tokens >= context or request.context_tokens not in (None, context):
        raise ValueError("incompatible serving context")
    if "top_provider" in model:
        limits = model["top_provider"]
        if (not isinstance(limits, dict) or _count(limits.get("context_length")) != context
                or _count(limits.get("max_completion_tokens")) < request.max_tokens):
            raise ValueError("incompatible serving limits")
    return context


def _milliseconds(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid timing")
    return float(value)


def _rate(tokens: int, milliseconds: float) -> float | None:
    if not tokens or not milliseconds:
        return None
    rate = 1000 * tokens / milliseconds
    if not math.isfinite(rate):
        raise ValueError("invalid token rate")
    return rate


def _usage(reply: dict, context: int, limit: int) -> tuple[Timing, dict]:
    usage = reply.get("usage")
    if not isinstance(usage, dict):
        raise TypeError("missing usage")
    prompt = _count(usage.get("prompt_tokens"))
    generated = _count(usage.get("completion_tokens"))
    if (not prompt or not 0 < generated <= limit or prompt + limit > context
            or _count(usage.get("total_tokens")) != prompt + generated):
        raise ValueError("inconsistent token accounting")
    timing = Timing(prompt_tokens=prompt, generated_tokens=generated)
    diagnostics = {}
    if "prompt_tokens_details" in usage:
        details = usage["prompt_tokens_details"]
        if not isinstance(details, dict) or _count(details.get("cached_tokens")) > prompt:
            raise ValueError("invalid cached prompt count")
        diagnostics["cached_prompt_tokens"] = details["cached_tokens"]
    if "timings" in reply:
        native = reply["timings"]
        if not isinstance(native, dict):
            raise ValueError("invalid timings")
        cached = _count(native.get("cache_n"))
        prefill = _count(native.get("prompt_n"))
        if (cached + prefill != prompt or _count(native.get("predicted_n")) != generated
                or diagnostics.get("cached_prompt_tokens", cached) != cached):
            raise ValueError("timings disagree with usage")
        prefill_ms = _milliseconds(native.get("prompt_ms"))
        decode_ms = _milliseconds(native.get("predicted_ms"))
        timing.ttft_seconds = _milliseconds(native.get("time_to_first_token_ms")) / 1000
        timing.prefill_tps = _rate(prefill, prefill_ms)
        # Magnitude's prompt pass produces the first token (serving/src/chat.rs).
        timing.decode_tps = _rate(generated - 1, decode_ms)
        diagnostics.update(cached_prompt_tokens=cached, prefill_tokens=prefill,
                           prefill_ms=prefill_ms, decode_ms=decode_ms)
    return timing, diagnostics


def _content(reply: dict, model_id: str) -> str:
    choices = reply.get("choices")
    if (reply.get("object") != "chat.completion" or reply.get("model") != model_id
            or not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)):
        raise ValueError("unexpected completion")
    choice = choices[0]
    message = choice.get("message")
    if (_count(choice.get("index")) != 0 or choice.get("finish_reason") not in ("length", "stop")
            or not isinstance(message, dict) or message.get("role") != "assistant"
            or message.get("tool_calls") is not None or not isinstance(message.get("content"), str)
            or not message["content"]):
        raise ValueError("expected one text response")
    message["content"].encode("utf-8")  # reject unpaired surrogate escapes before persistence
    return message["content"]


def _exact_model(model: object) -> bool:
    return isinstance(model, str) and bool(model.strip()) and model == model.strip()


class MagnitudeAdapter:
    """Use an externally managed Magnitude ACN service. The host owns exclusion."""

    runtime_id = "magnitude"

    def __init__(self, port: int, binding: ProfileValidation, *, max_json_bytes: int = 1024 * 1024):
        if type(port) is not int or not 0 < port < 65536:
            raise ValueError("explicit loopback port required")
        if type(max_json_bytes) is not int or max_json_bytes <= 0:
            raise ValueError("positive JSON byte limit required")
        self._check_binding(binding, port)
        self._binding = binding.model_copy(deep=True)
        self._port, self._limit = port, max_json_bytes

    @classmethod
    def _owned(cls, binding: ProfileValidation) -> bool:
        return (binding.runtime.runtime_id == cls.runtime_id and bool((binding.runtime.build_id or "").strip())
                and bool(binding.profile_fingerprint) and binding.strategy == "managed")

    @staticmethod
    def _exact_options(binding: ProfileValidation, bound_port: object, port: int) -> bool:
        return (not binding.options.keys() - {"model_id", "server_port", "transport"}
                and binding.options.get("transport", "magnitude") == "magnitude"
                and type(bound_port) is int and bound_port == port)

    @classmethod
    def _check_binding(cls, binding: ProfileValidation, port: int) -> None:
        model = binding.options.get("model_id")
        bound_port = binding.options.get("server_port", port)
        if not (cls._owned(binding) and _exact_model(model) and cls._exact_options(binding, bound_port, port)):
            raise ValueError("expected an owner-bound managed Magnitude profile and exact model ID")
        if binding.state is ValidationState.SUPPORTED and (
                binding.depth not in {ValidationDepth.EXECUTION, ValidationDepth.BENCHMARK}
                or binding.provenance != "measured"):
            raise ValueError("supported binding requires measured execution evidence")

    def identity(self) -> RuntimeIdentity:
        return self._binding.runtime.model_copy(deep=True)

    def validate(self, profile: InferenceProfile) -> ProfileValidation:
        if self._binding.matches(profile, as_of=datetime.now(UTC)):
            return self._binding.model_copy(deep=True)
        return self._binding.model_copy(deep=True, update={
            "state": ValidationState.UNSUPPORTED, "rationale": "no current Magnitude binding for this profile"})

    def _request(self, path: str, deadline: float, body: bytes | None = None) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self._port, timeout=_remaining(deadline))
        try:
            connection.request("GET" if body is None else "POST", "/inference/v1/" + path,
                               body=body, headers={"Content-Type": "application/json"})
            sock = connection.sock
            sock.settimeout(_remaining(deadline))
            with connection.getresponse() as response:
                return _read_json(response, sock, deadline, self._limit)
        finally:
            connection.close()

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        started = time.monotonic()
        runtime = self.identity()

        def failure(kind: FailureClass, detail: str) -> ExecutionResult:
            return ExecutionResult(request_id=request.request_id, runtime=runtime, success=False,
                                   error_class=kind, error_detail=detail,
                                   timings=Timing(total_seconds=time.monotonic() - started))

        try:
            request = ExecutionRequest.model_validate(request.model_dump())
            validation = self.validate(request.profile)
            if not (validation.state is ValidationState.SUPPORTED or
                    (validation.state is ValidationState.UNKNOWN and request.allow_unknown_runtime)):
                return failure(FailureClass.RUNTIME, validation.rationale)
            if request.prompt_mode != "runtime-default" or request.temperature > 2:
                raise ValueError("unsupported chat request")
            deadline = started + request.timeout_seconds
            model = validation.options["model_id"]
            payload = {"model": model, "messages": [{"role": "user", "content": request.prompt}],
                       "temperature": request.temperature, "max_tokens": request.max_tokens, "stream": False}
            if request.seed is not None:
                payload["seed"] = request.seed
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(body) > self._limit:
                raise ValueError("request exceeds byte limit")
            context = _context(self._request("models", deadline), model, request)
            reply = self._request("chat/completions", deadline, body)
            output = _content(reply, model)
            timing, diagnostics = _usage(reply, context, request.max_tokens)
            _remaining(deadline)
        except TimeoutError:
            return failure(FailureClass.TIMEOUT, "Magnitude request timed out. Check for outstanding server work.")
        except (OSError, http.client.HTTPException):
            return failure(FailureClass.RUNTIME, "Magnitude transport failed. Check for outstanding server work.")
        except (ValueError, TypeError, RecursionError, OverflowError):
            return failure(FailureClass.EXECUTION, "Magnitude request, listing or completion contract failed")
        timing.total_seconds = time.monotonic() - started
        return ExecutionResult(request_id=request.request_id, runtime=runtime, success=True, output=output,
                               timings=timing, diagnostics=diagnostics)
