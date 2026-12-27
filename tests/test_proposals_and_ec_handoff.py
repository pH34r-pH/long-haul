"""End-to-end tests for proposal synthesis, Experiment Compiler #128 handoff, and ``engine_cli``."""
from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from long_haul.engine_cli import main as engine_cli_main
from long_haul.events.anchors import FileAnchorSink
from long_haul.events.store import EventStore
from long_haul.experiments.bottlenecks import (
    canonical_bottlenecks_bytes,
    detect_bottlenecks,
)
from long_haul.experiments.compiler_handoff import (
    DEFAULT_COMPILER_ROOT,
    CompilerHandoffError,
    compile_draft,
    handoff_proposal,
    verify_draft,
    write_draft_recipe,
)
from long_haul.experiments.leaf_history import import_history
from long_haul.experiments.leaf_metrics import (
    canonical_metrics_bytes,
    reduce_leaf_metrics,
)
from long_haul.experiments.proposals import (
    E3_RESERVED_FIXTURES,
    ProposalDraft,
    compute_proposal_identity,
    select_proposal,
    synthesize_proposals,
)

PHASE_E_ROOT = Path(r"C:\Users\tyler\.long-haul\t3-eval\phase-e")

EXPECTED_RECIPE_FILES = {
    "experiment.json",
    "ro-crate-metadata.json",
    "dependency-closure.json",
    "source/protocol.md",
    "source/analysis-plan.json",
    "source/selection.json",
    "source/evidence-inventory.json",
    "source/workload.json",
    "source/acceptance.json",
    "source/environment.json",
    "source/resource-budget.json",
    "source/grader-contract.json",
}


def _ingest_and_detect(tmp_path: Path) -> EventStore:
    """Steps 1-3: ingest the real receipts, then rebuild metrics and bottlenecks twice (byte-identical)."""
    anchor_path = tmp_path / "anchor" / "head.json"
    store = EventStore(tmp_path / "store" / "events.jsonl", anchor_sink=FileAnchorSink(anchor_path))

    # 1. Ingest real E1 + E2 + E2.1 + E2.1-replay receipts
    imp = import_history(store, PHASE_E_ROOT)
    assert imp.appended == 80
    assert imp.already_present == 0

    # 2. Rebuild metrics twice -> byte-identical
    metrics_1 = reduce_leaf_metrics(store)
    metrics_2 = reduce_leaf_metrics(store)
    assert canonical_metrics_bytes(metrics_1) == canonical_metrics_bytes(metrics_2)

    # 3. Detect real bottlenecks twice -> byte-identical
    bottlenecks_1 = detect_bottlenecks(store)
    bottlenecks_2 = detect_bottlenecks(store)
    assert canonical_bottlenecks_bytes(bottlenecks_1) == canonical_bottlenecks_bytes(bottlenecks_2)
    assert bottlenecks_1["finding_count"] >= 3
    rule_ids = {f["rule_id"] for f in bottlenecks_1["findings"]}
    assert {"public_green_independent_red", "repeated_green_checks", "low_useful_yield"} <= rule_ids
    return store


def _synthesize_twice(store: EventStore):
    # 4. Synthesize leaf-boundary-feedback-v1 twice -> canonical bytes identical
    draft_1 = select_proposal(synthesize_proposals(store), recipe_id="leaf-boundary-feedback-v1")
    draft_2 = select_proposal(synthesize_proposals(store), recipe_id="leaf-boundary-feedback-v1")
    assert draft_1.canonical_bytes() == draft_2.canonical_bytes()
    assert draft_1.proposal_id == draft_2.proposal_id
    assert draft_1.proposal_digest == draft_2.proposal_digest
    assert draft_1.question == "Does deterministic boundary feedback improve first-pass acceptance on unfamiliar formatting tasks?"
    assert tuple(draft_1.e3_reserved_fixtures) == E3_RESERVED_FIXTURES
    assert set(draft_1.pilot_fixtures).isdisjoint(E3_RESERVED_FIXTURES)
    assert len(draft_1.pilot_fixtures) == 12
    assert draft_1.workload["total_assignments"] == 24
    assert draft_1.resource_budget["max_wall_seconds_per_assignment"] == 600
    assert draft_1.resource_budget["max_total_assignment_wall_seconds"] == 14400
    assert draft_1.acceptance["pilot_decision_rule"]["min_additional_paired_first_pass_wins"] == 2
    assert len(draft_1.evidence_inventory["corroborating_e1_boundary_cohorts"]) == 4
    return draft_1, draft_2


def _emit_and_compile_twice(tmp_path: Path, draft_1, draft_2) -> tuple[Path, Path, str]:
    # 5. Emit recipe directory twice and compile TWICE with actual experiment_compiler
    dir_1 = tmp_path / "build1" / "leaf-boundary-feedback-v1"
    dir_2 = tmp_path / "build2" / "leaf-boundary-feedback-v1"
    zip_1 = tmp_path / "build1" / "plan-1.zip"
    zip_2 = tmp_path / "build2" / "plan-2.zip"

    handoff_1 = handoff_proposal(draft_1, dir_1, package_zip=zip_1)
    handoff_2 = handoff_proposal(draft_2, dir_2, package_zip=zip_2)

    emitted_files = {p.relative_to(dir_1).as_posix() for p in dir_1.rglob("*") if p.is_file()}
    assert emitted_files == EXPECTED_RECIPE_FILES
    for rel in sorted(EXPECTED_RECIPE_FILES):
        assert (dir_1 / rel).read_bytes() == (dir_2 / rel).read_bytes(), f"non-deterministic bytes in {rel}"

    assert handoff_1["package_sha256"] == handoff_2["package_sha256"]
    assert zip_1.read_bytes() == zip_2.read_bytes()
    retained_sha256 = handoff_1["package_sha256"]

    verify_report = handoff_1["verify_report"]
    assert verify_report["status"] == "integrity-verified"
    assert verify_report["verificationBasis"] == "complete-package-sha256"
    assert verify_report["matchedReviewedRecipe"] is True
    assert verify_report["matchedExpectedPackage"] is True
    assert verify_report["lifecycle"]["creativeWorkStatus"] == "Draft"
    assert verify_report["lifecycle"]["attemptCount"] == 0
    assert verify_report["lifecycle"]["processRunCrate"] is False
    assert verify_report["lifecycle"]["potentialActionCount"] == 1
    return dir_1, zip_1, retained_sha256


def _assert_source_tampering_fails(tmp_path: Path, dir_1: Path, zip_1: Path, retained_sha256: str) -> None:
    # 6a. Mutate source/protocol.md on disk -> verify_draft and compile_draft MUST FAIL
    tampered_dir = tmp_path / "tampered-source" / "leaf-boundary-feedback-v1"
    shutil.copytree(dir_1, tampered_dir)
    protocol_file = tampered_dir / "source" / "protocol.md"
    protocol_file.write_text(
        protocol_file.read_text(encoding="utf-8").replace("600 wall-clock seconds", "9999 wall-clock seconds"),
        encoding="utf-8",
    )
    with pytest.raises(CompilerHandoffError, match="source integrity mismatch for source/protocol.md"):
        verify_draft(zip_1, recipe_path=tampered_dir / "experiment.json", expected_sha256=retained_sha256)
    with pytest.raises(CompilerHandoffError, match="source integrity mismatch for source/protocol.md"):
        compile_draft(tampered_dir / "experiment.json", tmp_path / "tampered-source" / "out.zip")


def _assert_archive_tampering_fails(tmp_path: Path, zip_1: Path, retained_sha256: str) -> None:
    # 6b. Mutate experiment/protocol.md inside the compiled ZIP archive -> actual experiment_compiler verify MUST FAIL
    tampered_zip = tmp_path / "tampered-archive.zip"
    with zipfile.ZipFile(zip_1, "r") as src_zf, zipfile.ZipFile(tampered_zip, "w", compression=zipfile.ZIP_DEFLATED) as dst_zf:
        for info in src_zf.infolist():
            data = src_zf.read(info.filename)
            if info.filename == "experiment/protocol.md":
                data = data + b"\n<!-- unauthorized protocol edit -->\n"
            dst_zf.writestr(info, data)

    with pytest.raises(CompilerHandoffError, match="experiment_compiler verify failed"):
        verify_draft(tampered_zip)
    with pytest.raises(CompilerHandoffError, match="experiment_compiler verify failed"):
        verify_draft(tampered_zip, expected_sha256=retained_sha256)


def _assert_altered_recipe_fails(tmp_path: Path, draft_1, dir_1: Path, retained_sha256: str) -> None:
    # 6c. Re-emit a legitimately re-hashed recipe with altered protocol text -> actual experiment_compiler verify
    # against original recipe OR original retained expected_sha256 MUST FAIL
    altered_draft = draft_1.model_copy(
        update={
            "protocol_md": draft_1.protocol_md + "\n## Unauthorized addendum\n\nExtra unreviewed instruction.\n",
            "protocol_sha256": "sha256:"
            + __import__("hashlib")
            .sha256((draft_1.protocol_md + "\n## Unauthorized addendum\n\nExtra unreviewed instruction.\n").encode("utf-8"))
            .hexdigest(),
        }
    )
    altered_dir = tmp_path / "altered" / "leaf-boundary-feedback-v1"
    altered_zip = tmp_path / "altered" / "altered.zip"
    altered_recipe = write_draft_recipe(altered_draft, altered_dir)
    compile_draft(altered_recipe, altered_zip)
    with pytest.raises(CompilerHandoffError, match="Package SHA-256 mismatch"):
        verify_draft(altered_zip, recipe_path=altered_recipe, expected_sha256=retained_sha256)
    with pytest.raises(CompilerHandoffError, match="Package manifest differs from reviewed recipe"):
        verify_draft(altered_zip, recipe_path=dir_1 / "experiment.json")


def _assert_grader_tampering_fails(tmp_path: Path, dir_1: Path, zip_1: Path, retained_sha256: str) -> None:
    # 6d. Mutate source/grader-contract.json (evaluator identity) -> verify_draft MUST FAIL
    grader_tampered = tmp_path / "tampered-grader" / "leaf-boundary-feedback-v1"
    shutil.copytree(dir_1, grader_tampered)
    grader_path = grader_tampered / "source" / "grader-contract.json"
    grader_doc = json.loads(grader_path.read_text(encoding="utf-8"))
    grader_doc["hidden_feedback_to_worker"] = "allowed"
    grader_path.write_text(json.dumps(grader_doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(CompilerHandoffError, match="source integrity mismatch for source/grader-contract.json"):
        verify_draft(zip_1, recipe_path=grader_tampered / "experiment.json", expected_sha256=retained_sha256)


@pytest.mark.skipif(
    not PHASE_E_ROOT.is_dir() or not DEFAULT_COMPILER_ROOT.is_dir(),
    reason="frozen host Phase E receipts or experiment-compiler checkout not present",
)
def test_end_to_end_real_receipts_to_verified_ec_draft_and_tamper_failures(tmp_path: Path):
    """Full CPU/offline validation gate:
    1. Ingest real E1/E2/E2.1 receipts into a temp anchored EventStore.
    2. Rebuild cohort metrics twice -> byte-identical.
    3. Detect real bottlenecks.
    4. Synthesize ``leaf-boundary-feedback-v1`` twice -> canonical bytes identical & E3 reservations preserved.
    5. Compile TWICE with actual ``experiment_compiler`` -> retained SHA-256 matches both & verifies cleanly.
    6. Mutate protocol & evaluator files -> assert ``verify`` FAILS!
    """
    assert PHASE_E_ROOT.is_dir(), f"expected retained Phase E receipts at {PHASE_E_ROOT}"
    assert (DEFAULT_COMPILER_ROOT / "experiment_compiler" / "__init__.py").is_file()

    store = _ingest_and_detect(tmp_path)
    draft_1, draft_2 = _synthesize_twice(store)
    dir_1, zip_1, retained_sha256 = _emit_and_compile_twice(tmp_path, draft_1, draft_2)
    _assert_source_tampering_fails(tmp_path, dir_1, zip_1, retained_sha256)
    _assert_archive_tampering_fails(tmp_path, zip_1, retained_sha256)
    _assert_altered_recipe_fails(tmp_path, draft_1, dir_1, retained_sha256)
    _assert_grader_tampering_fails(tmp_path, dir_1, zip_1, retained_sha256)


def test_proposal_identity_sensitivity_and_e3_reservation_guard():
    base_cutoff = {"log_id": "log-1", "seq": 80, "head_hash": "a" * 64, "integrity_status": "verified_against_anchor"}
    base_cohorts = [
        {
            "cohort_id": "sha256:" + "1" * 64,
            "stratum": {"stage": "E2", "arm": "tools", "task_family": "add-slugify"},
            "assignments": 2,
            "accepted": 0,
            "trigger_count": 2,
        }
    ]
    base_proto = b"# Protocol v1\n"

    id_0, dig_0, _ = compute_proposal_identity(
        detector_version="astra-6.3-mvp-v1",
        evidence_cutoff=base_cutoff,
        cohort_inventory=base_cohorts,
        protocol_bytes=base_proto,
    )
    # Changing ANY of detector_version, evidence_cutoff, cohort_inventory, or protocol_bytes changes proposal identity
    assert compute_proposal_identity(
        detector_version="astra-6.3-mvp-v2",
        evidence_cutoff=base_cutoff,
        cohort_inventory=base_cohorts,
        protocol_bytes=base_proto,
    )[1] != dig_0
    assert compute_proposal_identity(
        detector_version="astra-6.3-mvp-v1",
        evidence_cutoff={**base_cutoff, "seq": 81},
        cohort_inventory=base_cohorts,
        protocol_bytes=base_proto,
    )[1] != dig_0
    assert compute_proposal_identity(
        detector_version="astra-6.3-mvp-v1",
        evidence_cutoff=base_cutoff,
        cohort_inventory=[{**base_cohorts[0], "assignments": 3}],
        protocol_bytes=base_proto,
    )[1] != dig_0
    assert compute_proposal_identity(
        detector_version="astra-6.3-mvp-v1",
        evidence_cutoff=base_cutoff,
        cohort_inventory=base_cohorts,
        protocol_bytes=b"# Protocol v2\n",
    )[1] != dig_0
    assert id_0.startswith("proposal-v1:")

    # ProposalDraft refuses any overlap with reserved Phase E3 transfer fixtures
    proto_sha = "sha256:" + __import__("hashlib").sha256(base_proto).hexdigest()
    with pytest.raises(ValidationError, match="reserved Phase E3 fixtures"):
        ProposalDraft(
            proposal_id=id_0,
            proposal_digest=dig_0,
            recipe_id="leaf-boundary-feedback-v1",
            title="Test",
            question="Question?",
            finding_id="sha256:" + "2" * 64,
            finding_rank=1,
            rule_id="public_green_independent_red",
            detector_version="astra-6.3-mvp-v1",
            evidence_cutoff=base_cutoff,
            e3_reserved_fixtures=list(E3_RESERVED_FIXTURES),
            pilot_fixtures=["transfer-format-1"],
            protocol_sha256=proto_sha,
            protocol_md=base_proto.decode("utf-8"),
            analysis_plan={},
            selection={},
            evidence_inventory={},
            workload={},
            acceptance={},
            environment={},
            resource_budget={},
            grader_contract={},
        )


def _run_engine_cli(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    assert engine_cli_main(list(argv)) == 0
    return capsys.readouterr().out


@pytest.mark.skipif(
    not PHASE_E_ROOT.is_dir() or not DEFAULT_COMPILER_ROOT.is_dir(),
    reason="frozen host Phase E receipts or experiment-compiler checkout not present",
)
def test_engine_cli_all_five_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store_path = tmp_path / "cli" / "events.jsonl"
    anchor_path = tmp_path / "cli" / "anchor.json"
    metrics_out = tmp_path / "cli" / "metrics.json"
    detect_out = tmp_path / "cli" / "detect.json"
    propose_out = tmp_path / "cli" / "proposal.json"
    handoff_out = tmp_path / "cli" / "handoff.json"
    recipe_dir = tmp_path / "cli" / "recipes" / "leaf-boundary-feedback-v1"
    package_zip = tmp_path / "cli" / "packages" / "leaf-boundary-feedback-v1.zip"
    source = ["--store", str(store_path), "--anchor", str(anchor_path)]
    recipe = ["--recipe-id", "leaf-boundary-feedback-v1"]

    imported = _run_engine_cli(capsys, "import-history", *source, "--phase-e", str(PHASE_E_ROOT))
    assert json.loads(imported)["appended"] == 80

    _run_engine_cli(capsys, "metrics", *source, "--output", str(metrics_out))
    assert json.loads(metrics_out.read_text(encoding="utf-8"))["overall"]["assignments"]["runs"] == 48

    _run_engine_cli(capsys, "detect", *source, "--output", str(detect_out))
    assert json.loads(detect_out.read_text(encoding="utf-8"))["finding_count"] >= 3

    _run_engine_cli(capsys, "propose", *source, *recipe, "--output", str(propose_out))
    assert json.loads(propose_out.read_text(encoding="utf-8"))["recipe_id"] == "leaf-boundary-feedback-v1"

    _run_engine_cli(capsys, "handoff", *source, *recipe, "--recipe-dir", str(recipe_dir),
                    "--package", str(package_zip), "--output", str(handoff_out))
    handoff_doc = json.loads(handoff_out.read_text(encoding="utf-8"))
    assert handoff_doc["compiled"] is True
    assert handoff_doc["verify_report"]["status"] == "integrity-verified"
    assert package_zip.is_file()
