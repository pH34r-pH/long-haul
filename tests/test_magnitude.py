"""Synthetic loopback replies exercise Magnitude's ACN protocol without a model."""
import json
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from long_haul.adapters.magnitude import MagnitudeAdapter
from long_haul.benchmarks import BenchmarkStore
from long_haul.benchmarks.campaign import CampaignTarget, run_campaign
from long_haul.benchmarks.workloads import crew_workloads
from long_haul.models import InferenceProfile, ModelArtifact
from long_haul.runtime import (
    ExecutionRequest,
    FailureClass,
    ProfileValidation,
    RuntimeIdentity,
    ValidationDepth,
    ValidationState,
)

MODEL = "fixture/model@revision"
MODELS = "/inference/v1/models"
CHAT = "/inference/v1/chat/completions"


def _model():
    return {"object": "model", "id": MODEL, "context_length": 4096,
            "top_provider": {"context_length": 4096, "max_completion_tokens": 512}}


def _completion():
    return {
        "object": "chat.completion", "model": MODEL,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": " café\n", "reasoning_content": "private"}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17,
                  "prompt_tokens_details": {"cached_tokens": 8}},
        "timings": {"prompt_n": 4, "cache_n": 8, "predicted_n": 5, "prompt_ms": 50,
                    "predicted_ms": 200, "time_to_first_token_ms": 120},
    }


@contextmanager
def _server(*, listing=None, completion=None, redirect=False, delay=0):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            calls.append((self.path, None))
            self.reply({"object": "list", "data": [_model()]} if listing is None else listing)

        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.reply(_completion() if completion is None else completion)

        def reply(self, value):
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            if delay:
                time.sleep(delay)
            try:
                self.send_response(307 if redirect else 200)
                if redirect:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError:
                pass  # the timeout test has already disconnected

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _fixture():
    profile = InferenceProfile(id="fixture", runtime_id="magnitude", strategy="managed",
                               artifact=ModelArtifact(foundation="synthetic"), participating_resources=["fixture-host"],
                               options={"model_id": MODEL})
    binding = ProfileValidation.for_profile(
        profile, runtime=RuntimeIdentity(runtime_id="magnitude", build_id="simulated"),
        state=ValidationState.UNKNOWN, provenance="simulated", rationale="fixture")
    req = ExecutionRequest(request_id="1", profile=profile, allow_unknown_runtime=True,
                           timeout_seconds=3, **crew_workloads()[0].request_fields)
    return binding, req


def test_magnitude_uses_bound_model_and_native_phase_semantics_without_promoting():
    binding, req = _fixture()
    with _server() as (port, calls):
        adapter = MagnitudeAdapter(port, binding)
        binding.options["model_id"] = "unrelated"
        adapter.identity().build_id = "unrelated"
        adapter.validate(req.profile).options.clear()
        result = adapter.execute(req)
        assert adapter.validate(req.profile).state is ValidationState.UNKNOWN
    assert calls == [(MODELS, None), (CHAT, {
        "model": MODEL, "temperature": 0, "max_tokens": 128, "seed": 7, "stream": False,
        "messages": [{"role": "user", "content": req.prompt}]})]
    assert result.success and result.output == " café\n" and result.runtime.build_id == "simulated"
    assert result.timings.prompt_tokens == 12 and result.timings.generated_tokens == 5
    assert result.timings.ttft_seconds == .12 and result.timings.prefill_tps == 80
    assert result.timings.decode_tps == 20  # first token belongs to prefill
    assert result.diagnostics["cached_prompt_tokens"] == 8 and result.diagnostics["prefill_tokens"] == 4
    assert "private" not in result.model_dump_json()


def test_absent_timings_do_not_imply_a_rate_or_a_cache_miss():
    binding, req = _fixture()
    reply = _completion()
    del reply["timings"], reply["usage"]["prompt_tokens_details"]
    req.seed, req.temperature = 0, 0.6
    with _server(completion=reply) as (port, calls):
        result = MagnitudeAdapter(port, binding).execute(req)
    assert calls[1][1]["seed"] == 0 and calls[1][1]["temperature"] == .6
    assert result.success and result.timings.decode_tps is None and not result.diagnostics


def test_crew_campaign_preserves_simulated_provenance_and_unverified_placement(tmp_path):
    binding, req = _fixture()
    cases = crew_workloads(repetitions=1)
    with _server() as (port, calls):
        target = CampaignTarget(MagnitudeAdapter(port, binding), req.profile, explore_unknown=True)
        report = run_campaign([target], cases, tmp_path, parallelism=2, simulated=True)
    assert report["status"] == "completed" and report["completed"] == len(cases)
    prompts = [body["messages"][0]["content"] for path, body in calls if path == CHAT]
    assert sorted(prompts) == sorted(work.prompt for work in cases)
    rows = BenchmarkStore(tmp_path / "benchmarks.jsonl").query()
    assert len(rows) == len(cases)
    assert all(row.provenance == "simulated" and row.placement_evidence == "unverified" for row in rows)


def test_exploration_needs_permission_and_an_exact_current_profile():
    binding, req = _fixture()
    with _server() as (port, calls):
        adapter = MagnitudeAdapter(port, binding)
        for changes in ({"allow_unknown_runtime": False}, {"prompt_mode": "rendered"}, {"temperature": 3}):
            assert not adapter.execute(req.model_copy(update=changes)).success
        future = binding.model_copy(update={"timestamp": datetime.now(UTC) + timedelta(days=1)})
        assert not MagnitudeAdapter(port, future).execute(req).success
        req.profile.participating_resources.append("other")
        assert adapter.validate(req.profile).state is ValidationState.UNSUPPORTED
        assert not adapter.execute(req).success
        assert not calls


def test_owner_must_pin_runtime_and_model_and_cannot_promote_a_probe():
    binding, req = _fixture()
    for options in ({}, {"model_id": " "}, {"model_id": MODEL, "server_port": 81},
                    {"model_id": MODEL, "transport": "external"}):
        with pytest.raises(ValueError):
            MagnitudeAdapter(80, binding.model_copy(update={"options": options}))
    binding.runtime.build_id = None
    with pytest.raises(ValueError):
        MagnitudeAdapter(80, binding)
    binding.runtime.build_id = "simulated"
    binding.state = ValidationState.SUPPORTED
    with pytest.raises(ValueError, match="measured"):
        MagnitudeAdapter(80, binding)
    binding.depth, binding.provenance = ValidationDepth.EXECUTION, "measured"
    assert MagnitudeAdapter(80, binding).validate(req.profile).state is ValidationState.SUPPORTED


@pytest.mark.parametrize("data", [
    [], [_model(), _model()], [_model() | {"id": MODEL.upper()}], [_model() | {"context_length": True}],
    [_model() | {"context_length": 128}], [_model() | {"top_provider": {"context_length": 4096,
                                                                      "max_completion_tokens": 127}}],
])
def test_invalid_inventory_prevents_dispatch(data):
    binding, req = _fixture()
    with _server(listing={"object": "list", "data": data}) as (port, calls):
        assert not MagnitudeAdapter(port, binding).execute(req).success
        assert calls == [(MODELS, None)]


@pytest.mark.parametrize("changes", [
    {"model": "wrong"}, {"choices": []}, {"choices": [_completion()["choices"][0] | {"finish_reason": "tool_calls"}]},
    {"usage": None}, {"usage": {"prompt_tokens": True, "completion_tokens": 5, "total_tokens": 6}},
    {"usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 99}},
    {"usage": {"prompt_tokens": 12, "completion_tokens": 129, "total_tokens": 141}},
    {"timings": _completion()["timings"] | {"cache_n": 7}},
    {"timings": _completion()["timings"] | {"predicted_ms": -1}},
    {"timings": _completion()["timings"] | {"predicted_n": 6}},
])
def test_mismatched_completion_is_not_evidence(changes):
    binding, req = _fixture()
    with _server(completion=_completion() | changes) as (port, _):
        result = MagnitudeAdapter(port, binding).execute(req)
    assert not result.success and result.error_class is FailureClass.EXECUTION
    assert result.output is None and result.timings.generated_tokens is None and not result.diagnostics


@pytest.mark.parametrize("options", [
    {"redirect": True}, {"listing": b'{"object":"list","data":[],"data":[]}'}, {"listing": b" " * 513},
])
def test_no_redirects_ambiguous_json_or_oversize_responses(options):
    binding, req = _fixture()
    with _server(**options) as (port, calls):
        adapter = MagnitudeAdapter(port, binding, max_json_bytes=512)
        assert not adapter.execute(req).success and calls == [(MODELS, None)]
        req.prompt = "x" * 513
        assert not adapter.execute(req).success and len(calls) == 1


def test_timeout_never_retries():
    binding, req = _fixture()
    req.timeout_seconds = .05
    with _server(delay=.2) as (port, calls):
        result = MagnitudeAdapter(port, binding).execute(req)
    assert result.error_class is FailureClass.TIMEOUT
    assert not result.success and len(calls) <= 1
