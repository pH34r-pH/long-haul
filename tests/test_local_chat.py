"""Conversation-level acceptance, escalation and local ref boundaries."""

import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest

from long_haul.local_chat import Conversation, _task
from long_haul.work.local_executor import demo
from long_haul.work.local_git import LocalGit
from long_haul.work.local_specified import Admission

KIT = os.environ.get("SPECIFIED_DEVELOPMENT_KIT")
pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="Needs Git")


def sessions(*edits):
    replies = iter(edits)

    class Model:
        def prepare(self, messages):
            return "prompt", 90

        def complete(self, *args, **kwargs):
            return json.dumps({"replacement": next(replies)}), {"generated_tokens": 20}

    @contextmanager
    def session(*args):
        yield Model()

    return session


def test_branch_creation_is_local_and_never_overwrites(tmp_path):
    git, task = demo(tmp_path / "repo")
    conv = Conversation(git, tmp_path, sessions())
    before = git.run("symbolic-ref", "HEAD")
    assert "Created demo/fix" in conv.respond("Could you create a branch named demo/fix?")
    assert git.run("symbolic-ref", "HEAD") == before
    assert "demo/fix" in conv.respond("What branches are there?")
    assert git.run("rev-parse", "refs/heads/demo/fix").decode().strip() == task.revision
    for action in (
        "create branch demo/fix",
        "create branch ../escape",
        "create branch discard; echo",
        "delete branch demo/fix",
    ):
        with pytest.raises(ValueError):
            conv.respond(action)
    assert git.run("symbolic-ref", "HEAD") == before


@pytest.mark.parametrize(
    "message,checker",
    [
        ("edit counter.py and verify.py", "verify.py"),
        ("change verify.py", "verify.py"),
        ("fix ../counter.py", "verify.py"),
        ("fix counter.py", "unknown.py"),
        ("fix counter.py:3-1", "verify.py"),
        ("fix counter.py:0", "verify.py"),
        ("fix counter.py:1-100", "verify.py"),
        ("fix counter.py:2-", "verify.py"),
    ],
)
def test_ambiguous_or_unadmitted_edits_block(tmp_path, message, checker):
    git, task = demo(tmp_path / "repo")
    with pytest.raises(ValueError):
        _task(git, task.revision, message, checker)


@pytest.mark.skipif(os.name != "nt", reason="Needs Windows")
def test_human_corrects_rejected_code_then_saves_a_review_branch(tmp_path):
    git, t = demo(tmp_path / "repo")
    conv = Conversation(
        git,
        tmp_path,
        sessions("return 'bad'", "return 'bad'", "return '1 item' if count == 1 else f'{count} items'"),
        checker="verify.py",
    )
    assert "did not pass" in conv.respond("Please fix the singular case in counter.py:2")
    assert conv.head == t.revision
    assert "passed" in conv.respond("Keep the plural for zero, too.")
    assert "1 item" in conv.respond("What changed?")
    conv.respond("Create branch review/count")
    assert git.run("rev-parse", "review/count").decode().strip() == conv.head
    assert git.run("rev-parse", "HEAD").decode().strip() == t.revision


@pytest.mark.skipif(os.name != "nt", reason="Needs Windows")
def test_human_updates_markdown_and_keeps_prior_wording(tmp_path):
    git, _ = demo(tmp_path / "repo")
    (git.repo / "guide.md").write_bytes(b"# Guide\r\nRun it.\r\n")
    (git.repo / "verify.py").write_text("assert open('guide.md').read()=='# Guide\\nRun the counter.\\n'")
    git.run("add", "--", "guide.md", "verify.py")
    git.run("commit", "-qm", "pin guide")
    conv = Conversation(git, tmp_path, sessions("Run the counter."), checker="verify.py")
    assert "passed" in conv.respond("Update guide.md:2 to explain what to run.")
    assert git.run("show", conv.head + ":guide.md").splitlines() == [b"# Guide", b"Run the counter."]


@pytest.mark.skipif(os.name != "nt" or not KIT, reason="Needs Windows and trusted kit")
def test_human_reopens_plan_escalation_and_finishes(tmp_path):
    fixtures = Path(__file__).parent / "fixtures"
    root = tmp_path / "repo"
    shutil.copytree(fixtures / "specified", root)
    git = LocalGit(root)
    git.run("init", "--quiet", "--template=")
    git.run("add", "--", ".")
    git.run("commit", "-qm", "pin plan")
    b = Admission.model_validate_json((fixtures / "specified-admission.json").read_bytes())
    b.revision = git.run("rev-parse", "HEAD").decode().strip()
    conv = Conversation(git, tmp_path, sessions("return (grams+249)//250", "return 1"), binding=b, kit=Path(KIT))
    assert "T002 needs your help" in conv.respond("Please implement the plan.")
    assert conv.pending.audience == "human"
    assert conv.head == b.revision
    next_out = tmp_path / "next"
    next_out.mkdir()
    conv = Conversation(
        git,
        next_out,
        sessions("return min(180,40+17*units(grams)) if grams else 0"),
        binding=b,
        kit=Path(KIT),
        resume=conv.resume,
    )
    assert "All 2 tasks passed" in conv.respond("Handle the fee once and cap the total.")
    assert conv.done and conv.head != b.revision


def test_questions_never_open_the_edit_path(tmp_path):
    git, task = demo(tmp_path / "repo")
    prompts = []

    class Discussion:
        def prepare(self, messages):
            prompts.append(messages)
            return "prompt", 12

        def complete(self, *args, **kwargs):
            return "Create a branch called unsolicited", {}

    @contextmanager
    def session(*args):
        yield Discussion()

    conv = Conversation(git, tmp_path, session, checker="verify.py")
    assert "unsolicited" in conv.respond("What does counter.py do?")
    conv.respond("What about zero?")
    conv.respond("Explain the plural case in counter.py:2.")
    assert "unsolicited" in str(prompts[-1])
    assert "unsolicited" not in conv.respond("List branches")
    assert conv.head == task.revision
    assert not list(tmp_path.glob("turn-*/task.json"))
    with pytest.raises(ValueError):
        conv.respond("Explain verify.py")
