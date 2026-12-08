"""Local work contracts and Windows isolation, using controlled model responses."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
from contextlib import contextmanager

import pytest

from long_haul.adapters.local_llama import _server_config
from long_haul.local_cli import add_commands
from long_haul.work.local_context import Source, implement
from long_haul.work.local_executor import _replacements, demo, run_task
from long_haul.work.local_git import windows_path

WINDOWS = pytest.mark.skipif(os.name != "nt", reason="native AppContainer test")


def test_single_cuda_defaults_through_cli():
    parser = argparse.ArgumentParser()
    add_commands(parser.add_subparsers(required=True))
    args = parser.parse_args(["local", "demo", "--llama-server", "llama-server.exe", "--model", "qwen.gguf",
                              "--profile", "single-cuda"])
    command, devices, env = _server_config(args.llama_server, args.model, 12345, args.profile, args.devices,
                                           cpu_moe_layers=args.cpu_moe_layers, draft_depth=args.draft_depth,
                                           kv_cache=args.kv_cache, expert_io=args.expert_io)
    assert devices == ["0"]
    assert command[command.index("-sm") + 1] == "none"
    assert "-ts" not in command
    assert command[command.index("-ncmoe") + 1] == "32"
    assert command[command.index("--moe-cache-mib") + 1] == "1024"
    assert command[command.index("--spec-draft-n-max") + 1] == "2"
    assert env == {"LLAMA_MOE_CACHE_DIRECT_IO": "0"}


def test_single_cuda_separates_weight_placement_draft_depth_and_cache():
    command, devices, env = _server_config("llama-server.exe", "qwen.gguf", 12345, "single-cuda", "GPU-abc",
                                           cpu_moe_layers=0, draft_depth=0, kv_cache="q8_0")
    assert devices == ["GPU-abc"]
    assert env == {}
    assert "-ncmoe" not in command and "--moe-cache-mib" not in command
    assert command[command.index("--spec-type") + 1] == "none"
    assert "--spec-draft-n-max" not in command
    assert command[command.index("-ctk") + 1] == command[command.index("-ctv") + 1] == "q8_0"

    command, _, env = _server_config("llama-server.exe", "qwen.gguf", 12345, "single-cuda", None,
                                     cpu_moe_layers=16, draft_depth=1, expert_io="direct")
    assert command[command.index("-ncmoe") + 1] == "16"
    assert command[command.index("--spec-draft-n-max") + 1] == "1"
    assert env == {"LLAMA_MOE_CACHE_DIRECT_IO": "1"}


def test_cuda_device_counts_and_placement_options_are_validated():
    command, devices, env = _server_config("llama-server.exe", "qwen.gguf", 12345, "partial-mmap-mtp2", None)
    assert devices == ["0", "1"]
    assert command[command.index("-ts") + 1] == "48,52"
    assert command[command.index("-ncmoe") + 1] == "16"
    assert env == {}
    with pytest.raises(ValueError, match="requires 1"):
        _server_config("llama-server.exe", "qwen.gguf", 12345, "single-cuda", "0,1")
    with pytest.raises(ValueError, match="requires 2"):
        _server_config("llama-server.exe", "qwen.gguf", 12345, "resident-mtp2", "0,0")
    with pytest.raises(ValueError, match="require --profile single-cuda"):
        _server_config("llama-server.exe", "qwen.gguf", 12345, "cpu", None, draft_depth=0)
    with pytest.raises(ValueError, match="requires CPU-backed experts"):
        _server_config("llama-server.exe", "qwen.gguf", 12345, "single-cuda", None,
                       cpu_moe_layers=0, expert_io="direct")


class FixtureCompletion:
    def __init__(self, replies):
        self.replies = iter(replies)

    def prepare(self, messages):
        prompt = "\n".join(message["content"] for message in messages)
        return prompt, len(prompt.split())

    def complete(self, prompt, count):
        return json.dumps(next(self.replies)), {"generated_tokens": 23, "finish": "eos"}


def _reply(before, after):
    return {"edits": [{"path": "counter.py", "before": before, "after": after}]}


def test_rlm_reads_only_listed_sources_and_combines_duplicate_reads():
    plan = {"reads": [{"id": "1", "question": "Which label?"}, {"id": "1", "question": "Plural rule?"}]}
    patch = _reply("old", "new")
    _, report = implement(FixtureCompletion([plan, "singular at one", patch]), specification="Label",
                          core=[Source("counter.py", "old")], evidence=[Source("contract", "plural rule")],
                          research=["Which rules apply?"], mode="rlm", reserve=2048)
    assert [call["phase"] for call in report["calls"]] == ["plan", "read-1", "implementation"]
    with pytest.raises(ValueError, match="listed catalog"):
        implement(FixtureCompletion([{"reads": [{"id": "../../private", "question": "read"}]}]),
                  specification="Label", core=[], evidence=[Source("contract", "rule")],
                  research=["Which rules apply?"], mode="rlm", reserve=2048)


@pytest.mark.parametrize("value", [".GIT/config", "aux.txt", "src/end.", "src/data:stream", "../escape", "x\\f"])
def test_windows_unsafe_paths_are_refused(value):
    with pytest.raises(ValueError):
        windows_path(value)


@pytest.mark.skipif(shutil.which("git") is None, reason="Git fixture is required")
def test_streamed_snapshot_beyond_historical_caps(tmp_path):
    git, _ = demo(tmp_path / "origin")
    fixture = git.repo / "data"
    fixture.mkdir()
    for index in range(270):
        (fixture / f"{index:03}.txt").write_bytes(b"entry\n")
    large = fixture / "large.bin"
    large.write_bytes(b"\0A" * (3 * 1024 * 1024))
    git.run("add", "--", "data")
    git.run("commit", "--quiet", "-m", "A repository larger than the old evaluator caps")
    target = git.run("rev-parse", "HEAD").decode().strip()
    staging = tmp_path / "staged"
    staging.mkdir()
    git.materialize(target, staging)
    assert len(list((staging / "data").iterdir())) == 271
    assert (staging / "data" / "large.bin").read_bytes() == large.read_bytes()


@WINDOWS
def test_native_check_blocks_host_data_candidate_writes_and_network(tmp_path, monkeypatch):
    from long_haul.work.windows_local_check import python_check

    monkeypatch.setenv("LONG_HAUL_NONINHERITED_TEST", "ambient-canary")
    outside = tmp_path / "private"
    outside.write_text("private test", encoding="utf-8")
    arena = tmp_path / "arena"
    candidate = arena / "candidate"
    candidate.mkdir(parents=True)
    (candidate / "verify.py").write_text(
        "import os, pathlib, socket, sys, tempfile\n"
        "assert 'LONG_HAUL_NONINHERITED_TEST' not in os.environ\n"
        "for probe in (lambda: pathlib.Path(sys.argv[1]).read_bytes(),\n"
        "              lambda: pathlib.Path('verify.py').write_text('x'),\n"
        "              lambda: socket.create_connection(('127.0.0.1', int(sys.argv[2])), 1)):\n"
        "    try: probe()\n"
        "    except OSError: pass\n"
        "    else: raise AssertionError('sandbox boundary failed')\n"
        "with tempfile.TemporaryFile() as scratch: scratch.write(b'x')\n"
        "print('verified')\n", encoding="utf-8",
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        result = python_check(arena, candidate, "verify.py", [str(outside), str(listener.getsockname()[1])], timeout=10)
    assert result.status == "completed" and result.returncode == 0, result.stderr.decode()
    assert result.stdout.strip() == b"verified"


@WINDOWS
@pytest.mark.skipif(shutil.which("git") is None, reason="Git fixture is required")
def test_candidate_repair_then_exact_commit_and_clean_worktree(tmp_path):
    git, task = demo(tmp_path / "origin")
    large = git.repo / "bulk"
    large.mkdir()
    for index in range(260):
        (large / f"{index:03}.txt").write_bytes(b"entry\n")
    (large / "data.bin").write_bytes(b"\0" * (5 * 1024 * 1024))
    with (git.repo / "verify.py").open("ab") as stream:
        stream.write(b'from pathlib import Path\nassert Path("bulk/data.bin").stat().st_size == 5242880\n'
                     b'assert len(list(Path("bulk").iterdir())) == 261\n')
    git.run("add", "--", "bulk", "verify.py")
    git.run("commit", "--quiet", "-m", "Verify a native check on a large checkout")
    task.revision = git.run("rev-parse", "HEAD").decode().strip()
    before = 'return f"{count} items"'
    wrong = _reply(before, 'return f"{count} item"')
    right = _reply(before, '''return f"{count} {'item' if count == 1 else 'items'}"''')
    replies = iter([wrong, right])

    @contextmanager
    def session(attempt, deadline):
        yield FixtureCompletion([next(replies)])

    out = tmp_path / "run"
    result = run_task(git, task, out, mode="auto", session_factory=session)
    assert result["disposition"] == "ACCEPTED"
    assert [attempt["evaluation"]["disposition"] for attempt in result["attempts"]] == ["REJECTED", "ACCEPTED"]
    assert git.run("rev-parse", "HEAD").decode().strip() == task.revision
    worktree = out / "worktree"
    assert git.changed(task.revision, result["candidate_commit"]) == {"counter.py"}
    assert (worktree / "counter.py").read_bytes() == git.run("show", f"{result['candidate_commit']}:counter.py")
    assert not type(git)(worktree).run("status", "--porcelain")
    assert (worktree / "bulk" / "data.bin").stat().st_size == 5242880
    assert b"AssertionError" in (out / "attempt-1" / "check-1.stderr").read_bytes()
    entries = {name: (mode, oid) for name, mode, oid in git.entries(task.revision)}
    with pytest.raises(ValueError, match="out of scope"):
        _replacements(git, task.contract, entries, {
            "edits": [{"path": "verify.py", "before": None, "after": "fake pass"}],
        })
