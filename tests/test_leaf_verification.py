"""Public/sealed separation, candidate identity binding and the grader-driven failure taxonomy."""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path

import pytest

from long_haul.work.contracts import EvidenceState, PredicateEvidence, WorkDisposition
from long_haul.work.leaf_verification import (
    FAILURE_TAGS,
    CandidateIdentity,
    CandidateRejected,
    CheckOutcome,
    GraderIdentity,
    PublicCheck,
    SealedCheck,
    SealedLeak,
    SubprocessCheckRunner,
    VerificationPlan,
    assert_no_sealed_leak,
    bound_evaluation,
    check_identity,
    classify_outcome,
    commit_digest,
    directory_digest,
    freeze_candidate,
    grade_sealed,
    merge_tags,
    plan_from_contract,
    run_public_checks,
    tree_digest,
    validate_plan_programs,
)
from long_haul.work.local_executor import LocalTask
from long_haul.work.local_git import LocalGit

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="Git fixture is required")

SECRET = "HIDDEN-ORACLE-41c9"


def repo(tmp_path: Path, counter: bytes = b'def label(n):\n    return f"{n} items"\n'):
    root = tmp_path / "repo"
    root.mkdir()
    git = LocalGit(root)
    git.run("init", "--quiet", "--template=")
    (root / "counter.py").write_bytes(counter)
    (root / "checks").mkdir()
    (root / "checks" / "public.py").write_bytes(
        b"from counter import label\nassert label(1) == '1 item', 'public: singular'\n")
    (root / "checks" / "sealed.py").write_bytes(
        b"import sys\nfrom counter import label\n"
        b"if label(0) != '0 items':\n    sys.exit('" + SECRET.encode() + b" zero case')\n")
    (root / "checks" / "mutate.py").write_bytes(b"open('counter.py', 'a').write('# graded\\n')\n")
    git.run("add", "--", ".")
    git.run("commit", "--quiet", "-m", "seed")
    base = git.run("rev-parse", "HEAD").decode().strip()
    task = LocalTask.model_validate({
        "revision": base,
        "contract": {"contract_id": "c", "mission_id": "m", "objective": "Fix labels.", "allowed_paths": ["counter.py"],
                     "budget": {"wall_seconds": 120, "max_attempts": 2},
                     "success_predicates": [
                         {"predicate_id": "zero", "kind": "test", "description": "zero", "command": ["python", "checks/sealed.py"]},
                     ]},
        "core": ["counter.py"],
    })
    plan = plan_from_contract(task.contract, public=[
        PublicCheck(check_id="singular", description="singular", command=["python", "checks/public.py"])],
        grader=GraderIdentity(grader_id="g", version="1"))
    return git, task, plan, base


def candidate(git, base, tmp_path, text: bytes, name="c"):
    return git.commit(base, {"counter.py": ("100644", text)}, tmp_path / f"{name}.index")


GOOD = b'def label(n):\n    return f"{n} item" if n == 1 else f"{n} items"\n'
HALF = b'def label(n):\n    return f"{n} item"\n'


# ------------------------------------------------------------------------------------------------ plans
def test_plan_binding_and_worker_projection(tmp_path):
    git, task, plan, base = repo(tmp_path)
    assert plan.worker_projection() == [{"check_id": "singular", "description": "singular"}]
    assert "sealed.py" not in json.dumps(plan.worker_projection())
    with pytest.raises(ValueError, match="exactly once"):
        VerificationPlan(sealed=[SealedCheck(predicate_id="zero", command=["python", "a.py"])] * 2,
                         grader=GraderIdentity(grader_id="g", version="1"))
    with pytest.raises(ValueError, match="exactly the contract"):
        VerificationPlan(sealed=[SealedCheck(predicate_id="other", command=["python", "a.py"])],
                         grader=GraderIdentity(grader_id="g", version="1")).bind(task.contract)
    with pytest.raises(ValueError, match="pinned Python"):
        PublicCheck(check_id="x", description="x", command=["bash", "-c", "true"])
    entries = {p: (m, o) for p, m, o in git.entries(base)}
    validate_plan_programs(plan, task.contract, entries)
    editable = plan.model_copy(update={"public": [PublicCheck(check_id="self", description="d",
                                                              command=["python", "counter.py"])]})
    with pytest.raises(ValueError, match="outside candidate edit scope"):
        validate_plan_programs(editable, task.contract, entries)
    assert plan.sealed_fingerprint() != editable.sealed_fingerprint() or plan.public_fingerprint() != \
        editable.public_fingerprint()


# --------------------------------------------------------------------------------------------- identity
def test_tree_digest_matches_e2_snapshot_format(tmp_path):
    files = {"b.py": b"2", "a.py": b"1"}
    pairs = sorted([n, hashlib.sha256(d).hexdigest()] for n, d in files.items())
    expected = hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()
    assert tree_digest(files) == "sha256:" + expected
    folder = tmp_path / "t"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "x.txt").write_bytes(b"x")
    assert directory_digest(folder) == tree_digest({"sub/x.txt": b"x"})


def test_frozen_identity_binds_tree_base_contract_and_predicates(tmp_path):
    git, task, plan, base = repo(tmp_path)
    commit = candidate(git, base, tmp_path, GOOD)
    identity = freeze_candidate(git, base=base, commit=commit, contract=task.contract, plan=plan)
    assert identity.tree_sha256 == commit_digest(git, commit) and identity.predicate_ids == ("zero",)
    check_identity(identity, contract=task.contract, plan=plan, base=base, observed_tree=identity.tree_sha256)
    # Every bound field changes the binding digest.
    for field, value in [("tree_sha256", "sha256:" + "0" * 64), ("base_commit", "1" * 40),
                         ("candidate_commit", "2" * 40), ("predicate_ids", ("other",)),
                         ("contract_fingerprint", "sha256:" + "3" * 64)]:
        assert identity.model_copy(update={field: value}).binding != identity.binding
    changed = task.contract.model_copy(update={"objective": "Different objective"})
    with pytest.raises(CandidateRejected) as stale:
        check_identity(identity, contract=changed, plan=plan)
    assert stale.value.kind == "stale"
    with pytest.raises(CandidateRejected, match="check plan changed"):
        check_identity(identity, contract=task.contract, plan=plan.model_copy(update={"public": []}))
    with pytest.raises(CandidateRejected, match="base revision moved"):
        check_identity(identity, contract=task.contract, plan=plan, base="4" * 40)
    with pytest.raises(CandidateRejected) as mutated:
        check_identity(identity, contract=task.contract, plan=plan, observed_tree="sha256:" + "5" * 64)
    assert mutated.value.kind == "mutated"
    with pytest.raises(ValueError):
        CandidateIdentity(**{**identity.model_dump(), "predicate_ids": ("b", "a")})


def test_candidate_must_be_a_direct_child_of_the_frozen_base(tmp_path):
    git, task, plan, base = repo(tmp_path)
    first = candidate(git, base, tmp_path, HALF, "first")
    grandchild = git.commit(first, {"counter.py": ("100644", GOOD)}, tmp_path / "g.index")
    with pytest.raises(CandidateRejected) as rejected:
        freeze_candidate(git, base=base, commit=grandchild, contract=task.contract, plan=plan)
    assert rejected.value.kind == "stale"


def test_mutated_candidate_digest_is_rejected_by_sealed_grading(tmp_path):
    git, task, plan, base = repo(tmp_path)
    good = candidate(git, base, tmp_path, GOOD)
    identity = freeze_candidate(git, base=base, commit=good, contract=task.contract, plan=plan)
    runner = SubprocessCheckRunner()
    grade = grade_sealed(git, identity, task.contract, plan, runner, deadline=time.monotonic() + 60, base=base)
    assert grade.disposition is WorkDisposition.ACCEPTED
    assert all(e.artifact_fingerprint == "candidate:" + identity.tree_sha256 for e in grade.evaluation.evidence)
    # Swap the commit under an identity that still claims the good tree digest.
    other = candidate(git, base, tmp_path, GOOD + b"# extra\n", "other")
    forged = identity.model_copy(update={"candidate_commit": other})
    with pytest.raises(CandidateRejected) as rejected:
        grade_sealed(git, forged, task.contract, plan, runner, deadline=time.monotonic() + 60)
    assert rejected.value.kind == "mutated"
    # A stale identity (different contract) is refused before any check runs.
    with pytest.raises(CandidateRejected) as stale:
        grade_sealed(git, identity, task.contract.model_copy(update={"objective": "x"}), plan, runner,
                     deadline=time.monotonic() + 60)
    assert stale.value.kind == "stale"


def test_grader_that_mutates_the_candidate_cannot_accept(tmp_path):
    git, task, plan, base = repo(tmp_path)
    mutating = VerificationPlan(public=plan.public, grader=plan.grader,
                                sealed=[SealedCheck(predicate_id="zero", command=["python", "checks/mutate.py"])])
    commit = candidate(git, base, tmp_path, GOOD)
    identity = freeze_candidate(git, base=base, commit=commit, contract=task.contract, plan=mutating)
    grade = grade_sealed(git, identity, task.contract, mutating, SubprocessCheckRunner(), deadline=time.monotonic() + 60)
    assert grade.disposition is WorkDisposition.INCOMPLETE and "infrastructure" in grade.failure_tags


def test_evidence_not_bound_to_frozen_bytes_is_invalidated(tmp_path):
    git, task, plan, base = repo(tmp_path)
    identity = freeze_candidate(git, base=base, commit=candidate(git, base, tmp_path, GOOD), contract=task.contract,
                                plan=plan)
    bound = PredicateEvidence(predicate_id="zero", state=EvidenceState.PASS, source="sealed",
                              artifact_fingerprint="candidate:" + identity.tree_sha256)
    assert bound_evaluation(task.contract, identity, [bound]).disposition is WorkDisposition.ACCEPTED
    stale = bound.model_copy(update={"artifact_fingerprint": "candidate:sha256:" + "0" * 64})
    result = bound_evaluation(task.contract, identity, [stale])
    assert result.disposition is WorkDisposition.INCOMPLETE
    assert bound_evaluation(task.contract, identity, []).disposition is WorkDisposition.INCOMPLETE  # incomplete
    with pytest.raises(ValueError, match="unique"):
        bound_evaluation(task.contract, identity, [bound, bound])


# ------------------------------------------------------------------------------------- public vs sealed
def test_sealed_diagnostics_stay_private_and_public_feedback_is_exact(tmp_path):
    git, task, plan, base = repo(tmp_path)
    commit = candidate(git, base, tmp_path, b'def label(n):\n    return "x"\n')
    target = tmp_path / "arena" / "candidate"
    target.mkdir(parents=True)
    git.materialize(commit, target)
    report = run_public_checks(plan, target, target.parent, SubprocessCheckRunner(), deadline=time.monotonic() + 60)
    assert report.state == "FAIL" and report.failed_rules == ["singular"]
    assert "AssertionError: public: singular" in report.repair_feedback()
    identity = freeze_candidate(git, base=base, commit=commit, contract=task.contract, plan=plan)
    grade = grade_sealed(git, identity, task.contract, plan, SubprocessCheckRunner(), deadline=time.monotonic() + 60)
    assert grade.disposition is WorkDisposition.REJECTED
    assert SECRET in grade.private_diagnostics["zero"]
    assert SECRET not in json.dumps(grade.summary()) and SECRET not in grade.evaluation.model_dump_json()
    assert SECRET not in repr(grade)
    feedback = report.repair_feedback()
    assert_no_sealed_leak(feedback, plan, grade, public=report)
    with pytest.raises(SealedLeak):
        assert_no_sealed_leak(feedback + "\n" + grade.private_diagnostics["zero"], plan, grade, public=report)
    with pytest.raises(SealedLeak):
        assert_no_sealed_leak("run python checks/sealed.py to see", plan)


def test_public_checks_timeout_and_skip(tmp_path):
    git, _task, plan, base = repo(tmp_path)
    target = tmp_path / "c"
    target.mkdir()
    git.materialize(base, target)
    expired = run_public_checks(plan, target, tmp_path, SubprocessCheckRunner(), deadline=time.monotonic() - 1)
    assert expired.state == "UNKNOWN" and expired.failure_tags == ["timeout"]
    skipped = run_public_checks(plan.model_copy(update={"public": []}), target, tmp_path, SubprocessCheckRunner(),
                                deadline=time.monotonic() + 5)
    assert skipped.state == "SKIPPED" and skipped.repair_feedback() == ""


# --------------------------------------------------------------------------------------------- taxonomy
@pytest.mark.parametrize(("outcome", "tags"), [
    (CheckOutcome("completed", 0, b"", b""), []),
    (CheckOutcome("timeout", None, b"", b""), ["timeout"]),
    (CheckOutcome("output_limit", None, b"", b""), ["resource"]),
    (CheckOutcome("error", None, b"", b"no python"), ["infrastructure"]),
    (CheckOutcome("completed", 1, b"", b"  File 'x', line 2\nSyntaxError: invalid syntax\n"), ["syntax"]),
    (CheckOutcome("completed", 1, b"", b"IndentationError: unexpected indent\n"), ["syntax"]),
    (CheckOutcome("completed", 1, b"", b"NameError: name 'labl' is not defined\n"), ["hallucinated-symbol"]),
    (CheckOutcome("completed", 1, b"", b"ImportError: cannot import name 'x'\n"), ["hallucinated-symbol"]),
    (CheckOutcome("completed", 1, b"", b"AssertionError\n"), ["unknown"]),
    (CheckOutcome("completed", 1, b"LONG_HAUL_FAILURE_TAG: ordering\n", b"NameError: x\n"), ["ordering"]),
    (CheckOutcome("completed", 1, b"LONG_HAUL_FAILURE_TAG=boundary\r\nLONG_HAUL_FAILURE_TAG: stall\n", b""),
     ["boundary", "stall"]),
    (CheckOutcome("completed", 1, b"LONG_HAUL_FAILURE_TAG: flaky\n", b""), ["unknown"]),
    (CheckOutcome("completed", 2, b"the label was wrong at the boundary", b""), ["unknown"]),
])
def test_failure_taxonomy_derives_only_from_explicit_diagnostics(outcome, tags):
    assert classify_outcome(outcome) == tags
    assert set(classify_outcome(outcome)) <= set(FAILURE_TAGS)


def test_taxonomy_is_closed():
    assert FAILURE_TAGS == ("boundary", "ordering", "syntax", "timeout", "hallucinated-symbol", "scope", "delivery",
                            "stall", "resource", "infrastructure", "unknown")
    assert merge_tags(["scope"], ["delivery", "scope"]) == ["delivery", "scope"]
    with pytest.raises(ValueError):
        merge_tags(["made-up"])
