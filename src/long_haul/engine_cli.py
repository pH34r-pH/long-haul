"""Experiment Engine CLI: ``python -m long_haul.engine_cli import-history|metrics|detect|propose|handoff``."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .events.anchors import FileAnchorSink
from .events.integrity import ReplayError
from .events.store import EventStore
from .experiments.bottlenecks import DEFAULT_THRESHOLDS, detect_bottlenecks
from .experiments.compiler_handoff import (
    DEFAULT_COMPILER_ROOT,
    DEFAULT_SOURCE_COMMIT,
    DEFAULT_SOURCE_REPOSITORY,
    CompilerHandoffError,
    handoff_proposal,
)
from .experiments.leaf_history import import_history
from .experiments.leaf_metrics import reduce_leaf_metrics
from .experiments.proposals import select_proposal, synthesize_proposals


def _open_store(store_path: Path, anchor_path: Path | None) -> EventStore:
    sink = FileAnchorSink(anchor_path) if anchor_path is not None else None
    return EventStore(store_path, anchor_sink=sink)


def _write_json_output(data: Any, output: Path | None) -> None:
    rendered = json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8", newline="\n")
    sys.stdout.write(rendered)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m long_haul.engine_cli",
        description="Long Haul Experiment Engine telemetry, bottleneck detection, proposal synthesis, and EC #128 handoff.",
    )
    sub = parser.add_subparsers(dest="engine_command", required=True)

    imp = sub.add_parser("import-history", help="import retained Phase E and optional Anchorage receipts")
    imp.add_argument("--store", required=True, type=Path, help="hash-chained EventStore JSONL path")
    imp.add_argument("--anchor", type=Path, help="optional FileAnchorSink checkpoint JSON path")
    imp.add_argument("--phase-e", required=True, type=Path, help="Phase E directory containing E1/E2/E2.1 receipts")
    imp.add_argument("--anchorage", type=Path, help="optional Anchorage Qwen4 placement matrix directory")
    imp.add_argument("--output", type=Path, help="optional path to write JSON import receipt")

    met = sub.add_parser("metrics", help="rebuild stratified cohort metrics from an anchored EventStore prefix")
    met.add_argument("--store", required=True, type=Path, help="hash-chained EventStore JSONL path")
    met.add_argument("--anchor", type=Path, help="optional FileAnchorSink checkpoint JSON path")
    met.add_argument("--output", type=Path, help="optional path to write JSON metrics report")

    det = sub.add_parser("detect", help="run versioned Astra 6.3 bottleneck rules and rank findings")
    det.add_argument("--store", required=True, type=Path, help="hash-chained EventStore JSONL path")
    det.add_argument("--anchor", type=Path, help="optional FileAnchorSink checkpoint JSON path")
    det.add_argument("--output", type=Path, help="optional path to write JSON bottleneck report")

    prop = sub.add_parser("propose", help="synthesize deterministic preregistered protocol drafts")
    prop.add_argument("--store", required=True, type=Path, help="hash-chained EventStore JSONL path")
    prop.add_argument("--anchor", type=Path, help="optional FileAnchorSink checkpoint JSON path")
    prop.add_argument("--recipe-id", help="optional EC recipe slug filter (e.g. leaf-boundary-feedback-v1)")
    prop.add_argument("--finding-id", help="optional finding_id filter")
    prop.add_argument("--output", type=Path, help="optional path to write JSON proposal(s)")

    hand = sub.add_parser("handoff", help="emit an EC #128 Draft recipe directory and compile/verify with EC")
    hand.add_argument("--store", required=True, type=Path, help="hash-chained EventStore JSONL path")
    hand.add_argument("--anchor", type=Path, help="optional FileAnchorSink checkpoint JSON path")
    hand.add_argument(
        "--recipe-id",
        default="leaf-boundary-feedback-v1",
        help="EC recipe slug to emit (default: leaf-boundary-feedback-v1)",
    )
    hand.add_argument("--finding-id", help="optional finding_id override instead of --recipe-id")
    hand.add_argument("--recipe-dir", required=True, type=Path, help="target directory for EC recipe closure")
    hand.add_argument("--package", type=Path, help="target ZIP path (defaults to <recipe-dir>/../<recipe-id>.zip)")
    hand.add_argument(
        "--compiler-root",
        type=Path,
        default=DEFAULT_COMPILER_ROOT,
        help="path to experiment-compiler repository root",
    )
    hand.add_argument("--source-repository", default=DEFAULT_SOURCE_REPOSITORY)
    hand.add_argument("--source-commit", default=DEFAULT_SOURCE_COMMIT)
    hand.add_argument("--no-compile", action="store_true", help="emit recipe files without invoking experiment_compiler")
    hand.add_argument("--output", type=Path, help="optional path to write JSON handoff receipt")

    return parser


def run_cli(args: argparse.Namespace) -> dict[str, Any]:
    store = _open_store(args.store, getattr(args, "anchor", None))
    cmd = args.engine_command

    if cmd == "import-history":
        report = import_history(store, args.phase_e, args.anchorage)
        cp = store.checkpoint()
        return {
            **report.as_dict(),
            "checkpoint": (
                None
                if cp is None
                else {
                    "log_id": cp.log_id,
                    "seq": cp.seq,
                    "head_hash": cp.head_hash,
                    "event_count": cp.event_count,
                }
            ),
        }

    if cmd == "metrics":
        return reduce_leaf_metrics(store)

    if cmd == "detect":
        return detect_bottlenecks(store, thresholds=DEFAULT_THRESHOLDS)

    if cmd == "propose":
        drafts = synthesize_proposals(store, thresholds=DEFAULT_THRESHOLDS)
        if args.recipe_id is not None or args.finding_id is not None:
            chosen = select_proposal(
                drafts,
                recipe_id=args.recipe_id,
                finding_id=args.finding_id,
            )
            return chosen.to_dict()
        return {
            "schema": "long-haul-experiment-proposals/v1",
            "count": len(drafts),
            "proposals": [d.to_dict() for d in drafts],
        }

    if cmd == "handoff":
        drafts = synthesize_proposals(store, thresholds=DEFAULT_THRESHOLDS)
        chosen = (
            select_proposal(drafts, finding_id=args.finding_id)
            if args.finding_id is not None
            else select_proposal(drafts, recipe_id=args.recipe_id)
        )
        return handoff_proposal(
            chosen,
            args.recipe_dir,
            package_zip=args.package,
            compile_and_verify=not args.no_compile,
            compiler_root=args.compiler_root,
            source_repository=args.source_repository,
            source_commit=args.source_commit,
        )

    raise ValueError(f"unsupported command: {cmd!r}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run_cli(args)
        _write_json_output(result, getattr(args, "output", None))
        return 0
    except (CompilerHandoffError, ReplayError, ValueError, OSError) as exc:
        print(f"engine_cli: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
