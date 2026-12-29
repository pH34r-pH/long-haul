"""Local work contracts and Windows isolation, using controlled model responses."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
from contextlib import contextmanager

import pytest

from long_haul.adapters.local_llama import SingleCudaOptions, _server_config
from long_haul.local_cli import add_commands
from long_haul.work.local_context import Source, TaskContext, implement
from long_haul.work.local_executor import (
    SourceLines,
    _replace_text,
    _replacements,
    _task_context,
    demo,
    run_task,
)
from long_haul.work.local_git import windows_path

WINDOWS = pytest.mark.skipif(os.name != "nt", reason="native AppContainer test")


def test_single_cuda_defaults_through_cli():
    parser = argparse.ArgumentParser()
    add_commands(parser.add_subparsers(required=True))
    args = parser.parse_args(["local", "demo", "--llama-server", "llama-server.exe", "--model", "qwen.gguf",
                              "--profile", "single-cuda"])
    options = SingleCudaOptions(args.cpu_moe_layers, args.draft_depth, args.kv_cache, args.expert_io)
    command, devices, env = _server_config(args.llama_server, args.model, 12345, args.profile, args.devices, options)
    assert devices == ["0"]
    assert command[command.index("-sm") + 1] == "none"
    assert "-ts" not in command
    assert command[command.index("-ncmoe") + 1] == "32"
    assert command[command.index("--moe-cache-mib") + 1] == "1024"
    assert command[command.index("--spec-draft-n-max") + 1] == "2"
    assert env == {"LLAMA_MOE_CACHE_DIRECT_IO": "0"}


def test_single_cuda_separates_weight_placement_draft_depth_and_cache():
    command, devices, env = _server_config("llama-server.exe", "qwen.gguf", 12345, "single-cuda", "GPU-abc",
                                           SingleCudaOptions(cpu_moe_layers=0, draft_depth=0, kv_cache="q8_0"))
    assert devices == ["GPU-abc"]
    assert env == {}
    assert "-ncmoe" not in command and "--moe-cache-mib" not in command
    assert command[command.index("--spec-type") + 1] == "none"
    assert "--spec-draft-n-max" not in command
    assert command[command.index("-ctk") + 1] == command[command.index("-ctv") + 1] == "q8_0"

    command, _, env = _server_config("llama-server.exe", "qwen.gguf", 12345, "single-cuda", None,
                                     SingleCudaOptions(cpu_moe_layers=16, draft_depth=1, expert_io="direct"))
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
        _server_config("llama-server.exe", "qwen.gguf", 12345, "cpu", None, SingleCudaOptions(draft_depth=0))
    with pytest.raises(ValueError, match="requires CPU-backed experts"):
        _server_config("llama-server.exe", "qwen.gguf", 12345, "single-cuda", None,
                       SingleCudaOptions(cpu_moe_layers=0, expert_io="direct"))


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
    context = TaskContext("Label", [Source("counter.py", "old")], [Source("contract", "plural rule")],
                          ["Which rules apply?"])
    _, report = implement(FixtureCompletion([plan, "singular at one", patch]), context, mode="rlm", reserve=2048)
    assert [call["phase"] for call in report["calls"]] == ["plan", "read-1", "implementation"]
    with pytest.raises(ValueError, match="listed catalog"):
        implement(FixtureCompletion([{"reads": [{"id": "../../private", "question": "read"}]}]),
                  context, mode="rlm", reserve=2048)


class InspectionSession(FixtureCompletion):
    def __init__(self, replies):
        super().__init__(replies)
        self.prompts = []
        self.limits = []

    def prepare(self, messages):
        prompt, count = super().prepare(messages)
        assert "unselected" not in prompt
        return prompt, count

    def complete(self, prompt, count, max_output=None):
        self.prompts.append(prompt)
        self.limits.append(max_output)
        return super().complete(prompt, count)


@pytest.mark.parametrize("ending,model", [("\r\n", "\n"), ("\n", "\r\n")])
@pytest.mark.skipif(shutil.which("git") is None, reason="Git fixture is required")
def test_native_edit_preserves_target_newlines(tmp_path, ending, model):
    git, task = demo(tmp_path / "repo")
    original = ending.join(["# café", "a", "b", "c"])
    (git.repo / "counter.py").write_bytes(original.encode())
    git.run("add", "--", "counter.py")
    git.run("commit", "--quiet", "-m", "Pin line endings")
    entries = {p: (m, oid) for p, m, oid in git.entries(git.run("rev-parse", "HEAD").decode().strip())}
    change = _reply("a" + model + "b", "d" + model + "e")
    result = _replacements(git, task.contract, entries, change)
    assert result["counter.py"][1] == ending.join(["# café", "d", "e", "c"]).encode()
    with pytest.raises(ValueError):
        _replacements(git, task.contract, entries, _reply("a" + model + "b", "a" + ending + "b"))


def test_line_ending_conversion_keeps_unambiguous_exact_edits_only():
    assert _replace_text("a\r\nb\n", "b", "B", "p") == b"a\r\nB\n"
    assert _replace_text("a\r\nb", "a", "A\nc", "p") == b"A\r\nc\r\nb"
    for text, before, after in [
        ("a\r\nb\n", "a\nb", "x"), ("a\r\n", "\r", ""), ("a", "a", "b\r"),
        ("aaa", "aa", "b"), ("a\r\nb\r\na\r\nb", "a\nb", "b"), ("a  b", "a b", "x"),
    ]:
        with pytest.raises(ValueError):
            _replace_text(text, before, after, "p")


def test_guided_selects_distinct_matches_and_follows_reference():
    doc = "unselected\n" * 20 + "EMBER: 55\r\n" + "filler\n" * 20 + "TAX: 4\n"
    ctx = TaskContext("Use ACTIVE and TAX in rates.md", [], [
        Source("state.py", "ACTIVE = 'EMBER'"), Source("rates.md", doc)], ["Calculate sum"])
    session = InspectionSession(["59", _reply("old", "new")])
    _, route = implement(session, ctx, mode="guided", reserve=2048, max_tokens=80)
    assert session.limits == [80, 57]
    assert all("EMBER: 55\r\n" in p and "TAX: 4" in p for p in session.prompts)
    assert "59" in session.prompts[-1]
    assert len(route["reads"]) == 3
    assert "EMBER" not in json.dumps(route)


def test_guided_follows_core_identifier_once_and_limits_total_reads():
    docs = [Source(f"{i}.md", "unselected\n" * 10 + 'EMBER = "FROST"\n') for i in range(9)]
    docs.insert(0, Source("ignored.md", "FROST is unselected"))
    ctx = TaskContext("Update ACTIVE", [Source("config.py", 'ACTIVE = "EMBER"')], docs, [])
    session = InspectionSession([_reply("old", "new")])
    _, route = implement(session, ctx, mode="guided", reserve=2048)
    assert [r["id"] for r in route["reads"]] == [str(i) for i in range(2, 10)]
    assert session.prompts[0].count('EMBER = "FROST"') == 8


@pytest.mark.parametrize("query", ["Look up render_digest", "Look up render digest"])
def test_guided_prefers_named_python_definitions_over_calls(query):
    docs = [Source(f"use{i}.py", "render_digest()") for i in range(9)]
    docs.append(Source("impl.py:20-30", "render_digest()\n" * 10 + "async def render_digest(): pass\n"))
    ctx = TaskContext(query, [], docs, [])
    _, route = implement(InspectionSession([_reply("old", "new")]), ctx, mode="guided", reserve=2048)
    assert route["reads"][0]["id"] == "10"
    assert route["reads"][0]["start"] == 11


def test_guided_bounds_and_named_document_fallback():
    docs = [Source("table.md", "absent\n"), Source("list.md", "unselected\n" * 90 + "KEY 5\r\n")]
    ctx = TaskContext("Check KEY in table.md and list.md", [], docs, [])
    worker = InspectionSession([_reply("old", "new")])
    _, route = implement(worker, ctx, mode="guided", reserve=2048)
    assert [r["start"] for r in route["reads"]] == [91, 1]
    assert route["reads"][0]["sha256"] == hashlib.sha256(b"KEY 5\r\n").hexdigest()
    assert len(worker.prompts) == 1
    for data, error in [("unselected\n" * 20, "matching"), ("KEY " * 5000, "byte"), ("KEY " * 3000, "budget")]:
        with pytest.raises(ValueError, match=error):
            implement(InspectionSession([]), TaskContext("KEY in list.md", [], [Source("list.md", data)], []),
                      mode="guided", reserve=6144)
    with pytest.raises(ValueError, match="generation budget"):
        implement(InspectionSession(["5"]), TaskContext("KEY", [], docs, ["KEY?"]),
                  mode="guided", reserve=2048, max_tokens=23)


@pytest.mark.skipif(shutil.which("git") is None, reason="Git fixture is required")
def test_guided_drops_superseded_sources_before_loading(tmp_path):
    git, task = demo(tmp_path / "origin")
    task.evidence = ["verify.py", "missing.md", SourceLines(path="missing.md", start=1, end=2)]
    task.superseded_evidence = ["missing.md"]
    entries = {p: (m, oid) for p, m, oid in git.entries(task.revision)}
    ctx = _task_context(git, task, entries)
    assert [e.label for e in ctx.evidence] == ["verify.py"]
    task.superseded_evidence = ["typo"]
    with pytest.raises(ValueError, match="superseded"):
        _task_context(git, task, entries)
    task.evidence.append("counter.py")
    task.superseded_evidence = ["counter.py", "missing.md"]
    with pytest.raises(ValueError, match="superseded"):
        _task_context(git, task, entries)


def test_inspection_repeated_read_stops_without_duplicate_evidence():
    read = {"id": "1", "start": 1, "end": 1}
    session = InspectionSession([{**read, "id": 1}, read, _reply("old", "new")])
    _, route = implement(session, TaskContext("Fix", [], [Source("doc", "data")], []),
                         mode="inspect", reserve=2048)
    assert len(route["reads"]) == 1
    assert route["reads"][0]["id"] == "1"
    assert '"done"' not in session.prompts[0]


def test_inspect_follows_code_to_exact_document_lines_without_sending_full_sources():
    patch = _reply("old", "new")
    session = InspectionSession([{"id": "1", "find": "LABEL"}, {"id": "1", "start": 5001, "end": 5001},
                                 {"id": "2", "start": 2, "end": 3}, patch])
    context = TaskContext("Fix label", [Source("counter.py", "old")], [
        Source("api.py", "unselected\n" * 5000 + "label = rule_7\n"),
        Source("rules.md:20-23", "unselected\nrule_7:\r\n  use new\nunselected"),
    ], ["What is the rule?"])
    result, route = implement(session, context, mode="inspect", reserve=2048, max_tokens=110)
    assert result == patch and session.limits == [110, 87, 64, 41]
    assert "5001" in session.prompts[1] and "rule_7" not in session.prompts[1]
    assert "label = rule_7" in session.prompts[2]
    assert "rule_7:\r\n  use new\n" in session.prompts[-1] and "old" in session.prompts[-1]
    assert "rule_7" not in json.dumps(route)
    assert route["reads"][1]["sha256"] == hashlib.sha256(b"rule_7:\r\n  use new\n").hexdigest()
    assert [(r["id"], r["start"], r["end"]) for r in route["reads"]] == [("1", 5001, 5001), ("2", 2, 3)]
    assert all(call["input_tokens"] <= 4096 for call in route["calls"])


@pytest.mark.parametrize("action", [
    {"id": True, "start": 1, "end": 1}, {"id": 1.0, "start": 1, "end": 1},
    {"id": 0, "start": 1, "end": 1}, {"id": 2, "start": 1, "end": 1},
    {"id": "../other", "start": 1, "end": 1}, {"id": "1", "find": " "},
    {"id": "1", "start": True, "end": 1}, {"id": "1", "start": 1, "end": 2},
    {"id": "1", "start": 1, "end": 1, "path": "private"}, {"done": True},
])
def test_inspect_refuses_invalid_or_empty_inspection(action):
    with pytest.raises(ValueError, match="inspect"):
        implement(InspectionSession([action]), TaskContext("Fix", [], [Source("doc", "data")], []),
                  mode="inspect", reserve=2048)


def test_inspect_stops_early_and_refuses_to_drop_over_budget_evidence():
    read = {"id": "1", "start": 1, "end": 1}
    session = InspectionSession([read, {"done": True}, _reply("old", "new")])
    implement(session, TaskContext("Fix", [], [Source("doc", "exact")], []), mode="inspect", reserve=2048)
    assert len(session.prompts) == 3 and "exact" in session.prompts[-1]
    with pytest.raises(ValueError, match="budget"):
        implement(InspectionSession([read]), TaskContext("Fix", [], [Source("doc", "word " * 3000)], []),
                  mode="inspect", reserve=6144)


def test_inspect_bounds_search_and_requires_read_before_edit():
    find = {"id": "1", "find": "hit"}
    session = InspectionSession([find] * 3)
    with pytest.raises(ValueError, match="inspect"):
        implement(session, TaskContext("Fix", [], [Source("doc", "hit\n" * 100)], []), mode="inspect", reserve=2048)
    assert "[1, 2, 3, 4, 5, 6, 7, 8]" in session.prompts[1] and len(session.prompts) == 3
    assert '"find":"symbol"' not in session.prompts[-1]
    with pytest.raises(ValueError, match="byte budget"):
        implement(InspectionSession([{"id": "1", "start": 1, "end": 1}]),
                  TaskContext("Fix", [], [Source("doc", "é" * 8193)], []), mode="inspect", reserve=2048)


@WINDOWS
@pytest.mark.skipif(shutil.which("git") is None, reason="Git fixture is required")
@pytest.mark.parametrize("mode", ["inspect", "guided"])
def test_inspection_repair_keeps_pinned_evidence_and_independent_check(tmp_path, mode):
    parser = argparse.ArgumentParser()
    add_commands(parser.add_subparsers(required=True))
    args = parser.parse_args(["local", "run", "--mode", mode, "--repo", ".", "--task", "task.json",
                              "--model", "model.gguf", "--llama-server", "server.exe"])
    git, task = demo(tmp_path / "origin")
    rules = git.repo / "rules.md"
    rules.write_bytes(b"unselected\n" * 10 + b"Only one is singular.\n")
    git.run("add", "--", "rules.md")
    git.run("commit", "--quiet", "-m", "Pin counter rules")
    task.revision = git.run("rev-parse", "HEAD").decode().strip()
    task.evidence = ["retired.md", "rules.md"]
    task.superseded_evidence = ["retired.md"]
    task.research = ["Which count is singular?"]
    rules.write_bytes(b"unselected\nUse the plural everywhere.\n")
    before = 'return f"{count} items"'
    edits = iter([_reply(before, 'return "wrong"'), _reply(before, 'return "1 item" if count == 1 else f"{count} items"')])

    @contextmanager
    def session(attempt, deadline):
        actions = [{"id": "1", "start": 11, "end": 11}, {"done": True}] if mode == "inspect" else ["One"]
        worker = InspectionSession([*actions, next(edits)])
        yield worker
        assert "Only one is singular." in worker.prompts[-1]

    result = run_task(git, task, tmp_path / "run", mode=args.mode, session_factory=session)
    assert [a["evaluation"]["disposition"] for a in result["attempts"]] == ["REJECTED", "ACCEPTED"]
    assert all(a["route"]["mode"] == mode for a in result["attempts"])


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
