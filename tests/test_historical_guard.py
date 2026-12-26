"""CPU-only checks for the pinned historical guard fixture; no SUT execution."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from historical_guard_fixture import (
    BASE_COMMIT,
    BASE_TREE,
    DRIVER,
    DRIVER_SOURCE,
    FIX_COMMIT,
    FIXED_BLOB,
    GUARD,
    PLAN,
    SOURCE_BLOB,
    build_root,
)

from long_haul.work.repository_git import _GitObjects
from long_haul.work.worker_candidate import _git


def _apply_plan(source: bytes) -> bytes:
    text = source.decode("utf-8")
    actions = PLAN["actions"]
    assert actions[0] == {"tool": "read", "args": {"path": GUARD}}
    assert actions[1]["tool"] == "edit"
    assert actions[1]["args"]["path"] == GUARD
    for edit in actions[1]["args"]["edits"]:
        old_text = edit["oldText"]
        assert text.count(old_text) == 1
        text = text.replace(old_text, edit["newText"], 1)
    return text.encode("utf-8")


@pytest.mark.skipif(os.name == "nt", reason="the shared _GitObjects helper requires Git on POSIX os.defpath")
def test_fixture_preserves_pinned_tree_and_patch_matches_historical_blob(tmp_path):
    source = Path(__file__).resolve().parents[1]
    source_objects = _GitObjects(source)
    try:
        source_objects.run("cat-file", "-e", BASE_COMMIT + "^{commit}")
    except subprocess.CalledProcessError:
        if os.environ.get("LONG_HAUL_REQUIRE_PI_GVISOR") == "1":
            raise
        pytest.skip("shallow checkout does not contain the pinned historical Git objects")

    root, candidate_commit = build_root(tmp_path, source)
    objects = _GitObjects(root)
    assert objects.run("show", "-s", "--format=%P", candidate_commit).decode().strip() == BASE_COMMIT
    assert objects.run("rev-parse", BASE_COMMIT + "^{tree}").decode().strip() == BASE_TREE

    source_entries = source_objects.entries(BASE_COMMIT)
    candidate_entries = objects.entries(candidate_commit)
    assert set(candidate_entries) == set(source_entries) | {DRIVER}
    assert {k: v for k, v in candidate_entries.items() if k != DRIVER} == source_entries
    assert candidate_entries[DRIVER][0] == "100644"
    assert objects.blob(candidate_entries[DRIVER]) == DRIVER_SOURCE
    assert source_entries[GUARD][1] == SOURCE_BLOB

    original = source_objects.blob(source_entries[GUARD])
    patched = _apply_plan(original)
    assert _git(root, "hash-object", "--stdin", data=patched).decode().strip() == FIXED_BLOB


def test_planned_bytes_match_the_real_change_without_executing_source():
    root = Path(__file__).resolve().parents[1]

    def read(*args):
        return subprocess.check_output(["git", "--no-replace-objects", "-C", str(root), *args], timeout=10)

    if (os.environ.get("LONG_HAUL_REQUIRE_PI_GVISOR") != "1"
            and read("rev-parse", "--is-shallow-repository").strip() == b"true"):
        pytest.skip("ordinary shallow checkout has no historical source requirement")
    before = read("cat-file", "blob", BASE_COMMIT + ":" + GUARD)
    assert read("cat-file", "blob", FIX_COMMIT + "^:" + GUARD) == before
    assert _apply_plan(before) == read("cat-file", "blob", FIX_COMMIT + ":" + GUARD)


def test_plan_and_facade_are_bounded_and_answer_free():
    assert PLAN["mode"] == "success"
    assert [action["tool"] for action in PLAN["actions"]] == ["read", "edit"]
    edit = PLAN["actions"][1]["args"]
    assert set(edit) == {"path", "edits"}
    assert len(edit["edits"]) == 2
    assert all(set(hunk) == {"oldText", "newText"} for hunk in edit["edits"])

    # Parsing is safe here; the driver itself is only executed by the sandbox.
    compile(DRIVER_SOURCE, DRIVER, "exec")
    assert b"/candidate/scripts/check_documentation_artifacts.py" in DRIVER_SOURCE
    assert b"expected_stdout" not in DRIVER_SOURCE
    assert b"build/work-checkpoints/plan.md" not in DRIVER_SOURCE


def test_historical_profile_distinguishes_public_and_sealed_inputs():
    from historical_guard_profile import guard_profile

    from long_haul.work.repository_sandbox import DockerGVisorSandbox

    profile = guard_profile(DockerGVisorSandbox.implementation_reference())
    public, sealed, scope, inspection = profile.checks
    assert {public.command.program, sealed.command.program} == {DRIVER}
    assert public.requirement.classification == "PUBLIC"
    assert sealed.requirement.classification == "SEALED"
    assert public.command.stdin != sealed.command.stdin
    assert public.command.expected_stdout_digest != sealed.command.expected_stdout_digest
    assert scope.kind == "scope" and inspection.artifact_path == DRIVER
    assert "historical-guard" in profile.task.reference
    assert sealed.command.stdin not in str(profile.public_projection())
    assert sealed.command.expected_stdout_digest not in str(profile.public_projection())
