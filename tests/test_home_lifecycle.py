"""Home's own lifecycle: the shared model slot, pause and resume, failed starts, the instance lock and uninstall.

Nothing here touches a GPU, the network, the real ``~/.long-haul``, T3 settings or the real Windows profile:
every path is a temporary folder and hardware is scripted.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from long_haul.home import lifecycle
from long_haul.home.fixtures import (FixtureControl, FixtureEngine, build_world, write_fixture_manifest)
from long_haul.home.launcher import InstanceLock, safe_extract
from long_haul.home.lifecycle import (EngineError, EngineStatus, HomeLayout, HomeLifecycle, ManifestItem, TrustMonitor,
                                      admission_exit_code, build_provider_config, execute_uninstall, export_chats,
                                      is_loopback, parse_sse, probe_online, read_manifest, uninstall_plan,
                                      write_manifest)

ROOT = Path(__file__).resolve().parents[1]


class Slot:
    """Stands in for the workstation's shared model slot."""

    def __init__(self, free: bool = True):
        self.free, self.held, self.acquired, self.released = free, False, 0, 0

    def try_acquire(self) -> bool:
        if not self.free:
            return False
        self.held, self.acquired = True, self.acquired + 1
        return True

    def release(self) -> None:
        self.held, self.released = False, self.released + 1


def make(tmp_path, *, slot=None, **control):
    layout = HomeLayout(tmp_path / "home")
    layout.ensure()
    state = FixtureControl(**control)
    engine = FixtureEngine(state)
    life = HomeLifecycle(layout, engine, slot=slot, gpu_memory_gb=engine.memory_gb)
    return layout, state, engine, life


# ---------------------------------------------------------------- slot contention and failed starts

def test_a_busy_slot_blocks_chat_and_wake_with_plain_codes(tmp_path):
    slot = Slot(free=False)
    _layout, _state, engine, life = make(tmp_path, slot=slot)
    with pytest.raises(EngineError) as chat:
        life.ready_to_chat()
    assert chat.value.code == "slot_busy" and chat.value.action == "retry"
    with pytest.raises(EngineError) as wake:
        life.wake()
    assert wake.value.code == "slot_busy"
    assert engine.status().state == "asleep"  # the model was never started behind someone else's back


def test_wake_claims_the_slot_and_pause_releases_it(tmp_path):
    slot = Slot()
    layout, _state, engine, life = make(tmp_path, slot=slot)
    life.wake()
    assert slot.held and slot.acquired == 1
    life.pause()
    assert not slot.held and slot.released == 1 and layout.paused_flag.exists()
    assert engine.status().state == "asleep"


def test_a_failed_start_releases_the_slot_and_reports_it(tmp_path):
    slot = Slot()
    _layout, _state, engine, life = make(tmp_path, slot=slot)

    def explode():
        raise EngineError("backend_failed", "scripted", "retry")

    engine.wake = explode  # type: ignore[method-assign]
    with pytest.raises(EngineError) as caught:
        life.wake()
    assert caught.value.code == "backend_failed" and not slot.held and slot.released == 1

    def crash():
        raise OSError("disk went away")

    engine.wake = crash  # type: ignore[method-assign]
    with pytest.raises(EngineError) as wrapped:
        life.wake()
    assert wrapped.value.code == "backend_failed" and wrapped.value.message == "OSError" and not slot.held


def test_quit_always_frees_the_card_and_the_slot(tmp_path):
    slot = Slot()
    _layout, state, engine, life = make(tmp_path, slot=slot)
    life.wake()
    state.unload_fails = True  # even if the engine will not confirm the stop, quit still shuts it down
    with pytest.raises(EngineError):
        life.quit()
    assert engine.status().state == "asleep" and not slot.held


# ---------------------------------------------------------------- pause / resume

def test_pause_blocks_admission_locally_and_reports_memory_freed(tmp_path):
    layout, state, engine, life = make(tmp_path)
    life.wake()
    deadline = threading.Event()
    for _ in range(100):
        if engine.status().state == "ready":
            break
        deadline.wait(0.02)
    result = life.pause()
    assert result == {"paused": True, "vram_before_gb": state.memory_loaded_gb, "vram_after_gb": state.memory_idle_gb}
    assert life.paused and layout.paused_flag.exists()
    for call in (life.ready_to_chat, life.wake):  # a cached "admitted" answer cannot reload the model
        with pytest.raises(EngineError) as caught:
            call()
        assert caught.value.code == "admission_deferred" and caught.value.action == "wake"


def test_resume_allows_loading_again(tmp_path):
    layout, _state, _engine, life = make(tmp_path)
    life.pause()
    assert life.resume() == {"paused": False} and not layout.paused_flag.exists()
    life.ready_to_chat()  # no longer refused
    life.resume()  # resuming twice is harmless


def test_pause_that_cannot_confirm_the_stop_says_so_but_keeps_admission_closed(tmp_path):
    layout, state, _engine, life = make(tmp_path)
    state.unload_fails = True
    with pytest.raises(EngineError) as caught:
        life.pause()
    assert caught.value.code == "stop_unconfirmed" and caught.value.action == "fix"
    assert layout.paused_flag.exists()  # nothing new may load while the person fixes it
    state.unload_fails = False
    life.pause()  # "Fix it" then succeeds
    assert life.paused


def test_admission_hook_exit_codes(tmp_path):
    layout = HomeLayout(tmp_path / "home")
    layout.ensure()
    assert admission_exit_code(layout)[0] == 0
    layout.paused_flag.write_text("now", encoding="utf-8")
    code, answer = admission_exit_code(layout)
    assert code == 3 and answer == {"admitted": False, "reason": "paused by you"}


def test_admission_command_line_defers_while_paused(tmp_path):
    root = tmp_path / "home"
    layout = HomeLayout(root)
    layout.ensure()
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    cmd = [sys.executable, "-m", "long_haul.home", "admit", "--root", str(root)]
    ok = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
    assert ok.returncode == 0 and json.loads(ok.stdout)["admitted"] is True
    layout.paused_flag.write_text("now", encoding="utf-8")
    paused = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
    assert paused.returncode == 3 and json.loads(paused.stdout) == {"admitted": False, "reason": "paused by you"}


def test_provider_config_is_loopback_with_a_short_idle_unload_and_home_admission(tmp_path):
    layout = HomeLayout(tmp_path / "home")
    cfg = build_provider_config(layout, model_id="m", label="M", server=Path("s.exe"), model=Path("m.gguf"),
                                profile="resident-mtp2", context=8192, port=45678, devices="0,1")
    assert cfg["idle_seconds"] == 300 and cfg["port"] == 45678 and cfg["provider_id"] == "long-haul-home"
    assert cfg["admission"]["command"][1:4] == ["-m", "long_haul.home", "admit"] and str(layout.root) in cfg["admission"]["command"]
    assert cfg["models"][0]["backend"]["devices"] == "0,1"
    text = json.dumps(cfg).replace(json.dumps(str(tmp_path))[1:-1], "<TMP>")
    assert ".long-haul" not in text and "t3" not in text.lower()  # nothing from the shared operator setup


# ---------------------------------------------------------------- one instance, safe unpacking

def test_only_one_home_runs_per_user(tmp_path):
    path = tmp_path / "state" / "home.lock"
    first, second = InstanceLock(path), InstanceLock(path)
    assert first.acquire() is True
    assert second.acquire() is False
    first.release()
    assert second.acquire() is True
    second.release()


def test_engine_bundle_extraction_refuses_paths_that_escape(tmp_path):
    good, evil = tmp_path / "good.zip", tmp_path / "evil.zip"
    with zipfile.ZipFile(good, "w") as z:
        z.writestr("llama-server.exe", b"MZ")
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../../outside.txt", b"x")
    assert safe_extract(good, tmp_path / "runtime") == ["llama-server.exe"]
    with pytest.raises(ValueError):
        safe_extract(evil, tmp_path / "runtime2")
    assert not (tmp_path.parent / "outside.txt").exists()


# ---------------------------------------------------------------- uninstall

def tree_hashes(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def make_neighbours(tmp_path):
    """Stand-ins for the operator's shared setup that Home must never touch."""
    shared = tmp_path / "user" / ".long-haul"
    shared.mkdir(parents=True)
    (shared / "start_fleet.py").write_text("# fleet launcher", encoding="utf-8")
    (shared / "onboarding.jsonl").write_text('{"event":"deploy"}\n', encoding="utf-8")
    t3 = tmp_path / "user" / ".t3" / "userdata"
    t3.mkdir(parents=True)
    (t3 / "settings.json").write_text('{"providers":["long-haul"]}', encoding="utf-8")
    documents = tmp_path / "user" / "Documents"
    documents.mkdir()
    (documents / "my-taxes.pdf").write_bytes(b"%PDF-1.4 mine")
    return tmp_path / "user"


def test_uninstall_plan_reads_the_manifest_with_live_sizes(tmp_path):
    world = build_world(tmp_path / "home")
    (world.layout.models / "qwen4").mkdir(parents=True)
    (world.layout.models / "qwen4" / "weights.gguf").write_bytes(b"\0" * 5000)
    plan = uninstall_plan(world.layout)
    labels = [i["label"] for i in plan["items"]]
    assert labels == ["The Long Haul program", "The background helper", "Your downloaded assistant", "Shortcuts"]
    model = next(i for i in plan["items"] if i["kind"] == "model")
    assert model["optional"] is True and model["size_bytes"] == 5000 and not model["refused"]
    assert all(i["size_bytes"] > 0 for i in plan["items"])
    assert plan["note"] == "Your own documents are never touched."


def test_uninstall_removes_only_what_the_manifest_names_and_leaves_everything_else(tmp_path):
    user = make_neighbours(tmp_path)
    before = tree_hashes(user)
    world = build_world(tmp_path / "home")
    layout = world.layout
    (layout.models / "qwen4").mkdir(parents=True)
    (layout.models / "qwen4" / "weights.gguf").write_bytes(b"\0" * 100)
    layout.chats.mkdir(parents=True)
    (layout.chats / "c_1.json").write_text("{}", encoding="utf-8")
    saved = tmp_path / "user" / "Documents" / "Long Haul chats"
    result = execute_uninstall(layout, delete_model=True, save_chats_to=saved)
    assert result["chats_saved"] == 1 and (saved / "c_1.json").exists()
    assert set(result["removed"]) == {"The Long Haul program", "The background helper", "Your downloaded assistant", "Shortcuts"}
    assert result["refused"] == [] and result["kept"] == []
    assert not layout.root.exists()  # one folder to delete, and it is gone
    after = tree_hashes(user)
    assert {k: v for k, v in after.items() if not k.startswith("Documents/Long Haul chats/")} == before
    assert (user / ".long-haul" / "start_fleet.py").exists() and (user / ".t3" / "userdata" / "settings.json").exists()


def test_uninstall_can_keep_the_downloaded_assistant(tmp_path):
    world = build_world(tmp_path / "home")
    layout = world.layout
    (layout.models / "qwen4").mkdir(parents=True)
    (layout.models / "qwen4" / "weights.gguf").write_bytes(b"\0" * 100)
    result = execute_uninstall(layout, delete_model=False)
    assert result["kept"] == ["Your downloaded assistant"]
    assert (layout.models / "qwen4" / "weights.gguf").exists()
    assert not (layout.root / "app").exists() and not layout.manifest.exists()


def test_uninstall_refuses_anything_outside_its_own_folder(tmp_path):
    user = make_neighbours(tmp_path)
    before = tree_hashes(user)
    layout = HomeLayout(tmp_path / "home")
    layout.ensure()
    inside = layout.root / "app"
    inside.mkdir()
    (inside / "x.exe").write_bytes(b"\0")
    write_manifest(layout, [
        ManifestItem("The program", "program", str(inside)),
        ManifestItem("Someone's documents", "data", str(user / "Documents")),
        ManifestItem("The operator setup", "data", str(user / ".long-haul")),
        ManifestItem("T3 settings", "data", str(user / ".t3")),
        ManifestItem("Parent traversal", "data", str(layout.root / ".." / "user" / "Documents")),
    ])
    plan = uninstall_plan(layout)
    assert [i["refused"] for i in plan["items"]] == [False, True, True, True, True]
    result = execute_uninstall(layout)
    assert result["removed"] == ["The program"]
    assert set(result["refused"]) == {"Someone's documents", "The operator setup", "T3 settings", "Parent traversal"}
    assert tree_hashes(user) == before  # not one byte of it changed


def test_uninstall_with_a_missing_or_broken_manifest_deletes_nothing_outside(tmp_path):
    layout = HomeLayout(tmp_path / "home")
    layout.ensure()
    assert read_manifest(layout) == []
    layout.manifest.write_text("{not json", encoding="utf-8")
    assert read_manifest(layout) == []
    assert execute_uninstall(layout)["removed"] == []


def test_export_chats_copies_only_chat_files(tmp_path):
    layout = HomeLayout(tmp_path / "home")
    layout.ensure()
    layout.chats.mkdir()
    (layout.chats / "c_a.json").write_text("{}", encoding="utf-8")
    (layout.chats / "notes.txt").write_text("x", encoding="utf-8")
    assert export_chats(layout, tmp_path / "out") == 1
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["c_a.json"]


def test_default_layout_is_per_user_and_follows_localappdata(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    layout = HomeLayout.default()
    assert layout.root == tmp_path / "Local" / "LongHaul" / "Home"
    assert ".long-haul" not in str(layout.root)


# ---------------------------------------------------------------- trust checks

def test_loopback_detection():
    for ok in ("127.0.0.1", "127.0.0.1:8080", "::1", "[::1]", "localhost"):
        assert is_loopback(ok), ok
    for bad in ("0.0.0.0", "192.168.1.5", "8.8.8.8", "example.com"):
        assert not is_loopback(bad), bad


def test_trust_verdict_is_derived_from_checks():
    def monitor(connections, listeners=("127.0.0.1",), downloading=False):
        return TrustMonitor(connections=lambda: connections, listeners=lambda: list(listeners),
                            download_active=lambda: downloading)

    assert monitor([]).snapshot()["verdict"] == "private"
    assert monitor([{"pid": 1, "local": "127.0.0.1:5", "remote": "127.0.0.1:6"}]).snapshot()["verdict"] == "private"
    assert monitor([], downloading=True).snapshot()["verdict"] == "setup"
    outside = monitor([{"pid": 1, "local": "127.0.0.1:5", "remote": "93.184.216.34:443"}]).snapshot()
    assert outside["verdict"] == "attention" and outside["external_connections"] == 1
    exposed = monitor([], listeners=("127.0.0.1", "0.0.0.0")).snapshot()
    assert exposed["verdict"] == "attention" and exposed["listening"] == "0.0.0.0"
    assert monitor([]).snapshot()["bytes_sent_external"] == 0


def test_offline_probe_reports_reachability_without_real_network(monkeypatch):
    attempts = []

    def refuse(address, timeout=None):
        attempts.append(address)
        raise OSError("network is off")

    monkeypatch.setattr(lifecycle.socket, "create_connection", refuse)
    monkeypatch.setattr(lifecycle.socket, "getaddrinfo", lambda *_a, **_k: (_ for _ in ()).throw(OSError("no dns")))
    off = probe_online(timeout=0.2)
    assert off["online"] is False and off["checked"] == ["1.1.1.1:443", "8.8.8.8:53", "dns"] and len(attempts) == 2

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(lifecycle.socket, "create_connection", lambda *_a, **_k: Conn())
    assert probe_online(timeout=0.2)["online"] is True


def test_sse_parser_reads_openai_style_streams():
    lines = [b"event: x\n", b'data: {"a": 1}\n', b"\n", b"data: not-json\n", b'data: {"b": 2}\n', b"data: [DONE]\n", b'data: {"c": 3}\n']
    assert list(parse_sse(lines)) == [("data", {"a": 1}), ("data", {"b": 2}), ("done", "")]


def test_status_defaults_are_a_sleeping_assistant():
    assert EngineStatus().state == "asleep"


def test_fixture_manifest_is_inside_the_home_root(tmp_path):
    layout = HomeLayout(tmp_path / "home")
    layout.ensure()
    write_fixture_manifest(layout)
    for item in read_manifest(layout):
        assert Path(item.path).resolve().is_relative_to(layout.root.resolve())
