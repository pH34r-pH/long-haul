"""Local experiment entry points. No device, provider, agent or network access."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from ..benchmarks import BenchmarkObservation, BenchmarkStore
from ..models import canonical_json
from ..provider.config import HarnessProfile
from .claim_view import evidence_demo, profile_evidence
from .crew_study import crew_decisions, crew_protocol, harness_projection, score_crew
from .transfer_study import TransferStudy, demo_transfer, plan_transfer, score_transfer

_LIMIT = 8 * 1024 * 1024
_TRANSFER = {"transfer-study.json", "observations.jsonl", "transfer-choices.json", "transfer-outcomes.json"}
_CREW = {"crew-protocol.json", "crew-choices.json", "crew-labels.json", "crew-outcomes.json"}


def _bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a regular experiment file: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError(f"experiment file exceeds 8 MiB: {path.name}")
    return data


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(_bytes(path)).hexdigest()


def _write(root, name, value):
    data = (canonical_json(value) + "\n").encode()
    if len(data) > _LIMIT:
        raise ValueError(f"experiment file exceeds 8 MiB: {name}")
    with (root / name).open("xb") as stream:
        stream.write(data)


def _finish(root, kind, report):
    report.update(schema="long-haul-testbed-report/v1", promotion="none", live_model_calls=0)
    _write(root, "report.json", report)
    files = _TRANSFER | {"report.json"} | (_CREW if kind == "demo" else set())
    manifest = {"schema": "long-haul-testbed-manifest/v1", "kind": kind,
                "files": {name: _digest(root / name) for name in sorted(files)}}
    _write(root, "manifest.json", manifest)
    return {"manifest_digest": _digest(root / "manifest.json"), "kind": kind,
            "provenance": report["transfer"]["provenance"], "promotion": "none", "live_model_calls": 0}


def _rotate(root, study, store):
    _write(root, "transfer-study.json", study.model_dump(mode="json"))
    choices = plan_transfer(study, store)
    _write(root, "transfer-choices.json", choices)
    report, outcomes = score_transfer(study, store, choices)
    _write(root, "transfer-outcomes.json", outcomes)
    return report


def run_demo(root: Path) -> dict:
    """Use a new directory. Write each experiment's choices before evaluating them."""
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    protocol, labels = crew_protocol()
    _write(root, "crew-protocol.json", protocol)
    choices = crew_decisions(protocol)
    _write(root, "crew-choices.json", choices)
    _write(root, "crew-labels.json", labels)
    crew, outcomes = score_crew(protocol, choices, labels)
    _write(root, "crew-outcomes.json", outcomes)
    store = BenchmarkStore(root / "observations.jsonl")
    transfer = _rotate(root, demo_transfer(store), store)
    return _finish(root, "demo", {"crew": crew, "transfer": transfer, "claim_projection": evidence_demo()})


def _unique_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key in experiment input")
    return fields


def _document(path):
    return json.loads(_bytes(path), object_pairs_hook=_unique_object)


def _observation(value):
    # The historical reader can coerce true to 1 TPS. Check the original
    # types as well as finiteness after conversion to a floating-point rate.
    row = BenchmarkObservation.model_validate(value)
    for field in ("decode_tps", "prefill_tps"):
        rate = getattr(row, field)
        if rate is not None and (type(value[field]) not in (int, float) or not math.isfinite(rate)):
            raise ValueError(f"{field} must be a finite JSON number or null")
    return row


def _selected(study, history):
    ids = {key for group in study.groups for pair in group.pairs for key in (pair.calibration_id, pair.evaluation_id)}
    rows = {}
    for line in _bytes(history).decode("utf-8-sig").split("\n"):
        if not line.strip():
            continue
        value = json.loads(line, object_pairs_hook=_unique_object)
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            raise TypeError("benchmark records require explicit IDs")
        key = value["id"]
        if key not in ids:
            continue
        if key in rows or "timestamp" not in value or "schema_version" not in value:
            raise ValueError("ambiguous or unversioned benchmark input")
        rows[key] = _observation(value)
    if rows.keys() != ids:
        raise ValueError("all assigned observations, including failed attempts, must be present")
    return rows


def run_transfer(root: Path, design: Path, history: Path) -> dict:
    """Analyze selected rows from a caller-approved study and BenchmarkStore."""
    study = TransferStudy.model_validate(_document(design))
    rows = _selected(study, history)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    store = BenchmarkStore(root / "observations.jsonl")
    for key in sorted(rows):
        store.append(rows[key])
    transfer = _rotate(root, study, store)
    return _finish(root, "transfer", {"transfer": transfer})


def verify(root: Path, expected_manifest: str) -> dict:
    """Verify exact artifacts, then recompute the entire offline report in isolation."""
    path = root / "manifest.json"
    if root.is_symlink() or _digest(path) != expected_manifest:
        raise ValueError("manifest does not match the independent digest")
    manifest = _document(path)
    kind = manifest["kind"]
    if manifest["schema"] != "long-haul-testbed-manifest/v1" or kind not in {"demo", "transfer"}:
        raise ValueError("unsupported experiment manifest")
    required = _TRANSFER | {"report.json"} | (_CREW if kind == "demo" else set())
    if set(manifest["files"]) != required or {p.name for p in root.iterdir()} != required | {"manifest.json"}:
        raise ValueError("incomplete or unexpected experiment artifact set")
    for name in sorted(required):
        if _digest(root / name) != manifest["files"][name]:
            raise ValueError(f"artifact differs from manifest: {name}")
    with TemporaryDirectory() as directory:
        target = Path(directory) / "replay"
        receipt = (run_demo(target) if kind == "demo"
                   else run_transfer(target, root / "transfer-study.json", root / "observations.jsonl"))
        if receipt["manifest_digest"] != expected_manifest:
            raise ValueError("recomputed experiment differs from retained manifest")
        return receipt


def add_commands(subparsers):
    parser = subparsers.add_parser("testbed", help="offline model-use, harness and throughput comparisons")
    commands = parser.add_subparsers(dest="study_command", required=True)
    demo = commands.add_parser("run", help="run the fixed synthetic experiment")
    demo.add_argument("output", type=Path)
    transfer = commands.add_parser("transfer", help="rotate held-out vessels in an approved benchmark cohort")
    transfer.add_argument("design", type=Path)
    transfer.add_argument("history", type=Path)
    transfer.add_argument("output", type=Path)
    harness = commands.add_parser("shape", help="compare local request sizes without calling a model")
    harness.add_argument("request", type=Path)
    harness.add_argument("profile", type=Path)
    profile = commands.add_parser("profile-evidence", help="compare prefix and incremental claim replay locally")
    profile.add_argument("--rounds", type=int, default=50)
    replay = commands.add_parser("verify", help="check a retained digest and recompute its report")
    replay.add_argument("directory", type=Path)
    replay.add_argument("--expected-manifest", required=True)


def run(args):
    try:
        if args.study_command == "run":
            result = run_demo(args.output)
        elif args.study_command == "transfer":
            result = run_transfer(args.output, args.design, args.history)
        elif args.study_command == "profile-evidence":
            result = profile_evidence(args.rounds)
        elif args.study_command == "shape":
            request = _document(args.request)
            if not isinstance(request, dict):
                raise ValueError("expected a JSON request object")
            profile = HarnessProfile.model_validate(_document(args.profile))
            result = {"full": harness_projection(request, None), "focused": harness_projection(request, profile)}
        else:
            result = verify(args.directory, args.expected_manifest)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"testbed: {exc}") from None
    print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
