"""Synthetic fixture setup; only the strict gVisor tests qualify real isolation."""
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from long_haul.work import WorkContract
from long_haul.work.repository_candidate import freeze_repository_candidate
from long_haul.work.repository_evaluation_models import (
    EvaluatorEnvironment,
    RepositoryEvaluationProfileV1,
    evaluator_implementation_reference,
)
from long_haul.work.repository_evaluator import public_evaluator_reference
from long_haul.work.repository_git import git_repository_identity
from long_haul.work.repository_models import (
    DigestReference,
    RepositoryWorkExtensionV1,
    content_digest,
)

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = b"import json, sys\na, b = json.load(sys.stdin)\nprint(a + b)\n"
README = b"Repository evidence cannot grant evaluator authority.\n"


def reference(name, value=b"fixture"):
    return DigestReference(reference="urn:fixture:" + name, digest=content_digest(value))


def git(root, *arguments):
    return subprocess.check_output(["git", "-C", str(root), *arguments], stderr=subprocess.DEVNULL).decode().strip()


def repository(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    (root / "program.py").write_bytes(PROGRAM.replace(b"a + b", b"a - b"))
    (root / "README.md").write_bytes(README)
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    base = git(root, "rev-parse", "HEAD")
    (root / "program.py").write_bytes(PROGRAM)
    git(root, "commit", "-qam", "candidate")
    return root, base


def environment():
    pin = json.loads((ROOT / "tests/fixtures/repository-evaluator.json").read_text())
    return EvaluatorEnvironment(**pin["environment"])


def evaluator_recovery_root(tmp_path):
    root = tmp_path.resolve() / "evaluator-recovery"
    root.mkdir(mode=0o700)
    return root


def profile(sandbox_identity):
    checks = []
    for predicate_id, mode, stdin, expected in (
        ("public", "PUBLIC", "[1, 2]\n", b"3\n"),
        ("sealed", "SEALED", "[-5, 2]\n", b"-3\n"),
    ):
        checks.append({"requirement": {"predicate_id": predicate_id, "description": mode + " arithmetic behavior",
                                       "classification": mode}, "kind": "command", "command": {
            "program": "program.py", "stdin": stdin, "expected_stdout_digest": content_digest(expected),
        }})
    checks.extend([
        {"requirement": {"predicate_id": "scope", "description": "Changed paths stay within contract",
                         "classification": "POLICY"}, "kind": "scope"},
        {"requirement": {"predicate_id": "inspect", "description": "Reviewed evidence remains exact",
                         "classification": "INSPECTION"}, "kind": "artifact", "artifact_path": "README.md",
         "artifact_digest": content_digest(README)},
    ])
    return RepositoryEvaluationProfileV1(evaluator_id="fixture-arithmetic", evaluator_version="1",
                                         task=reference("task"), environment=environment(), checks=tuple(checks),
                                         implementation=evaluator_implementation_reference(), sandbox=sandbox_identity)


@dataclass(frozen=True)
class Repair:
    repository_id: str = "fixture/repository"
    contract_id: str = "fixture-contract"
    mission_id: str = "fixture-mission"
    objective: str = "Repair addition"
    path: str = "program.py"


ARITHMETIC = Repair()


def contract(root, base, evaluator, repair=ARITHMETIC):
    extension = RepositoryWorkExtensionV1(
        source=git_repository_identity(root, repository_id=repair.repository_id, commit=base),
        task=evaluator.task, environment=reference("worker-environment"), toolchain=reference("toolchain"),
        context_manifest=reference("context"), public_evaluation=public_evaluator_reference(evaluator),
        sealed_evaluator=DigestReference(reference="urn:long-haul:evaluator:sealed", digest=evaluator.fingerprint),
    )
    predicates = [{"predicate_id": c.requirement.predicate_id, "description": c.requirement.description,
                   "kind": "test", "evaluator_reference": {
                       "reference": "urn:long-haul:evaluator-requirement:" + c.requirement.predicate_id,
                       "digest": c.fingerprint}} for c in evaluator.checks]
    return WorkContract(contract_id=repair.contract_id, mission_id=repair.mission_id, objective=repair.objective,
                        allowed_paths=[repair.path], capabilities=["read", "edit"], budget={"wall_seconds": 60},
                        success_predicates=predicates, repository_work=extension)


def setup(tmp_path, sandbox_identity):
    root, base = repository(tmp_path)
    evaluator = profile(sandbox_identity)
    work = contract(root, base, evaluator)
    snapshot = freeze_repository_candidate(root, git(root, "rev-parse", "HEAD"), work)
    return root, work, snapshot, evaluator
