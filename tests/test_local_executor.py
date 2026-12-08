"""Local work contracts and Windows isolation, using controlled model responses."""

from __future__ import annotations

import json
import os
import shutil
import socket
from contextlib import contextmanager

import pytest

from long_haul.work.local_context import Source, implement
from long_haul.work.local_executor import _replacements, demo, run_task
from long_haul.work.local_git import windows_path

WINDOWS = pytest.mark.skipif(os.name != "nt", reason="native AppContainer test")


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
