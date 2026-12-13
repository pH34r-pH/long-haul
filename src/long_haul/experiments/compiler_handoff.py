"""Experiment Compiler ``#128`` zero-attempt Draft handoff and offline verification.

Emits an ordinary source-owned ``compiled-experiment-lifecycle-v1`` recipe directory:

.. code-block:: text

    <proposal-slug>/
      experiment.json
      ro-crate-metadata.json
      dependency-closure.json
      source/
        protocol.md
        analysis-plan.json
        selection.json
        evidence-inventory.json
        workload.json
        acceptance.json
        environment.json
        resource-budget.json
        grader-contract.json

Zero-attempt Drafts carry ``creativeWorkStatus: "Draft"`` on ``experiment/protocol.md`` and
``https://schema.org/PotentialActionStatus`` on ``#planned-pilot-run``, making no Process Run Crate execution claim.
Compilation and verification invoke the actual ``experiment_compiler`` toolchain offline in isolated Python mode.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .proposals import ProposalDraft

DEFAULT_COMPILER_ROOT = Path(
    os.environ.get("EXPERIMENT_COMPILER_ROOT", r"C:\Users\tyler\source\experiment-compiler")
)
DEFAULT_SOURCE_REPOSITORY = "pH34r-pH/long-haul"
DEFAULT_SOURCE_COMMIT = "1c853e120d08a5a01ee99186f2ced6c15fb4fac5"
DEFAULT_FAMILY_ID = "https://experiments.tyharbin.com/#family-long-haul-coding-leaves"
DEFAULT_FAMILY_NAME = "Long Haul verified coding leaves"

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_SHA1_HEX = re.compile(r"^[0-9a-f]{40}$")

_EC_BOOTSTRAP = (
    "import runpy,sys;"
    "root=sys.argv.pop(1);"
    "module=sys.argv.pop(1);"
    "sys.path.insert(0,root);"
    "sys.argv[0]=module;"
    "runpy.run_module(module,run_name='__main__')"
)

SOURCE_JSON_MEMBERS: tuple[tuple[str, str, str], ...] = (
    ("analysis_plan", "source/analysis-plan.json", "experiment/analysis-plan.json"),
    ("selection", "source/selection.json", "experiment/selection.json"),
    ("evidence_inventory", "source/evidence-inventory.json", "experiment/evidence-inventory.json"),
    ("workload", "source/workload.json", "experiment/workload.json"),
    ("acceptance", "source/acceptance.json", "experiment/acceptance.json"),
    ("environment", "source/environment.json", "experiment/environment.json"),
    ("resource_budget", "source/resource-budget.json", "experiment/resource-budget.json"),
    ("grader_contract", "source/grader-contract.json", "experiment/grader-contract.json"),
)


class CompilerHandoffError(ValueError):
    """Raised when recipe emission, source integrity, compilation, or verification fails."""


def _ec_json_bytes(value: Any) -> bytes:
    """Sorted, 2-space indented UTF-8 JSON with trailing newline matching ``experiment_compiler.core.canonical``."""
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_package_sha256(digest: str) -> str:
    cleaned = digest.strip().lower().removeprefix("sha256:")
    if not _SHA256_HEX.fullmatch(cleaned):
        raise CompilerHandoffError(f"expected 64-char hex SHA-256 digest, got {digest!r}")
    return cleaned


def _write_once(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise CompilerHandoffError(f"refusing symlink target: {path}")
    if path.exists():
        if path.is_file() and path.read_bytes() == data:
            return
        raise CompilerHandoffError(f"refusing to overwrite existing file with different bytes: {path}")
    with path.open("xb") as handle:
        handle.write(data)


def build_dependency_closure(proposal: ProposalDraft) -> dict[str, Any]:
    embedded = [
        {"item": "prospective protocol", "path": "experiment/protocol.md"},
        {"item": "preregistered analysis plan", "path": "experiment/analysis-plan.json"},
        {"item": "engine selection provenance", "path": "experiment/selection.json"},
        {"item": "historical evidence inventory", "path": "experiment/evidence-inventory.json"},
        {"item": "paired pilot workload specification", "path": "experiment/workload.json"},
        {"item": "pilot decision and acceptance rules", "path": "experiment/acceptance.json"},
        {"item": "execution environment contract", "path": "experiment/environment.json"},
        {"item": "assignment and campaign resource budget", "path": "experiment/resource-budget.json"},
        {"item": "sealed independent grader contract", "path": "experiment/grader-contract.json"},
    ]
    return {
        "schemaVersion": 1,
        "experimentId": proposal.recipe_id,
        "runtimeNetworkRequired": False,
        "classifications": {
            "embedded": embedded,
            "external": [],
            "publicImmutableReferences": [
                {
                    "item": "Experiment Compiler #128 Engine proposal handoff governance boundary",
                    "url": "https://github.com/pH34r-pH/experiment-compiler/issues/128",
                }
            ],
            "unavailable": [
                {
                    "item": (
                        "12 fresh paired task fixtures and sealed held-out grader suites (preserving the 6 Phase E3 "
                        "transfer-study reservations untouched)"
                    ),
                    "availability": (
                        "not bundled in zero-attempt Engine draft; requires independent scientific source-owner "
                        "authoring and sealing outside the worker workspace before execution admission"
                    ),
                },
                {
                    "item": "scientific source-owner approval and pinned local model/runtime execution closure",
                    "availability": (
                        "pending source-owner review of hypothesis, protocol, evaluator, data boundary, and budget "
                        "under Experiment Compiler #128"
                    ),
                },
            ],
        },
    }


def build_ro_crate_metadata(proposal: ProposalDraft) -> dict[str, Any]:
    part_paths = [
        "experiment/protocol.md",
        *(archive_path for _, _, archive_path in SOURCE_JSON_MEMBERS),
        "dependency-closure.json",
    ]
    budget = proposal.resource_budget
    file_entities = [
        {
            "@id": archive_path,
            "@type": "File",
            "encodingFormat": "application/json",
        }
        for _, _, archive_path in SOURCE_JSON_MEMBERS
    ] + [
        {
            "@id": "dependency-closure.json",
            "@type": "File",
            "encodingFormat": "application/json",
        }
    ]

    graph: list[dict[str, Any]] = [
        {
            "@id": "ro-crate-metadata.json",
            "@type": "CreativeWork",
            "about": {"@id": "./"},
            "conformsTo": {"@id": "https://w3id.org/ro/crate/1.3"},
        },
        {
            "@id": "./",
            "@type": "Dataset",
            "conformsTo": [{"@id": "https://w3id.org/ro/crate/1.3"}],
            "description": (
                "Prospective zero-attempt Experiment Engine Draft under Experiment Compiler #128. "
                "Contains preregistered protocol, selection provenance, cohort evidence inventory, and sealed grader "
                "contract; no execution attempt or scientific conclusion is claimed."
            ),
            "hasPart": [{"@id": p} for p in part_paths],
            "https://www.w3.org/ns/prov#wasDerivedFrom": [
                {"@id": "experiment/evidence-inventory.json"},
                {"@id": "experiment/selection.json"},
            ],
            "identifier": proposal.recipe_id,
            "license": {"@id": "https://www.apache.org/licenses/LICENSE-2.0"},
            "mainEntity": {"@id": "experiment/protocol.md"},
            "name": proposal.title,
            "variableMeasured": [
                {"@id": "#assignment-wall-cap"},
                {"@id": "#campaign-assignment-wall-cap"},
                {"@id": "#planned-assignments"},
                {"@id": "#observed-wall-unknown"},
                {"@id": "#observed-vram-unknown"},
                {"@id": "#observed-ram-unknown"},
                {"@id": "#observed-energy-unknown"},
            ],
        },
        {
            "@id": "experiment/protocol.md",
            "@type": ["File", "CreativeWork"],
            "creativeWorkStatus": "Draft",
            "encodingFormat": "text/markdown",
            "name": proposal.title,
            "potentialAction": {"@id": "#planned-pilot-run"},
        },
        {
            "@id": "#planned-pilot-run",
            "@type": "CreateAction",
            "actionStatus": "https://schema.org/PotentialActionStatus",
            "name": (
                "Planned paired coding-leaf pilot pending scientific source-owner review and fresh fixture closure"
            ),
            "object": [
                {"@id": "experiment/workload.json"},
                {"@id": "experiment/environment.json"},
                {"@id": "experiment/resource-budget.json"},
                {"@id": "experiment/grader-contract.json"},
                {"@id": "experiment/acceptance.json"},
            ],
        },
        {
            "@id": "#assignment-wall-cap",
            "@type": "PropertyValue",
            "measurementTechnique": "preregistered per-assignment wall-clock ceiling including at most one repair",
            "propertyID": "maximum wall-clock duration per assignment",
            "unitText": "seconds",
            "value": int(budget["max_wall_seconds_per_assignment"]),
            "valueReference": {"@id": "experiment/resource-budget.json"},
        },
        {
            "@id": "#campaign-assignment-wall-cap",
            "@type": "PropertyValue",
            "measurementTechnique": "preregistered total campaign assignment wall-clock ceiling",
            "propertyID": "maximum total assignment wall-clock duration",
            "unitText": "seconds",
            "value": int(budget["max_total_assignment_wall_seconds"]),
            "valueReference": {"@id": "experiment/resource-budget.json"},
        },
        {
            "@id": "#planned-assignments",
            "@type": "PropertyValue",
            "measurementTechnique": "preregistered counterbalanced paired pilot design",
            "propertyID": "planned paired assignment count",
            "unitText": "assignments",
            "value": int(budget["total_assignments"]),
            "valueReference": {"@id": "experiment/workload.json"},
        },
        {
            "@id": "#observed-wall-unknown",
            "@type": "PropertyValue",
            "measurementTechnique": "no execution attempt has been made",
            "propertyID": "observed wall-clock duration",
            "value": "unknown",
        },
        {
            "@id": "#observed-vram-unknown",
            "@type": "PropertyValue",
            "measurementTechnique": "no execution attempt has been made",
            "propertyID": "observed peak accelerator memory",
            "value": "unknown",
        },
        {
            "@id": "#observed-ram-unknown",
            "@type": "PropertyValue",
            "measurementTechnique": "no execution attempt has been made",
            "propertyID": "observed peak host process memory",
            "value": "unknown",
        },
        {
            "@id": "#observed-energy-unknown",
            "@type": "PropertyValue",
            "measurementTechnique": "no execution attempt has been made",
            "propertyID": "observed incremental energy consumption",
            "value": "unknown",
        },
        {
            "@id": "https://www.apache.org/licenses/LICENSE-2.0",
            "@type": "CreativeWork",
            "name": "Apache License 2.0",
        },
        *file_entities,
    ]
    return {
        "@context": ["https://w3id.org/ro/crate/1.3/context"],
        "@graph": graph,
    }


def write_draft_recipe(
    proposal: ProposalDraft,
    output_dir: Path,
    *,
    source_repository: str = DEFAULT_SOURCE_REPOSITORY,
    source_commit: str = DEFAULT_SOURCE_COMMIT,
    family_id: str = DEFAULT_FAMILY_ID,
    family_name: str = DEFAULT_FAMILY_NAME,
) -> Path:
    """Emit the complete 12-file Experiment Compiler #128 Draft recipe directory and return ``experiment.json``."""
    commit = source_commit.strip().lower()
    if not _SHA1_HEX.fullmatch(commit):
        raise CompilerHandoffError(f"source_commit must be a 40-char lowercase hex SHA-1, got {source_commit!r}")
    if not source_repository.strip():
        raise CompilerHandoffError("source_repository must be non-empty")

    raw_members: list[tuple[str, str, bytes]] = [
        ("source/protocol.md", "experiment/protocol.md", proposal.protocol_md.encode("utf-8")),
    ]
    for attr_name, rel_source, archive_path in SOURCE_JSON_MEMBERS:
        raw_members.append((rel_source, archive_path, _ec_json_bytes(getattr(proposal, attr_name))))

    closure_bytes = _ec_json_bytes(build_dependency_closure(proposal))
    ro_crate_bytes = _ec_json_bytes(build_ro_crate_metadata(proposal))
    raw_members.append(("dependency-closure.json", "dependency-closure.json", closure_bytes))
    raw_members.append(("ro-crate-metadata.json", "ro-crate-metadata.json", ro_crate_bytes))

    member_entries: list[dict[str, Any]] = []
    for rel_source, archive_path, payload in sorted(raw_members, key=lambda item: item[1]):
        _write_once(output_dir / rel_source, payload)
        member_entries.append(
            {
                "path": archive_path,
                "sha256": _sha256_hex(payload),
                "size": len(payload),
                "source": rel_source,
            }
        )

    recipe: dict[str, Any] = {
        "buildRecipeVersion": 1,
        "id": proposal.recipe_id,
        "isPartOf": {
            "@id": family_id,
            "@type": "CreativeWork",
            "name": family_name,
        },
        "manifest": {
            "evidence": {
                "origin": "long-haul-experiment-engine",
                "proposalDigest": proposal.proposal_digest,
                "proposalId": proposal.proposal_id,
                "run": "none",
                "status": "prospective-only",
            },
            "packageType": "compiled-experiment",
            "profile": "compiled-experiment-lifecycle-v1",
            "schemaVersion": 2,
            "source": {
                "commit": commit,
                "repository": source_repository,
            },
            "standards": {
                "cwl": "1.2",
                "processRunCrate": "0.6",
                "roCrate": "1.3",
            },
        },
        "members": member_entries,
        "profile": "compiled-experiment-lifecycle-v1",
        "title": proposal.title,
    }
    recipe_path = output_dir / "experiment.json"
    _write_once(recipe_path, _ec_json_bytes(recipe))
    return recipe_path


def _verify_recipe_source_tree(recipe_path: Path) -> None:
    """Fail closed if any source member on disk differs from the pinned ``experiment.json`` inventory."""
    if recipe_path.is_symlink() or not recipe_path.is_file():
        raise CompilerHandoffError(f"missing or irregular recipe file: {recipe_path}")
    try:
        recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CompilerHandoffError(f"invalid recipe JSON: {exc}") from exc
    members = recipe.get("members")
    if not isinstance(members, list) or not members:
        raise CompilerHandoffError("recipe lacks members list")
    root = recipe_path.parent.resolve()
    for item in members:
        if not isinstance(item, dict) or not {"source", "sha256", "size"} <= set(item):
            raise CompilerHandoffError("malformed recipe member entry")
        rel = str(item["source"])
        target = root / rel
        if target.is_symlink() or not target.is_file():
            raise CompilerHandoffError(f"missing or symlinked source member: {rel}")
        if not target.resolve().is_relative_to(root):
            raise CompilerHandoffError(f"source member escapes recipe directory: {rel}")
        data = target.read_bytes()
        if len(data) != item["size"] or _sha256_hex(data) != item["sha256"]:
            raise CompilerHandoffError(f"source integrity mismatch for {rel}: disk bytes differ from recipe")


def _run_experiment_compiler(
    compiler_root: Path,
    args: list[str],
) -> dict[str, Any]:
    resolved_root = compiler_root.resolve()
    pkg_init = resolved_root / "experiment_compiler" / "__init__.py"
    if not pkg_init.is_file():
        raise CompilerHandoffError(f"experiment_compiler not found under {resolved_root}")

    cmd = [sys.executable, "-I", "-c", _EC_BOOTSTRAP, str(resolved_root), "experiment_compiler", *args]
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "unknown compiler failure").strip()
        raise CompilerHandoffError(f"experiment_compiler {' '.join(args[:1])} failed: {detail}")
    try:
        parsed = json.loads(completed.stdout)
    except ValueError as exc:
        raise CompilerHandoffError(f"experiment_compiler emitted invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise CompilerHandoffError("experiment_compiler report must be a JSON object")
    return parsed


def compile_draft(
    recipe_path: Path,
    output_zip: Path,
    *,
    receipt_path: Path | None = None,
    compiler_root: Path = DEFAULT_COMPILER_ROOT,
) -> dict[str, Any]:
    """Compile a Draft recipe directory into a deterministic ZIP via ``experiment_compiler compile``."""
    _verify_recipe_source_tree(recipe_path)
    args = ["compile", str(recipe_path), "--output", str(output_zip)]
    if receipt_path is not None:
        args.extend(["--receipt", str(receipt_path)])
    return _run_experiment_compiler(compiler_root, args)


def verify_draft(
    package_zip: Path,
    *,
    recipe_path: Path | None = None,
    expected_sha256: str | None = None,
    receipt_path: Path | None = None,
    compiler_root: Path = DEFAULT_COMPILER_ROOT,
) -> dict[str, Any]:
    """Verify a compiled Draft ZIP against its source recipe tree and optional retained SHA-256."""
    if recipe_path is not None:
        _verify_recipe_source_tree(recipe_path)
    args = ["verify", str(package_zip)]
    if recipe_path is not None:
        args.extend(["--recipe", str(recipe_path)])
    if expected_sha256 is not None:
        args.extend(["--expected-sha256", normalize_package_sha256(expected_sha256)])
    if receipt_path is not None:
        args.extend(["--receipt", str(receipt_path)])
    return _run_experiment_compiler(compiler_root, args)


def verification_commands(recipe_path: Path, package_zip: Path, package_sha256: str) -> dict[str, str]:
    hex_digest = normalize_package_sha256(package_sha256)
    return {
        "compile": f"python -m experiment_compiler compile {recipe_path} --output {package_zip}",
        "verify": (
            f"python -m experiment_compiler verify {package_zip} "
            f"--recipe {recipe_path} --expected-sha256 {hex_digest}"
        ),
    }


def handoff_proposal(
    proposal: ProposalDraft,
    output_dir: Path,
    *,
    package_zip: Path | None = None,
    compile_and_verify: bool = True,
    compiler_root: Path = DEFAULT_COMPILER_ROOT,
    source_repository: str = DEFAULT_SOURCE_REPOSITORY,
    source_commit: str = DEFAULT_SOURCE_COMMIT,
) -> dict[str, Any]:
    """Emit the EC #128 recipe directory and optionally compile and verify the resulting zero-attempt Draft ZIP."""
    recipe_path = write_draft_recipe(
        proposal,
        output_dir,
        source_repository=source_repository,
        source_commit=source_commit,
    )
    recipe_sha256 = _sha256_hex(recipe_path.read_bytes())

    if not compile_and_verify:
        return {
            "schema": "long-haul-ec128-handoff/v1",
            "proposal_id": proposal.proposal_id,
            "proposal_digest": proposal.proposal_digest,
            "recipe_id": proposal.recipe_id,
            "recipe_dir": str(output_dir),
            "recipe_path": str(recipe_path),
            "recipe_sha256": f"sha256:{recipe_sha256}",
            "compiled": False,
        }

    target_zip = package_zip or output_dir.parent / f"{proposal.recipe_id}.zip"
    if target_zip.resolve().is_relative_to(output_dir.resolve()):
        raise CompilerHandoffError("package_zip must be placed outside the source recipe directory")

    compile_report = compile_draft(recipe_path, target_zip, compiler_root=compiler_root)
    retained_hex = compile_report["packageSha256"]
    verify_report = verify_draft(
        target_zip,
        recipe_path=recipe_path,
        expected_sha256=retained_hex,
        compiler_root=compiler_root,
    )
    return {
        "schema": "long-haul-ec128-handoff/v1",
        "proposal_id": proposal.proposal_id,
        "proposal_digest": proposal.proposal_digest,
        "recipe_id": proposal.recipe_id,
        "recipe_dir": str(output_dir),
        "recipe_path": str(recipe_path),
        "recipe_sha256": f"sha256:{recipe_sha256}",
        "compiled": True,
        "package_path": str(target_zip),
        "package_sha256": retained_hex,
        "compile_report": compile_report,
        "verify_report": verify_report,
        "commands": verification_commands(recipe_path, target_zip, retained_hex),
    }
