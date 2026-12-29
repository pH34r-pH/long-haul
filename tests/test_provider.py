"""Long Haul local provider: configuration, Pi agent, T3 entry, lifecycle switch and gateway."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from long_haul.provider import backends, lifecycle, pi_agent, t3_settings
from long_haul.provider.admission import AdmissionCache, Decision, evaluate
from long_haul.provider.backends import SlotLock, launch_spec
from long_haul.provider.config import (
    AdmissionHook,
    HarnessProfile,
    ProviderConfig,
    ReadinessCheck,
    load,
    missing_files,
)
from long_haul.provider.gateway import (
    Gateway,
    Manager,
    ProviderUnavailable,
    Telemetry,
    summarize,
    usage_from,
)
from long_haul.provider.harness import shape, trim_text
from long_haul.provider.layout import Layout
from long_haul.provider.scheduler import TASK_NAME, task_enabled, task_xml

FAKE_SERVER = Path(__file__).parent / "fixtures" / "fake_openai_server.py"
CURRENT = lifecycle.InstallOptions(runtime="current")
LEGACY = lifecycle.InstallOptions(runtime="current", replace_legacy=True)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _three_models(tmp_path: Path, **changes) -> dict:
    for name in ("llama-server.exe", "Qwen4-UD-IQ2_XXS-00001-of-00002.gguf", "Qwen4-UD-IQ2_XXS-00002-of-00002.gguf",
                 "qwen3.5-9b.gguf", "pi.cmd", "python.exe", "serve_anchorage.py"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    config = {
        "port": 8812,
        "default_model": "qwen4-35b-a3b",
        "pi": {"binary": str(tmp_path / "pi.cmd"), "tools": ["read", "edit", "write", "bash"]},
        "models": [
            {"id": "qwen4-35b-a3b", "label": "Qwen4 35B A3B (GGUF)", "context": 32768,
             "backend": {"kind": "llama-server", "server": str(tmp_path / "llama-server.exe"),
                         "model": str(tmp_path / "Qwen4-UD-IQ2_XXS-00001-of-00002.gguf"),
                         "profile": "resident-mtp2", "devices": "0,1"}},
            {"id": "qwen4-35b-a3b-lamq", "label": "Qwen4 35B A3B (LookAtMyQuant)", "context": 8192, "max_output": 2048,
             "backend": {"kind": "command",
                         "command": [str(tmp_path / "python.exe"), str(tmp_path / "serve_anchorage.py"),
                                     "--port", "{port}", "--context", "{context}"],
                         "environment": {"CUDA_VISIBLE_DEVICES": "GPU-00000000-test"},
                         "api_key_environment": "LAMQ_API_KEY"}},
            {"id": "qwen3.5-9b", "label": "Qwen3.5 9B", "context": 49152, "max_output": 8192,
             "backend": {"kind": "llama-server", "server": str(tmp_path / "llama-server.exe"),
                         "model": str(tmp_path / "qwen3.5-9b.gguf"), "profile": "generic", "devices": "1"}},
        ],
    }
    return config | changes


def _write_config(tmp_path: Path, **changes) -> Path:
    path = tmp_path / "provider.json"
    path.write_text(json.dumps(_three_models(tmp_path, **changes)), encoding="utf-8")
    return path


# -- configuration -----------------------------------------------------------------------------
def test_config_needs_unique_ids_and_a_listed_default(tmp_path):
    raw = _three_models(tmp_path)
    with pytest.raises(ValueError, match="unique"):
        ProviderConfig.model_validate(raw | {"models": raw["models"] + raw["models"][:1]})
    with pytest.raises(ValueError, match="default_model"):
        ProviderConfig.model_validate(raw | {"default_model": "missing"})
    with pytest.raises(ValueError, match="max_output"):
        bad = json.loads(json.dumps(raw))
        bad["models"][1]["max_output"] = 8192
        ProviderConfig.model_validate(bad)


def test_a_variant_takes_its_base_models_serving_settings(tmp_path):
    raw = _three_models(tmp_path)
    raw["models"].append({"id": "qwen4-35b-a3b-full", "label": "Qwen4 (full T3 tools)", "variant_of": "qwen4-35b-a3b"})
    config = ProviderConfig.model_validate(raw)
    variant, base = config.model("qwen4-35b-a3b-full"), config.model("qwen4-35b-a3b")
    assert (variant.backend, variant.context, variant.max_output) == (base.backend, base.context, base.max_output)
    assert config.serving("qwen4-35b-a3b-full") is base and config.serving("qwen3.5-9b").id == "qwen3.5-9b"
    assert ProviderConfig.model_validate(config.model_dump()) == config  # a normalized config loads again
    assert missing_files(config) == []
    with pytest.raises(ValueError, match="only its label and harness"):
        ProviderConfig.model_validate(raw | {"models": raw["models"][:-1] + [raw["models"][-1] | {"context": 8192}]})
    for base_id in ("missing", "qwen4-35b-a3b-full"):
        chained = raw["models"] + [{"id": "chained", "label": "Chained", "variant_of": base_id}]
        with pytest.raises(ValueError):
            ProviderConfig.model_validate(raw | {"models": chained})


def test_relative_paths_resolve_from_the_config_folder(tmp_path):
    raw = _three_models(tmp_path)
    raw["models"][2]["backend"]["model"] = "qwen3.5-9b.gguf"
    path = tmp_path / "provider.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert load(path).model("qwen3.5-9b").backend.model == (tmp_path / "qwen3.5-9b.gguf").resolve()


def test_each_backend_kind_gets_its_launch_command(tmp_path):
    config = ProviderConfig.model_validate(_three_models(tmp_path))
    key_file = tmp_path / "backend.key"

    qwen4 = launch_spec(config.model("qwen4-35b-a3b"), 41000, key_file, "secret")
    text = " ".join(qwen4.argv)
    assert "-c 32768" in text and "--spec-type draft-mtp --spec-draft-n-max 2" in text and "-sm layer" in text
    assert qwen4.argv[-2:] == ["--api-key-file", str(key_file)] and "secret" not in text
    assert qwen4.environment["CUDA_VISIBLE_DEVICES"] == "0,1" and qwen4.health_path == "/health"

    dense = launch_spec(config.model("qwen3.5-9b"), 41001, key_file, "secret")
    assert "-ngl 99" in " ".join(dense.argv) and "-c 49152" in " ".join(dense.argv)
    assert "--reasoning off" in " ".join(dense.argv)  # reasoning: false in the config
    assert dense.environment["CUDA_VISIBLE_DEVICES"] == "1"

    lamq = launch_spec(config.model("qwen4-35b-a3b-lamq"), 41002, key_file, "secret")
    assert lamq.argv[-4:] == ["--port", "41002", "--context", "8192"]
    assert lamq.environment["LAMQ_API_KEY"] == "secret" and "secret" not in " ".join(lamq.argv)
    assert lamq.environment["CUDA_VISIBLE_DEVICES"] == "GPU-00000000-test"


def test_profile_option_mismatches_are_rejected_before_install(tmp_path):
    raw = _three_models(tmp_path)
    raw["models"][0]["backend"]["cpu_moe_layers"] = 8  # only single-cuda takes placement overrides
    config = ProviderConfig.model_validate(raw)
    with pytest.raises(ValueError, match="single-cuda"):
        launch_spec(config.model("qwen4-35b-a3b"), 1, tmp_path / "k", "x")


def test_library_path_is_searched_first_by_the_server(tmp_path):
    raw = _three_models(tmp_path)
    raw["models"][0]["backend"]["library_path"] = [str(tmp_path / "cuda" / "bin")]
    config = ProviderConfig.model_validate(raw)
    launch = launch_spec(config.model("qwen4-35b-a3b"), 41000, tmp_path / "k", "x")
    search = "PATH" if sys.platform == "win32" else "LD_LIBRARY_PATH"
    assert launch.environment[search].split(";" if sys.platform == "win32" else ":")[0] == str(tmp_path / "cuda" / "bin")


def test_device_listing_is_parsed_from_llama_server(monkeypatch, tmp_path):
    listing = ("Available devices:\n"
               "  CUDA0: NVIDIA GeForce GTX 1070 (8191 MiB, 7215 MiB free)\n"
               "  CUDA1: NVIDIA GeForce GTX 1070 (8191 MiB, 7215 MiB free)\n")
    monkeypatch.setattr(backends.subprocess, "run",
                        lambda *a, **k: backends.subprocess.CompletedProcess(a, 0, listing, ""))
    launch = backends.Launch(["llama-server.exe"], {}, None, "/health")
    assert backends.cuda_devices(launch) == ["CUDA0", "CUDA1"]


def test_a_cuda_profile_that_would_run_on_the_cpu_is_refused(monkeypatch, tmp_path):
    config = ProviderConfig.model_validate(_three_models(tmp_path))
    qwen4, dense = config.model("qwen4-35b-a3b"), config.model("qwen3.5-9b")
    launch = launch_spec(qwen4, 1, tmp_path / "k", "x")
    monkeypatch.setattr(backends, "cuda_devices", lambda launch, timeout=60: [])
    with pytest.raises(backends.BackendFailed, match="sees 0 CUDA device.*needs 2.*library_path"):
        backends.require_cuda(qwen4, launch)
    monkeypatch.setattr(backends, "cuda_devices", lambda launch, timeout=60: ["CUDA0"])
    with pytest.raises(backends.BackendFailed, match="needs 2"):
        backends.require_cuda(qwen4, launch)
    assert backends.require_cuda(dense, launch_spec(dense, 1, tmp_path / "k", "x")) == ["CUDA0"]
    lamq = config.model("qwen4-35b-a3b-lamq")
    assert backends.require_cuda(lamq, launch_spec(lamq, 1, tmp_path / "k", "x")) == []  # not a llama-server


def test_install_reports_a_runtime_without_cuda_libraries(tmp_path, fake_gateway, monkeypatch):
    monkeypatch.setattr(lifecycle, "require_cuda", backends.require_cuda)
    monkeypatch.setattr(backends, "cuda_devices", lambda launch, timeout=60: [])
    with pytest.raises(lifecycle.ProviderError, match="qwen4-35b-a3b: llama-server sees 0 CUDA device"):
        lifecycle.install(_write_config(tmp_path), layout=Layout(tmp_path / "root"), settings=tmp_path / "s.json",
                          scheduler=FakeScheduler(), options=CURRENT)
    assert not (tmp_path / "root").exists()


# -- Pi agent and T3 entry ---------------------------------------------------------------------
def test_one_pi_provider_lists_every_model_with_sized_compaction(tmp_path):
    config = ProviderConfig.model_validate(_three_models(tmp_path))
    written = pi_agent.write_agent_dir(tmp_path / "agent", config, "gateway-key")
    models = json.loads(written[0].read_text(encoding="utf-8"))["providers"]["long-haul"]
    assert models["baseUrl"] == "http://127.0.0.1:8812/v1" and models["apiKey"] == "gateway-key"
    assert [m["id"] for m in models["models"]] == ["qwen4-35b-a3b", "qwen4-35b-a3b-lamq", "qwen3.5-9b"]
    assert [m["contextWindow"] for m in models["models"]] == [32768, 8192, 49152]
    settings = json.loads(written[1].read_text(encoding="utf-8"))
    assert settings["defaultProvider"] == "long-haul" and settings["defaultModel"] == "qwen4-35b-a3b"
    overrides = settings["compaction"]["modelOverrides"]
    assert overrides["long-haul/qwen4-35b-a3b-lamq"] == {"reserveTokens": 2048, "keepRecentTokens": 2730}
    assert overrides["long-haul/qwen3.5-9b"] == {"reserveTokens": 12288, "keepRecentTokens": 16384}
    for context in (8192, 32768, 49152, 131072):
        sizes = pi_agent.compaction_for(context)
        assert context - sizes["reserveTokens"] > sizes["keepRecentTokens"]  # compaction has room to work


def test_t3_backup_is_taken_once_and_other_settings_survive(tmp_path):
    settings = tmp_path / "settings.json"
    original = {"idleCompaction": "off", "providerInstances": {"codex": {"driver": "codex"}}}
    settings.write_text(json.dumps(original), encoding="utf-8")
    backup = tmp_path / "backup.json"
    config = ProviderConfig.model_validate(_three_models(tmp_path))
    entry = t3_settings.instance(config, tmp_path / "agent", tmp_path / "pi.cmd", enabled=False)

    assert t3_settings.backup_once(settings, backup)
    t3_settings.put_instance(settings, "long_haul", entry)
    assert not t3_settings.backup_once(settings, backup)
    assert json.loads(backup.read_text(encoding="utf-8")) == original
    assert entry["config"]["launchArgs"] == "--no-approve --tools read,edit,write,bash"

    assert t3_settings.set_enabled(settings, "long_haul", True)
    saved = t3_settings.read(settings)
    assert saved["providerInstances"]["long_haul"]["enabled"] is True
    assert saved["providerInstances"]["long_haul"]["config"]["enabled"] is True
    assert t3_settings.remove_instance(settings, "long_haul")["driver"] == "pi"
    assert t3_settings.read(settings) == original


# -- lifecycle ---------------------------------------------------------------------------------
class FakeScheduler:
    def __init__(self, on_run=None):
        self.tasks: dict[str, str] = {}
        self.on_run = on_run
        self.ended: list[str] = []

    def create(self, name, xml):
        self.tasks[name] = xml

    def _flag(self, name, enabled):
        self.tasks[name] = re.sub(r"(<AllowStartOnDemand>true</AllowStartOnDemand>\s*<Enabled>)(true|false)",
                                  rf"\g<1>{str(enabled).lower()}", self.tasks[name])

    def enable(self, name):
        self._flag(name, True)

    def disable(self, name):
        self._flag(name, False)

    def run(self, name):
        assert task_enabled(self.tasks[name])
        if self.on_run:
            self.on_run()

    def end(self, name):
        self.ended.append(name)

    def delete(self, name):
        self.tasks.pop(name, None)

    def export(self, name):
        return self.tasks.get(name)


@pytest.fixture
def fake_gateway(monkeypatch, tmp_path):
    state = {"up": False}
    monkeypatch.setattr(lifecycle, "gateway_up", lambda port: state["up"])
    monkeypatch.setattr(lifecycle, "_port_taken", lambda port: False)
    monkeypatch.setattr(lifecycle, "LEGACY_NODE", tmp_path / "no-legacy-node.json")
    monkeypatch.setattr(lifecycle, "require_cuda", lambda entry, launch: [])  # fake binaries cannot run

    def request(port, method, path, key=None, timeout=2):
        if path == "/admin/shutdown":
            state["up"] = False
            return 202, {"stopping": True}
        if path == "/admin/status":
            return 200, {"backend": None, "admission": None}
        return None

    monkeypatch.setattr(lifecycle, "_request", request)
    return state


def test_install_then_switch_on_and_off_then_uninstall(tmp_path, fake_gateway):
    settings = tmp_path / "t3" / "settings.json"
    settings.parent.mkdir()
    original = {"idleCompaction": "off", "providerInstances": {"codex": {"driver": "codex"}}}
    settings.write_text(json.dumps(original), encoding="utf-8")
    layout = Layout(tmp_path / "root")
    scheduler = FakeScheduler(on_run=lambda: fake_gateway.update(up=True))
    args = {"layout": layout, "settings": settings, "scheduler": scheduler}

    report = lifecycle.install(_write_config(tmp_path), options=CURRENT, **args)
    assert report["state"] == "off" and report["default_model"] == "qwen4-35b-a3b"
    assert not task_enabled(scheduler.export(TASK_NAME)) and not fake_gateway["up"]
    assert t3_settings.get_instance(settings, "long_haul")["enabled"] is False
    assert json.loads(layout.t3_backup.read_text(encoding="utf-8")) == original
    assert (layout.agent / "models.json").is_file() and layout.gateway_key.is_file()

    on = lifecycle.turn_on(**args)
    assert on["on"] and on["t3"] == {"instance": "long_haul", "registered": True, "enabled": True}
    off = lifecycle.turn_off(**args)
    assert not off["on"] and off["t3"]["enabled"] is False and off["installed"]
    assert layout.manifest.is_file() and TASK_NAME in scheduler.tasks  # off is not uninstall
    assert lifecycle.turn_on(**args)["on"]

    removed = lifecycle.uninstall(**args)
    assert not layout.root.exists() and TASK_NAME not in scheduler.tasks
    assert t3_settings.read(settings) == original
    assert removed["removed"][0] == f"scheduled task {TASK_NAME!r}"
    assert lifecycle.status(**args) == {"installed": False, "root": str(layout.root)}


def test_reinstall_requires_off_and_keeps_the_original_backup(tmp_path, fake_gateway):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"providerInstances": {}}), encoding="utf-8")
    layout = Layout(tmp_path / "root")
    scheduler = FakeScheduler(on_run=lambda: fake_gateway.update(up=True))
    args = {"layout": layout, "settings": settings, "scheduler": scheduler}
    lifecycle.install(_write_config(tmp_path), options=CURRENT, **args)
    lifecycle.turn_on(**args)
    with pytest.raises(lifecycle.ProviderError, match="provider is on"):
        lifecycle.install(_write_config(tmp_path), options=CURRENT, **args)
    lifecycle.turn_off(**args)
    lifecycle.install(_write_config(tmp_path, idle_seconds=600), options=CURRENT, **args)
    assert json.loads(layout.t3_backup.read_text(encoding="utf-8")) == {"providerInstances": {}}
    assert json.loads(layout.config.read_text(encoding="utf-8"))["idle_seconds"] == 600


@pytest.mark.skipif(sys.platform != "win32", reason="the command shim is a Windows .cmd file")
def test_shim_runs_the_private_cli_from_path_and_uninstall_removes_it(tmp_path, fake_gateway, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("PATH", str(home / ".local" / "bin"))
    layout = Layout(tmp_path / "root")
    shim = lifecycle.write_shim(layout, layout.venv / "Scripts" / "long-haul.exe")
    assert shim == home / ".local" / "bin" / "long-haul-provider.cmd"
    line = shim.read_text(encoding="utf-8")
    assert line.startswith(f'@"{layout.venv / "Scripts" / "long-haul.exe"}" provider %* --root "{layout.root}"')
    assert line.rstrip().endswith("& exit /b")

    monkeypatch.setenv("PATH", str(tmp_path / "elsewhere"))
    assert lifecycle.write_shim(layout, Path("long-haul.exe")) is None  # never writes outside PATH

    settings = tmp_path / "settings.json"
    args = {"layout": layout, "settings": settings, "scheduler": FakeScheduler()}
    lifecycle.install(_write_config(tmp_path), options=CURRENT, **args)
    manifest = json.loads(layout.manifest.read_text(encoding="utf-8"))
    layout.manifest.write_text(json.dumps(manifest | {"shim": str(shim)}), encoding="utf-8")
    assert str(shim) in lifecycle.uninstall(**args)["removed"] and not shim.exists()


def test_uninstall_from_the_private_environment_defers_the_folder_delete(tmp_path, fake_gateway, monkeypatch):
    layout = Layout(tmp_path / "root")
    args = {"layout": layout, "settings": tmp_path / "settings.json", "scheduler": FakeScheduler()}
    lifecycle.install(_write_config(tmp_path), options=CURRENT, **args)
    deferred = []
    monkeypatch.setattr(lifecycle.sys, "executable", str(layout.venv / "Scripts" / "python.exe"))
    monkeypatch.setattr(lifecycle, "_delete_after_exit", lambda root, shim: deferred.append((root, shim)))
    report = lifecycle.uninstall(**args)
    assert deferred == [(layout.root, None)] and layout.root.exists()
    assert TASK_NAME not in args["scheduler"].tasks and "removed when this command exits" in report["removed"][-1]


def test_replace_legacy_retires_the_single_model_provider_and_can_restore_it(tmp_path, fake_gateway):
    legacy_entry = {"driver": "pi", "displayName": "Long Haul Fleet", "enabled": True}
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"providerInstances": {lifecycle.LEGACY_INSTANCE: legacy_entry}}), encoding="utf-8")
    layout = Layout(tmp_path / "root")
    scheduler = FakeScheduler()
    legacy_xml = task_xml(user="PC\\me", command=Path("pythonw.exe"), arguments="t3_provider.py serve",
                          working_directory=tmp_path, enabled=True)
    scheduler.create(lifecycle.LEGACY_TASK, legacy_xml)
    args = {"layout": layout, "settings": settings, "scheduler": scheduler}

    report = lifecycle.install(_write_config(tmp_path), options=LEGACY, **args)
    assert lifecycle.LEGACY_TASK not in scheduler.tasks
    assert t3_settings.get_instance(settings, lifecycle.LEGACY_INSTANCE) is None
    assert report["legacy"]["instance"]["value"] == legacy_entry
    assert lifecycle.LEGACY_TASK in scheduler.ended

    restored = lifecycle.uninstall(restore_legacy=True, **args)["restored"]
    assert len(restored) == 2 and lifecycle.LEGACY_TASK in scheduler.tasks
    assert t3_settings.get_instance(settings, lifecycle.LEGACY_INSTANCE) == legacy_entry


def test_private_environment_always_receives_the_current_source(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(lifecycle.subprocess, "run", lambda argv, **_: calls.append(argv))
    layout = Layout(tmp_path / "root")
    python = lifecycle._venv_python(layout.venv)
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")  # an existing environment: no `venv` call
    lifecycle._prepare_runtime(layout, "venv", tmp_path / "src")
    assert [call[-1] for call in calls] == [str(tmp_path / "src")] * 2
    assert "--force-reinstall" not in calls[0]  # dependencies first
    assert {"--force-reinstall", "--no-deps"} <= set(calls[1])  # same version, new code: replace it


def test_install_lists_missing_model_files(tmp_path, fake_gateway):
    raw = _three_models(tmp_path)
    raw["models"][0]["backend"]["model"] = str(tmp_path / "absent.gguf")
    path = tmp_path / "provider.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(lifecycle.ProviderError, match="absent.gguf"):
        lifecycle.install(path, layout=Layout(tmp_path / "root"), settings=tmp_path / "s.json",
                          scheduler=FakeScheduler(), options=CURRENT)
    assert not (tmp_path / "root").exists()


# -- gateway -----------------------------------------------------------------------------------
def _gateway_config(port: int, admission: dict | None = None) -> ProviderConfig:
    models = [{"id": name, "label": name.title(), "context": 4096, "max_output": 512, "startup_seconds": 30,
               "backend": {"kind": "command", "api_key_environment": "FAKE_KEY",
                           "command": [sys.executable, str(FAKE_SERVER), "--port", "{port}", "--name", name,
                                       "--key-env", "FAKE_KEY"]}}
              for name in ("alpha", "beta")]
    return ProviderConfig.model_validate({"port": port, "default_model": "alpha", "models": models,
                                          **({"admission": admission} if admission else {})})


@pytest.fixture
def gateway(tmp_path):
    running = []

    def build(admission=None, idle_seconds=None):
        config = _gateway_config(_free_port(), admission)
        layout = Layout(tmp_path / f"root{len(running)}")
        layout.ensure()
        manager = Manager(config, layout, telemetry=Telemetry(layout.logs / "requests.jsonl"),
                          slot=SlotLock(tmp_path / "slot.lock"), idle_seconds=idle_seconds, wait_seconds=60)
        server = Gateway(config, manager, "gateway-key")
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        running.append(server)
        return server, layout

    yield build
    for server in running:
        server.stop()
        server.server_close()


def _call(port, method, path, body=None, key="gateway-key"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response.status, data


def _chat(port, model, stream=False, tools=None):
    body = {"model": model, "stream": stream, "messages": [{"role": "system", "content": "be brief"},
                                                            {"role": "user", "content": "hello"}]}
    if tools:
        body["tools"] = tools
    return _call(port, "POST", "/v1/chat/completions", body)


def test_gateway_needs_its_key_and_lists_every_model(gateway):
    server, _ = gateway()
    port = server.config.port
    assert _call(port, "GET", "/healthz", key=None)[0] == 200
    assert _call(port, "GET", "/v1/models", key=None)[0] == 401
    assert _call(port, "GET", "/v1/models", key="wrong")[0] == 401
    status, body = _call(port, "GET", "/v1/models")
    assert status == 200 and [m["id"] for m in json.loads(body)["data"]] == ["alpha", "beta"]
    assert _call(port, "POST", "/v1/chat/completions", {"model": "gamma", "messages": []})[0] == 404


def _records(layout: Layout) -> list[dict]:
    lines = (layout.logs / "requests.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_gateway_starts_switches_and_streams_one_model_at_a_time(gateway):
    server, _ = gateway()
    port = server.config.port
    tool = {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}
    status, body = _chat(port, "alpha", tools=[tool])
    assert status == 200
    assert json.loads(body)["choices"][0]["message"]["content"] == "alpha:alpha"
    assert server.manager.status()["backend"]["model"] == "alpha"
    assert server.manager.status()["backend"]["state"] == "ready"

    status, body = _chat(port, "beta", stream=True)
    assert status == 200
    assert b"data: [DONE]" in body
    assert b'"beta"' in body
    assert server.manager.status()["backend"]["model"] == "beta"


def test_gateway_logs_switches_and_request_sizes(gateway):
    server, layout = gateway()
    tool = {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}
    _chat(server.config.port, "alpha", tools=[tool])
    _chat(server.config.port, "beta", stream=True)
    records = _records(layout)
    assert [r["model"] for r in records if r["event"] == "backend_ready"] == ["alpha", "beta"]
    stopped = [r for r in records if r["event"] == "backend_stopped"]
    assert [(r["model"], r["reason"]) for r in stopped] == [("alpha", "switch")]
    first, second = (r for r in records if r["event"] == "request")
    assert all(r["queue_s"] >= 0 and r["backend_s"] >= 0 for r in (first, second))
    assert (first["tools"], first["tool_names"], first["cold_start"]) == (1, ["read"], True)
    assert first["usage"]["prompt_tokens"] == 11
    assert (second["stream"], second["timings"]["predicted_n"]) == (True, 3)
    assert second["chars"]["user"] > 0


def test_a_variant_runs_on_its_base_server_with_its_own_harness(tmp_path):
    port = _free_port()
    base = _gateway_config(port).model_dump()
    base["models"][0]["harness"] = {"tools_allow": ["read"]}
    base["models"] = [*base["models"], {"id": "alpha-full", "label": "Alpha, every tool", "variant_of": "alpha"}]
    config = ProviderConfig.model_validate(base)
    layout = Layout(tmp_path / "root")
    layout.ensure()
    manager = Manager(config, layout, telemetry=Telemetry(layout.logs / "requests.jsonl"),
                      slot=SlotLock(tmp_path / "slot.lock"), wait_seconds=60)
    server = Gateway(config, manager, "gateway-key")
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    try:
        received = {}
        for model in ("alpha", "alpha-full", "alpha"):
            status, reply = _call(port, "POST", "/v1/chat/completions",
                                  {"model": model, "messages": [{"role": "user", "content": "hi"}], "tools": T3_LIKE})
            assert status == 200
            received[model] = json.loads(reply)["received_tools"]
    finally:
        server.stop()
        server.server_close()
    assert received == {"alpha": ["read"], "alpha-full": _names({"tools": T3_LIKE})}
    records = _records(layout)
    assert [r["model"] for r in records if r["event"] == "backend_ready"] == ["alpha"]
    assert not [r for r in records if r["event"] == "backend_stopped" and r["reason"] == "switch"]
    requests = [r for r in records if r["event"] == "request"]
    assert [(r["model"], r.get("served_by"), r["cold_start"]) for r in requests] == [
        ("alpha", None, True), ("alpha-full", "alpha", False), ("alpha", None, False)]


def test_gateway_defers_when_the_admission_policy_says_no(gateway):
    hook = {"command": [sys.executable, "-c",
                        "import json; print(json.dumps({'admitted': False, 'mode': 'streaming'}))"]}
    server, _ = gateway(admission=hook)
    status, body = _chat(server.config.port, "alpha")
    error = json.loads(body)["error"]
    assert status == 503 and error["type"] == "admission_deferred" and "mode streaming" in error["message"]
    assert server.manager.status()["backend"] is None


def _hook(code: str, **extra) -> AdmissionHook:
    return AdmissionHook(command=(sys.executable, "-c", code), **extra)


ADMIT = "import json; print(json.dumps({'admitted': True}))"
DENY = "import json, sys; print(json.dumps({'admitted': False, 'mode': 'streaming'})); sys.exit(3)"
SLOW = "import time; time.sleep(5)"


def test_admission_answers_are_told_apart_from_failures_to_answer():
    assert evaluate(_hook(ADMIT)).admitted
    deny = evaluate(_hook(DENY))
    assert (deny.admitted, deny.answered, deny.reason) == (False, True, "mode streaming")
    for code in (SLOW, "import sys; sys.exit(1)", "print('no json here')"):
        decision = evaluate(_hook(code, timeout_seconds=0.5))
        assert (decision.admitted, decision.answered) == (False, False), code


def _set_policy(manager: Manager, hook: AdmissionHook) -> None:
    manager.admission = AdmissionCache(hook)
    manager.config = manager.config.model_copy(update={"admission": hook})


@pytest.mark.parametrize("maintenance", [True, False])
def test_overlap_never_extends_a_negative_admission(gateway, maintenance):
    server, layout = gateway(admission={"command": [sys.executable, "-c", ADMIT]})
    manager = server.manager
    active = manager.acquire("alpha")
    _set_policy(manager, _hook(DENY))
    if maintenance:
        manager.maintain()
    assert _chat(server.config.port, "alpha")[0] == 503
    assert active.alive() and manager.status()["backend"]["in_flight"] == 1
    assert manager.status()["backend"]["state"] == "draining"
    manager.release()
    assert manager.status()["backend"] is None and not active.alive()
    assert next(r for r in _records(layout) if r["event"] == "backend_stopped")["drain_s"] >= 0
    _set_policy(manager, _hook(ADMIT))
    assert _chat(server.config.port, "alpha")[0] == 200


def test_unanswered_policy_rejects_new_work_during_grace_and_recovers(gateway, monkeypatch):
    server, _ = gateway(admission={"command": [sys.executable, "-c", ADMIT]})
    manager = server.manager
    active = manager.acquire("alpha")
    monkeypatch.setattr(manager.admission, "get", lambda: Decision(False, "timeout", answered=False))
    with pytest.raises(ProviderUnavailable, match="timeout"):
        manager.acquire("alpha")
    assert active.alive()
    monkeypatch.setattr(manager.admission, "get", lambda: Decision(True, "recovered"))
    assert manager.acquire("alpha") is active
    manager.release()
    manager.release()
    assert manager.status()["backend"]["in_flight"] == 0


def test_one_refresh_outside_request_lock_does_not_starve_switch(gateway, monkeypatch):
    server, _ = gateway(admission={"command": [sys.executable, "-c", ADMIT]})
    manager = server.manager
    active = manager.acquire("alpha")
    entered, resume = threading.Event(), threading.Event()
    checks = []

    def check(max_age=None):
        checks.append(max_age)
        entered.set()
        assert resume.wait(5)
        return Decision(False, "reserved")

    monkeypatch.setattr(manager.admission, "get", check)
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(manager.maintain)
        assert entered.wait(3)
        second = pool.submit(manager.maintain)
        second.result(timeout=2)
        switch = pool.submit(manager.acquire, "beta")
        later = pool.submit(manager.acquire, "alpha")
        assert manager.status()["backend"]["in_flight"] == 1
        resume.set()
        first.result(timeout=3)
        for pending in (switch, later):
            with pytest.raises(ProviderUnavailable, match="reserved"):
                pending.result(timeout=3)
        assert checks == [None] and active.alive()
    manager.release()
    assert not active.alive()


def test_expired_positive_answer_is_rechecked_at_boundary_even_during_use(gateway, monkeypatch):
    from long_haul.provider import admission

    server, _ = gateway(admission={"command": ["fixture"], "recheck_seconds": 5})
    manager = server.manager
    answers = iter([Decision(True, "initial"), Decision(False, "reserved")])
    monkeypatch.setattr(admission, "evaluate", lambda _hook: next(answers))
    active = manager.acquire("alpha")
    manager.admission._checked_at -= 5
    with pytest.raises(ProviderUnavailable, match="reserved"):
        manager.acquire("alpha")
    assert active.alive()
    manager.release()
    assert not active.alive()


def test_expired_admission_during_startup_never_returns_a_backend(gateway, monkeypatch):
    server, _ = gateway(admission={"command": ["fixture"]})
    manager = server.manager
    answers = iter([Decision(True, "initial"), Decision(False, "reserved")])
    monkeypatch.setattr(manager.admission, "get", lambda **_: next(answers))
    with pytest.raises(ProviderUnavailable, match="reserved"):
        manager.acquire("alpha")
    assert manager.status()["backend"] is None
    assert not manager.status()["slot_held"]


def test_a_loaded_model_outlasts_a_slow_policy_but_not_an_answered_no(gateway):
    server, layout = gateway(admission={"command": [sys.executable, "-c", ADMIT]})
    manager, port = server.manager, server.config.port
    assert _chat(port, "alpha")[0] == 200
    _set_policy(manager, _hook(SLOW, timeout_seconds=0.5, unanswered_grace_seconds=60))
    manager.maintain()
    assert manager.status()["backend"]["model"] == "alpha"  # one timeout does not cost a reload
    _set_policy(manager, _hook(SLOW, timeout_seconds=0.5, unanswered_grace_seconds=0))
    manager.maintain()
    assert manager.status()["backend"] is None  # a policy that stays silent past the grace unloads it
    _set_policy(manager, _hook(ADMIT))
    assert _chat(port, "alpha")[0] == 200
    _set_policy(manager, _hook(DENY))
    manager.maintain()
    assert manager.status()["backend"] is None  # an answered no unloads at once
    records = _records(layout)
    assert [r["event"] for r in records].count("admission_unanswered") == 1
    reasons = [r["reason"] for r in records if r["event"] == "backend_stopped"]
    assert reasons[0].startswith("admission: no answer for") and reasons[1] == "admission: mode streaming"


def test_gateway_shares_the_workstation_slot_with_native_runs(gateway, tmp_path):
    server, _ = gateway()
    native = SlotLock(tmp_path / "slot.lock")
    assert native.try_acquire()
    try:
        status, body = _chat(server.config.port, "alpha")
        assert status == 503 and json.loads(body)["error"]["type"] == "slot_busy"
    finally:
        native.release()
    assert _chat(server.config.port, "alpha")[0] == 200
    assert not native.try_acquire()  # the provider now holds it


@pytest.fixture
def backend_processes(monkeypatch):
    """Use real manager ownership and locking, replacing only process and HTTP operations."""
    processes = []

    def start(model_id, launch, port, api_key, log_path):
        process = SimpleNamespace(pid=100 + len(processes), returncode=None)
        process.poll = lambda: process.returncode
        processes.append(process)
        return backends.BackendProcess(model_id, process, port, api_key, log_path, launch.health_path)

    monkeypatch.setattr(backends, "start", start)
    monkeypatch.setattr(backends, "attach_job", lambda *_: None)
    monkeypatch.setattr(backends, "_health", lambda *_: 200)
    monkeypatch.setattr(backends, "stop", lambda backend: setattr(backend.process, "returncode", 0))
    return processes


@pytest.mark.parametrize("stop_fails", [False, True])
def test_operator_unload_serializes_replacement_with_slot_release(tmp_path, monkeypatch, stop_fails, backend_processes):
    layout = Layout(tmp_path)
    slot = SlotLock(tmp_path / "slot.lock")
    manager = Manager(_gateway_config(8812), layout, telemetry=Telemetry(layout.logs / "requests.jsonl"),
                      slot=slot, wait_seconds=0)
    entered, resume = threading.Event(), threading.Event()

    def stop(backend):
        if backend.model_id == "alpha":
            entered.set()
            assert resume.wait(5)
            if stop_fails:
                raise OSError("stop unconfirmed")
        backend.process.returncode = 0

    monkeypatch.setattr(backends, "stop", stop)
    contender = SlotLock(slot.path)
    try:
        manager.acquire("alpha")
        manager.release()
        with ThreadPoolExecutor(max_workers=1) as pool:
            unloading = pool.submit(manager.unload, "operator request")
            try:
                assert entered.wait(3)
                assert not manager.unload("duplicate")
                with pytest.raises(ProviderUnavailable, match="busy"):
                    manager.acquire("beta")
            finally:
                resume.set()
            if stop_fails:
                with pytest.raises(OSError, match="unconfirmed"):
                    unloading.result(timeout=3)
                with pytest.raises(ProviderUnavailable, match="slot"):
                    manager.acquire("beta")
                assert not contender.try_acquire()
                assert manager.status()["backend"]["state"] == "stop_unconfirmed"
                stop_fails = False
                assert manager.unload("retry")
                assert contender.try_acquire()
                return
            assert unloading.result(timeout=3)
        assert manager.acquire("beta").model_id == "beta"
        assert not contender.try_acquire()
        manager.release()
    finally:
        manager.close()
        slot.release()
        contender.release()


@pytest.mark.parametrize("failure", ["job", "health", "metadata"])
def test_startup_failure_retains_process_and_slot_until_exit(gateway, backend_processes, monkeypatch, tmp_path, failure):
    server, _ = gateway()
    manager = server.manager
    contender = SlotLock(tmp_path / "slot.lock")

    def fail(*_):
        raise backends.BackendFailed("startup failed")

    if failure == "job":
        monkeypatch.setattr(backends, "attach_job", fail)
    elif failure == "health":
        monkeypatch.setattr(backends, "wait_ready", fail)
    else:
        _configure_readiness(manager, {"context_field": "n_ctx"})
        monkeypatch.setattr(backends, "_metadata", lambda *_: {"n_ctx": 128})
    stop = backends.stop
    monkeypatch.setattr(backends, "stop", lambda _: None)  # returned without confirming exit
    with pytest.raises(ProviderUnavailable, match="stop unconfirmed"):
        manager.acquire("alpha")
    assert manager.status()["backend"] == {
        "model": "alpha", "state": "stop_unconfirmed", "generation": 1, "pid": 100}
    assert manager.status()["slot_held"] and not contender.try_acquire()
    with pytest.raises(ProviderUnavailable, match="slot"):
        manager.acquire("beta")
    assert len(backend_processes) == 1
    assert _call(server.config.port, "POST", "/admin/unload")[0] == 503
    assert not contender.try_acquire()
    monkeypatch.setattr(backends, "stop", stop)
    assert manager.unload("retry")
    assert backend_processes[0].returncode == 0 and manager.status()["backend"] is None
    assert contender.try_acquire()
    contender.release()


def test_unload_during_start_rejects_late_readiness_and_releases_before_reloading(
        gateway, backend_processes, monkeypatch, tmp_path):
    server, layout = gateway()
    manager = server.manager
    entered, cancelled, resume = threading.Event(), threading.Event(), threading.Event()

    def wait_ready(backend, entry, cancellation):
        if backend.generation == 1:
            entered.set()
            assert cancellation.wait(5)
            cancelled.set()
            assert resume.wait(5)  # simulate a successful response arriving after unload

    monkeypatch.setattr(backends, "wait_ready", wait_ready)
    with ThreadPoolExecutor(max_workers=3) as pool:
        loading = pool.submit(manager.acquire, "alpha")
        assert entered.wait(3)
        assert manager.status()["backend"]["state"] == "starting"
        unloading = pool.submit(manager.unload, "operator")
        try:
            assert cancelled.wait(3)
            assert manager.status()["backend"]["state"] == "cancelling"
            assert not unloading.done() and not SlotLock(tmp_path / "slot.lock").try_acquire()
            later = pool.submit(manager.acquire, "alpha")
            assert len(backend_processes) == 1
        finally:
            resume.set()
        with pytest.raises(ProviderUnavailable, match="startup cancelled"):
            loading.result(timeout=3)
        assert unloading.result(timeout=3)
        assert later.result(timeout=3).generation == 2
    assert backend_processes[0].returncode == 0
    assert [r["generation"] for r in _records(layout) if r["event"] == "backend_ready"] == [2]
    manager.release()
    assert manager.unload("test complete")


def test_unload_can_cancel_before_the_process_exists(gateway, backend_processes, monkeypatch):
    server, _ = gateway()
    manager = server.manager
    entered = threading.Event()

    def admission(**_):
        entered.set()
        assert manager._starting.cancelled.wait(3)
        return Decision(True, "late permission")

    monkeypatch.setattr(manager.admission, "get", admission)
    with ThreadPoolExecutor(max_workers=1) as pool:
        loading = pool.submit(manager.acquire, "alpha")
        assert entered.wait(3)
        assert manager.unload("cancel during admission")
        with pytest.raises(ProviderUnavailable, match="startup cancelled"):
            loading.result(timeout=3)
    assert not backend_processes and not manager.status()["slot_held"]


def _configure_readiness(manager, readiness):
    raw = manager.config.model_dump()
    raw["models"][0]["backend"]["readiness"] = readiness
    manager.config = ProviderConfig.model_validate(raw)


@pytest.mark.parametrize("expected", ["alpha", "wrong-id"])
def test_healthy_server_must_match_pinned_metadata(gateway, expected):
    server, layout = gateway()
    manager = server.manager
    _configure_readiness(manager, {"path": "/v1/models", "expected": {"data.0.id": expected}})
    status, body = _chat(server.config.port, "alpha")
    if expected == "alpha":
        assert status == 200
        assert manager.status()["backend"]["checked_fields"] == ["data.0.id"]
    else:
        assert status == 502 and b"readiness mismatch" in body
        assert manager.status()["backend"] is None and not manager.status()["slot_held"]
        assert not any(r["event"] == "backend_ready" for r in _records(layout))


def test_readiness_checks_types_and_template_digest_without_echoing_metadata():
    check = ReadinessCheck(context_field="settings.ctx", expected={"devices": ["gpu-0", "gpu-1"], "count": 1},
                           sha256={"template": hashlib.sha256(b"template").hexdigest()})
    metadata = {"settings": {"ctx": 4096}, "devices": ["gpu-0", "gpu-1"], "count": 1, "template": "template"}
    assert set(backends._verify_metadata(metadata, check, 4096)) == {"settings.ctx", "devices", "count", "template"}
    for patch in ({"settings": {}}, {"settings": {"ctx": 4096.0}}, {"devices": ["gpu-1", "gpu-0"]},
                  {"count": True}, {"template": "private prompt"}):
        with pytest.raises(backends.BackendFailed) as caught:
            backends._verify_metadata({**metadata, **patch}, check, 4096)
        assert "private prompt" not in str(caught.value)
    for args in ({}, {"context_field": "ctx", "expected": {"ctx": 4096}}, {"sha256": {"template": "bad"}}):
        with pytest.raises(ValueError):
            ReadinessCheck(**args)


def test_gateway_unloads_an_idle_model_and_frees_the_slot(gateway, tmp_path):
    server, _ = gateway(idle_seconds=0.3)
    assert _chat(server.config.port, "alpha")[0] == 200
    process = server.manager._active.process
    time.sleep(0.5)
    server.manager.maintain()
    assert server.manager.status()["backend"] is None and process.poll() is not None
    probe = SlotLock(tmp_path / "slot.lock")
    assert probe.try_acquire()
    probe.release()


def test_request_summary_and_usage_parsing():
    payload = {"stream": True, "max_tokens": 64, "messages": [{"role": "system", "content": "x" * 10}],
               "tools": [{"type": "function", "function": {"name": "bash"}}]}
    summary = summarize(payload)
    assert summary["tools"] == 1 and summary["tool_names"] == ["bash"] and summary["max_tokens"] == 64
    stream_tail = b'data: {"choices":[]}\n\ndata: {"usage":{"prompt_tokens":5},"timings":{"prompt_n":5}}\n\ndata: [DONE]\n\n'
    assert usage_from(stream_tail, True) == {"usage": {"prompt_tokens": 5}, "timings": {"prompt_n": 5}}
    assert usage_from(b'{"usage": {"completion_tokens": 2}}', False) == {"usage": {"completion_tokens": 2}}


# -- per-model harness shaping -----------------------------------------------------------------
def _tool(name: str, description: str = "Does one thing. Then explains it at length.") -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
                                             "parameters": {"type": "object", "properties": {
                                                 "path": {"type": "string", "description": "A file path. Absolute."}}}}}


T3_LIKE = [_tool("read"), _tool("bash"), _tool("edit"), _tool("write"), _tool("tool_search"),
           _tool("mcp__t3-code__send_to_user"), _tool("mcp__t3-code__preview_open"),
           _tool("mcp__t3-code__delegate_task")]


def _names(payload: dict) -> list[str]:
    return [tool["function"]["name"] for tool in payload.get("tools", [])]


def test_an_allowlist_keeps_its_tools_in_the_clients_order():
    profile = HarnessProfile(tools_allow=("mcp__t3-code__send_to_user", "read", "edit", "write", "bash"))
    shaped, report = shape({"model": "m", "tools": T3_LIKE, "tool_choice": "auto"}, profile)
    assert _names(shaped) == ["read", "bash", "edit", "write", "mcp__t3-code__send_to_user"]
    assert shaped["tool_choice"] == "auto" and shaped["model"] == "m"
    assert report["tools_before"] == 8 and report["tools_after"] == 5
    assert report["dropped"] == ["tool_search", "mcp__t3-code__preview_open", "mcp__t3-code__delegate_task"]
    assert report["tools_chars_after"] < report["tools_chars_before"]


def test_deny_wins_and_no_profile_changes_nothing():
    payload = {"tools": T3_LIKE}
    shaped, _ = shape(payload, HarnessProfile(tools_deny=("mcp__t3-code__*", "tool_search")))
    assert _names(shaped) == ["read", "bash", "edit", "write"]
    assert shape(payload, None) == (payload, {})
    assert shape({"messages": []}, HarnessProfile(tools_allow=("read",))) == ({"messages": []}, {})


def test_budget_drops_lower_priority_tools_first():
    one = len(json.dumps(_tool("read")))
    profile = HarnessProfile(tools_allow=("write", "edit", "read", "bash"), tool_budget_chars=2 * one + 5)
    shaped, report = shape({"tools": T3_LIKE}, profile)
    assert _names(shaped) == ["edit", "write"]  # the two highest priorities, in the client's order
    assert report["dropped"][:2] == ["read", "bash"]


def test_descriptions_are_trimmed_at_a_sentence_end():
    profile = HarnessProfile(tools_allow=("read",), tool_description_chars=40)
    shaped, _ = shape({"tools": T3_LIKE}, profile)
    function = shaped["tools"][0]["function"]
    assert function["description"] == "Does one thing."
    assert function["parameters"]["properties"]["path"]["description"] == "A file path. Absolute."  # under the limit
    assert trim_text("x" * 100, 40).endswith("…") and len(trim_text("x" * 100, 40)) == 40


def test_a_forced_tool_choice_for_a_dropped_tool_is_removed():
    choice = {"type": "function", "function": {"name": "mcp__t3-code__preview_open"}}
    shaped, _ = shape({"tools": T3_LIKE, "tool_choice": choice}, HarnessProfile(tools_allow=("read",)))
    assert "tool_choice" not in shaped
    shaped, _ = shape({"tools": T3_LIKE, "tool_choice": choice}, HarnessProfile(tools_allow=("mcp__*",)))
    assert shaped["tool_choice"] == choice
    shaped, _ = shape({"tools": T3_LIKE, "tool_choice": "auto"}, HarnessProfile(tools_allow=("nothing",)))
    assert "tools" not in shaped and "tool_choice" not in shaped


PI_LIKE_SYSTEM = """You are a coding assistant.

<tools>
- read: Read file contents
- bash: Execute bash commands
- tool_search: Search for tools that are not loaded yet

Additional tools may be available.
</tools>

<rules>
- Use read to examine files.
- tool_search: this rule line is outside the tools list and stays
</rules>

<docs>
Harness documentation: README.md
</docs>

<skills>
<available_skills>
  <skill><name>android-cli</name></skill>
</available_skills>
</skills>

<cwd>
/work
</cwd>

<t3_code_orchestration>
## T3 Code orchestration
Use delegate_task for subagents.
</t3_code_orchestration>"""


def _system_profile(**extra) -> HarnessProfile:
    return HarnessProfile(tools_allow=("read", "bash"), system_drop_blocks=("docs", "skills", "t3_code_orchestration"),
                          system_drop_lines=("Additional tools may be available.",), **extra)


def test_system_sections_go_and_the_prompt_lists_only_the_tools_sent():
    payload = {"messages": [{"role": "system", "content": PI_LIKE_SYSTEM},
                            {"role": "user", "content": "<docs>user text is never changed</docs>"}], "tools": T3_LIKE}
    shaped, report = shape(payload, _system_profile())
    system = shaped["messages"][0]["content"]
    assert "<tools>\n- read: Read file contents\n- bash: Execute bash commands\n\n</tools>" in system
    assert "<rules>\n- Use read to examine files.\n- tool_search: this rule line" in system
    assert "<cwd>\n/work\n</cwd>" in system
    for gone in ("<docs>", "<skills>", "android-cli", "t3_code_orchestration", "delegate_task", "Additional tools"):
        assert gone not in system
    assert "<rules>" in system and system.index("</rules>\n\n<cwd>") > 0  # no gap where sections were
    assert shaped["messages"][1] == payload["messages"][1]
    assert report["system_sections_dropped"] == ["docs", "skills", "t3_code_orchestration"]
    assert report["system_chars_before"] == len(PI_LIKE_SYSTEM) > report["system_chars_after"] == len(system)


def test_system_rules_apply_to_text_parts_and_without_tools():
    parts = [{"type": "text", "text": PI_LIKE_SYSTEM}, {"type": "image_url", "image_url": {"url": "x"}}]
    payload = {"messages": [{"role": "developer", "content": parts}]}
    shaped, report = shape(payload, HarnessProfile(system_drop_blocks=("docs", "missing")))
    content = shaped["messages"][0]["content"]
    assert "<docs>" not in content[0]["text"] and "<tools>\n- read" in content[0]["text"] and content[1] == parts[1]
    assert report == {"system_chars_before": len(PI_LIKE_SYSTEM), "system_chars_after": len(content[0]["text"]),
                      "system_sections_dropped": ["docs"]}
    assert shape(payload, HarnessProfile(system_drop_blocks=("missing",))) == (payload, {})
    with pytest.raises(ValueError, match="system_drop_blocks"):
        HarnessProfile(system_drop_blocks=("not a tag>",))


def test_an_output_cap_squeezed_by_removed_content_is_refit():
    bulky = [_tool(f"mcp__t3-code__tool_{index}", "Explains a T3 feature. " * 200) for index in range(40)]
    payload = {"messages": [{"role": "system", "content": PI_LIKE_SYSTEM}, {"role": "user", "content": "hi"}],
               "tools": T3_LIKE + bulky, "max_tokens": 1}  # what Pi sends when its estimate overflows 8K
    profile = _system_profile()
    shaped, report = shape(payload, profile, context=8192, max_output=2048)
    assert shaped["max_tokens"] == 2048
    assert report["output_tokens_before"] == 1 and report["output_tokens_after"] == 2048
    tight, report = shape(payload, profile, context=2048, max_output=1900)
    left = 2048 - -(-len(json.dumps([tight["messages"], tight["tools"]])) // 3) - 256
    assert tight["max_tokens"] == left == report["output_tokens_after"] < 1900  # the room left, not the cap
    asked_more = {**payload, "max_tokens": None, "max_completion_tokens": 4000}
    assert shape(asked_more, profile, context=8192, max_output=2048)[0]["max_completion_tokens"] == 4000
    assert "max_tokens" not in shape({**payload, "max_tokens": None}, profile, context=8192, max_output=2048)[1]
    unchanged_tools = {"messages": [{"role": "user", "content": "hi"}], "tools": T3_LIKE, "max_tokens": 1}
    assert shape(unchanged_tools, HarnessProfile(), context=8192, max_output=2048)[0]["max_tokens"] == 1
    assert shape(payload, profile)[0]["max_tokens"] == 1  # without the model's limits nothing is refit


def test_the_gateway_forwards_each_model_its_own_tools_and_logs_the_change(tmp_path):
    port = _free_port()
    base = _gateway_config(port).model_dump()
    base["models"][0]["harness"] = {"tools_allow": ["read", "edit", "write", "bash"],
                                    "system_drop_blocks": ["t3_code_orchestration"]}
    config = ProviderConfig.model_validate(base)
    layout = Layout(tmp_path / "root")
    layout.ensure()
    (layout.state / "capture-prompts").write_text("", encoding="utf-8")
    manager = Manager(config, layout, telemetry=Telemetry(layout.logs / "requests.jsonl"),
                      slot=SlotLock(tmp_path / "slot.lock"), wait_seconds=60)
    server = Gateway(config, manager, "gateway-key")
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    system = "harness prompt\n\n<t3_code_orchestration>\nUse delegate_task.\n</t3_code_orchestration>"
    try:
        body = {"model": "alpha", "messages": [{"role": "system", "content": system},
                                               {"role": "user", "content": "private user text"}], "tools": T3_LIKE}
        status, reply = _call(port, "POST", "/v1/chat/completions", body)
        assert status == 200 and json.loads(reply)["received_tools"] == ["read", "bash", "edit", "write"]
        assert json.loads(reply)["received_system"] == ["harness prompt\n\n"]
        body["model"] = "beta"
        status, reply = _call(port, "POST", "/v1/chat/completions", body)
        assert len(json.loads(reply)["received_tools"]) == 8  # beta has no profile
        assert json.loads(reply)["received_system"] == [system]
    finally:
        server.stop()
        server.server_close()
    requests = [r for r in _records(layout) if r["event"] == "request"]
    assert requests[0]["harness"]["tools_after"] == 4 and "harness" not in requests[1]
    assert requests[0]["harness"]["system_sections_dropped"] == ["t3_code_orchestration"]
    captures = sorted((layout.logs / "captures").glob("alpha-*.json"))
    assert len(captures) == 1
    captured = json.loads(captures[0].read_text(encoding="utf-8"))
    assert captured["system"] == [system] and captured["system_forwarded"] == ["harness prompt\n\n"]
    assert len(captured["tools_forwarded"]) == 4
    assert "private user text" not in captures[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("profile,devices,count", [("kolibri", None, 0), ("ministral", "1", 1)])
def test_worker_profiles_are_direct_pi_models(tmp_path, profile, devices, count):
    raw = _three_models(tmp_path)
    entry = raw["models"][-1]
    entry.update(id=profile, label=profile.title())
    entry["backend"].update(profile=profile, devices=devices)
    config = ProviderConfig.model_validate(raw)
    model = config.model(profile)
    assert model.backend.cuda_devices_required == count
    offered = pi_agent.models_json(config, "key")["providers"][config.provider_id]["models"]
    assert offered[-1]["id"] == profile
    spec = launch_spec(model, 41000, tmp_path / "key", "secret")
    text = " ".join(spec.argv)
    assert f"-c {model.context}" in text and "--reasoning off" in text
    assert spec.environment["CUDA_VISIBLE_DEVICES"] == (devices or "-1")
    if devices:
        assert "-ctk q8_0 -ctv q8_0" in text and "--spec-type none" in text
        assert "-ncmoe" not in spec.argv
    else:
        assert "--device none -ngl 0" in text
        assert "--no-repack --load-mode mmap -b 64 -ub 64" in text


@pytest.mark.parametrize("profile,change", [
    ("kolibri", {"devices": "0"}), ("ministral", {"draft_depth": 1}),
    ("ministral", {"kv_cache": "f16"}), ("kolibri", {"extra_args": ["-b", "512"]}),
])
def test_direct_worker_profiles_reject_conflicting_settings(tmp_path, profile, change):
    raw = _three_models(tmp_path)
    backend = raw["models"][-1]["backend"]
    backend.update({"profile": profile, "devices": None, **change})
    with pytest.raises(ValueError, match="preset"):
        ProviderConfig.model_validate(raw)
