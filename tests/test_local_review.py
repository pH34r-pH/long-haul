"""Preparation inspects pinned text. Only independent checks can accept an edit."""

import argparse
import ast
import importlib.util
import json
import os
import shutil
from pathlib import Path

import pytest

from long_haul import local_cli
from long_haul.work import local_review as review
from long_haul.work import local_specified as sd
from long_haul.work.local_git import LocalGit
from long_haul.work.local_handoff import digest, load_record
from long_haul.work.local_project import Project, compile_project, read_admission

ROOT = Path(__file__).parent / "fixtures"
KIT = os.environ.get("SPECIFIED_DEVELOPMENT_KIT")


@pytest.fixture
def raw():
    return load_record(ROOT / "project-admission.json")


def test_previous_project_identity(raw):
    project = Project.model_validate(raw)
    assert "clarifications" not in project.model_dump()
    assert digest(project.model_dump(mode="json")) == digest(raw)


@pytest.mark.parametrize(
    "signature",
    [
        "quote(cost)",
        "quote(cost) -> int",
        "other(cost: int) -> int",
        "quote(value: int) -> int",
        "quote(cost: str) -> int",
        "quote(cost: int) -> str",
        "quote(cost: int = 0) -> int",
        "quote(cost: int) -> int: pass\nclass Bad",
    ],
)
def test_shape_conflicts(signature):
    fn = ast.parse("def quote(cost: int) -> int:\n    pass").body[0]
    assert review._shape(fn, signature)
    assert review._shape(fn, "quote(cost: int) -> int") is None


@pytest.mark.parametrize("change", ["case", "same", "conflict"])
def test_bad_example(change):
    leaf = sd.Leaf(
        parents=[],
        tests=["A"],
        paths=["a.py"],
        expected="done",
        behavior={
            "interface": "f(x)",
            "examples": [{"case": "A", "given": "1", "expected": "x"}],
        },
    )
    note = review.Clarification(
        signature="f(x: int) -> str",
        boundary="edge",
        examples=[
            {
                "case": "B" if change == "case" else "A",
                "given": "1",
                "expected": "y" if change == "conflict" else "x",
            }
        ],
    )
    assert review._check_examples(leaf, note)


def test_shared_file_rejects_overlapping_ranges(raw):
    slot = raw["features"][1]["slots"]["T001"]
    other = raw["features"][1]["slots"]["T002"]
    other.update(path=slot["path"], start=slot["start"], end=slot["end"] + 1)
    with pytest.raises(ValueError, match="disjoint"):
        Project.model_validate(raw)
    other["start"] += 1
    Project.model_validate(raw)
    other.update(kind="integer", name="counter")
    del other["start"], other["end"]
    with pytest.raises(ValueError, match="disjoint"):
        Project.model_validate(raw)


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
@pytest.mark.parametrize("newline", ["\r\n", "\n"])
def test_shift_is_bounded_by_original_receipt(tmp_path, newline):
    git = LocalGit(tmp_path)
    git.run("init", "--quiet", "--template=")
    path = "code.py"
    original = "def f():\n    pass  # first\ndef g():\n    pass  # second\n".replace(
        "\n", newline
    )
    (tmp_path / path).write_bytes(original.encode())
    git.run("add", path)
    git.run("commit", "-qm", "original")
    before = git.run("rev-parse", "HEAD").decode().strip()

    def edit(body, label):
        return git.commit(before, {path: ("100644", body.encode())}, tmp_path / label)

    from long_haul.work.local_executor import LocalTask

    task = LocalTask.model_validate(
        {
            "revision": before,
            "core": [path],
            "slot": {"kind": "lines", "path": path, "start": 4, "end": 4},
            "contract": {
                "contract_id": "g",
                "mission_id": "test",
                "objective": "update",
                "allowed_paths": [path],
                "budget": {"wall_seconds": 10, "max_attempts": 1},
                "success_predicates": [
                    {
                        "predicate_id": "valid",
                        "kind": "test",
                        "description": "check",
                        "command": ["python", "test.py"],
                    }
                ],
            },
        }
    )
    entries = {p: (mode, oid) for p, mode, oid in git.entries(before)}
    slots = {
        "f": {"path": path, "start": 2, "end": 2},
        "g": sd._task_context(git, task, entries).slot.receipt(),
    }
    new = original.replace("pass  # first", "a = 2" + newline + "    return a")
    after = edit(new, "insert")
    project = read_admission(ROOT / "project-admission.json")
    sd._advance(git, project, slots, "f", before, after, ["f", "g"])
    assert sd._bound_task(git, task, after, slots["g"]).slot.start == 5
    assert task.slot.start == 4
    corrupt = edit(new.replace("second", "other"), "tamper")
    with pytest.raises(ValueError, match="invalidated"):
        sd._bound_task(git, task, corrupt, slots["g"])


@pytest.mark.skipif(
    not KIT or not shutil.which("git"), reason="trusted kit and Git needed"
)
def test_text_only_cli_and_prepared_execution_checks(tmp_path, raw, capsys):
    root = tmp_path / "repo"
    shutil.copytree(ROOT / "project", root)
    git = LocalGit(root)
    git.run("init", "--quiet", "--template=")
    git.run("add", "--", ".")
    git.run("commit", "-qm", "freeze")
    raw["revision"] = git.run("rev-parse", "HEAD").decode().strip()
    (root / "normalize.py").write_text("raise RuntimeError('do not import')")
    admission = tmp_path / "owner.json"
    admission.write_text(json.dumps(raw))
    parser = argparse.ArgumentParser()
    local_cli.add_commands(parser.add_subparsers(dest="command"))

    def run(folder, *args):
        return local_cli.run(
            parser.parse_args(
                [
                    "local",
                    "prepare",
                    "--repo",
                    str(root),
                    "--kit",
                    KIT,
                    "--admission",
                    str(admission),
                    "--out",
                    str(tmp_path / folder),
                    *args,
                ]
            )
        )

    assert run("scan") == 1
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert len(findings) == 6 and "empty" in str(findings)
    assert not (tmp_path / "scan/prepared.json").exists()
    assert load_record(tmp_path / "scan/clarifications.json")["agenda/T001"][
        "signature"
    ].startswith("select_today(")
    assert (
        run("ready", "--clarifications", str(ROOT / "project-clarifications.json")) == 0
    )
    assert not (tmp_path / "ready/boundary-review.json").exists()
    p = read_admission(tmp_path / "ready/prepared.json")
    if importlib.util.find_spec("hypothesis"):
        assert (
            run(
                "ideas",
                "--clarifications",
                str(ROOT / "project-clarifications.json"),
                "--suggest-boundaries",
                "3",
            )
            == 0
        )
        ideas = tmp_path / "ideas"
        draft = load_record(ideas / "boundary-review.json")
        assert draft["revision"] == raw["revision"]
        assert (
            draft["admission_sha256"]
            == load_record(ideas / "review.json")["admission_sha256"]
        )
        assert 0 < len(draft["tasks"]["capture/T002"]) <= 3
        assert (ideas / "prepared.json").read_bytes() == (
            tmp_path / "ready/prepared.json"
        ).read_bytes()
        design = load_record(ROOT / "project-design.json")
        design["tasks"]["capture/T001"]["operation"] = {
            "kind": "format",
            "order": "irrelevant",
            "boundaries": [{"case": "CASE-001", "given": "'  '", "expected": "''"}],
        }
        file = tmp_path / "design.json"
        file.write_text(json.dumps(design))
        args = [
            "--clarifications",
            str(ROOT / "project-clarifications.json"),
            "--design",
            str(file),
        ]
        assert run("draft", *args, "--suggest-boundaries", "3") == 0
        answer = tmp_path / "draft/boundary-review.json"
        sheet = load_record(answer)
        assert run("unanswered", *args, "--boundary-answers", str(answer)) == 2
        assert "no approved" in capsys.readouterr().err
        case = sheet["tasks"]["capture/T001"][0]
        case["expected"] = repr(" ".join(ast.literal_eval(case["given"])[0].split()))
        answer.write_text(json.dumps(sheet))
        assert run("approved", *args, "--boundary-answers", str(answer)) == 0
        ready = load_record(tmp_path / "approved/prepared.json")
        checked = ready["design"]["tasks"]["capture/T001"]["operation"]["boundaries"]
        assert checked[-1] == {k: case[k] for k in ("given", "case", "expected")}
        sheet["admission_sha256"] = "wrong"
        answer.write_text(json.dumps(sheet))
        assert run("stale", *args, "--boundary-answers", str(answer)) == 2
        assert "admission" in capsys.readouterr().err
    _, tasks, _, _ = compile_project(ROOT / "project", p, Path(KIT))
    text = tasks["agenda/T001"].contract.context
    assert "Available interface: collect(records:" in text and "Zero admits" in text
    assert "key: str" not in tasks["capture/T001"].contract.context
    assert "check_flow.py" not in text
    p.clarifications["agenda/T001"].signature = "bad(x: int) -> int"
    with pytest.raises(ValueError, match="signature"):
        compile_project(ROOT / "project", p, Path(KIT))


@pytest.mark.skipif(not KIT, reason="trusted kit needed")
def test_indirect_coverage_does_not_count(raw):
    raw["features"][1]["depends_on"] = ["dependencies"]
    raw["integration"]["other"] = {
        "path": "other.py",
        "requirements": ["agenda#FR-002", "dependencies#FR-002"],
    }
    raw["integration"]["flow"]["requirements"] = ["agenda#FR-001", "capture#FR-002"]
    raw["clarifications"] = load_record(ROOT / "project-clarifications.json")
    project = Project.model_validate(raw)
    with pytest.raises(ValueError, match="no integration case"):
        compile_project(ROOT / "project", project, Path(KIT))


@pytest.mark.parametrize(
    "signature",
    [
        "f(x: list) -> int",
        "f(x: list[dict]) -> bool",
        "f(x: typing.Any) -> str",
        "f(x: int) -> tuple",
    ],
)
def test_vague_annotations_are_not_ready(signature):
    fn = ast.parse("def f(x):\n    pass").body[0]
    assert "concrete" in review._shape(fn, signature)
    assert (
        review._shape(fn, "f(x: list[tuple[int, str]]) -> dict[str,int] | None") is None
    )
