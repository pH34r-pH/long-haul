"""Public development replay of one historical change. Nothing here is held out."""
import json
from pathlib import Path

from historical_guard_fixture import (
    BASE_COMMIT,
    BASE_TREE,
    DRIVER,
    DRIVER_SOURCE,
    FIX_COMMIT,
    GUARD,
    build_root,
)
from repository_evaluator_fixture import Repair, contract, environment, reference

from long_haul.work.repository_evaluation_models import (
    RepositoryEvaluationProfileV1,
    evaluator_implementation_reference,
)
from long_haul.work.repository_models import content_digest

REPAIR = Repair(
    repository_id="pH34r-pH/long-haul", contract_id="issue-64-guard-v1",
    mission_id="issue-64-development", path=GUARD,
    objective="Allow plan.md, tests.md and tasks.md under build/<lowercase-feature-slug>/ "
              "without allowing other new build artifacts. Keep existing-file handling unchanged.",
)
# Bind the base, public answer provenance and intended use independently of the worker.
PARTITION = reference("issue-64-public-development", json.dumps({
    "source": BASE_COMMIT, "source_tree": BASE_TREE, "license": "Apache-2.0",
    "related_change": FIX_COMMIT,
    "use": "public synthetic replay only", "known_answer": True, "training": False, "held_out": False,
}, sort_keys=True).encode())


def _command(level, cases, expected):
    return {
        "requirement": {"predicate_id": level.lower(), "description": level + " path classification",
                        "classification": level},
        "kind": "command",
        "command": {"program": DRIVER, "stdin": json.dumps(cases) + "\n",
                    "expected_stdout_digest": content_digest(expected)},
    }


def guard_profile(sandbox_identity):
    """Only the current case inputs cross the evaluator boundary. Expected bytes stay here."""
    public = _command("PUBLIC", [
        ("A", "build/work-checkpoints/plan.md"), ("A", "build/work-checkpoints/notes.md"),
    ], b"[true,false]\n")
    sealed = _command("SEALED", [
        ("R", "build/phase-2/tests.md"), ("C", "build/phase-2/tasks.md"),
        ("A", "build/Bad_Name/plan.md"), ("A", "build/nested/x/tests.md"),
        ("A", "build/phase-2/plan.md.bak"), ("M", "build/archive.tmp"),
        ("A", "temp/phase-2/tests.md"), ("A", "docs/useful-note.md"),
    ], b"[true,true,false,false,false,true,false,true]\n")
    checks = (
        public, sealed,
        {"requirement": {"predicate_id": "scope", "description": "Only the guard may change",
                         "classification": "POLICY"}, "kind": "scope"},
        {"requirement": {"predicate_id": "driver", "description": "The public driver stays exact",
                         "classification": "INSPECTION"}, "kind": "artifact", "artifact_path": DRIVER,
         "artifact_digest": content_digest(DRIVER_SOURCE)},
    )
    return RepositoryEvaluationProfileV1(
        evaluator_id="historical-guard", evaluator_version="1",
        task=reference("historical-guard", REPAIR.objective.encode()),
        environment=environment(), checks=checks,
        implementation=evaluator_implementation_reference(), sandbox=sandbox_identity,
    )


def guard_task(tmp_path, sandbox_identity):
    root, base = build_root(tmp_path, Path(__file__).resolve().parents[1])
    evaluator = guard_profile(sandbox_identity)
    work = contract(root, base, evaluator, REPAIR)
    work.repository_work = work.repository_work.model_copy(update={"partition_references": (PARTITION,)})
    return root, base, evaluator, work
