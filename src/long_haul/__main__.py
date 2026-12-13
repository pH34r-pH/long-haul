import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from .registry import load_vessel


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")

    show = sub.add_parser("show")
    show.add_argument("manifest")

    discover = sub.add_parser("discover")
    discover.add_argument("--vessel-id", required=True)
    discover.add_argument("--name")
    discover.add_argument("--class-name", default="station", choices=["station", "ship", "light_craft"])
    discover.add_argument("--resource-prefix")
    discover.add_argument("--output")

    _add_benchmark_commands(sub)
    _add_extension_commands(sub)
    return parser


def _add_benchmark_commands(sub) -> None:
    reference = sub.add_parser("validate-reference")
    reference.add_argument("--binary", required=True)
    reference.add_argument("--model", required=True)
    reference.add_argument("--output", default="reference-run")
    reference.add_argument("--timeout", type=float, default=900)
    reference.add_argument("--vessel-id")
    reference.add_argument("--vessel-name")
    reference.add_argument("--resource-prefix")

    benchmark = sub.add_parser("benchmark-matrix")
    benchmark.add_argument("--binary", required=True)
    benchmark.add_argument("--model", required=True)
    benchmark.add_argument("--manifest", required=True)
    benchmark.add_argument("--output", default="benchmark-matrix")
    benchmark.add_argument("--timeout", type=float, default=900)

    replay = sub.add_parser("benchmark-scheduler")
    replay.add_argument("--vessel", required=True)
    replay.add_argument("--matrix-report", required=True)
    replay.add_argument("--benchmarks", required=True)
    replay.add_argument("--workload")
    replay.add_argument("--runtime", type=Path, action="append", default=[], help="current RuntimeIdentity JSON file")
    replay.add_argument("--workload-spec", type=Path, help="exact Workload JSON file")
    replay.add_argument("--evidence-not-before", type=datetime.fromisoformat)
    replay.add_argument("--as-of", type=datetime.fromisoformat, help="timezone-aware replay time")

    trajectory = sub.add_parser("replay-trajectory", help="replay progress over a verified retained attempt")
    trajectory.add_argument("result", type=Path)
    trajectory.add_argument("trace", type=Path)
    trajectory.add_argument("--expected-result-fingerprint", required=True)
    trajectory.add_argument("--max-bytes", type=int, required=True)
    trajectory.add_argument("--progress-policy", type=Path)

    native = sub.add_parser("import-llama-bench")
    native.add_argument("--manifest", required=True)
    native.add_argument("--profile-id", required=True)
    native.add_argument("--raw", required=True)
    native.add_argument("--output", required=True)


def _add_extension_commands(sub) -> None:
    from .experiments.campaign_cli import add_commands as add_campaign_commands
    from .experiments.testbed import add_commands as add_testbed_commands
    from .local_cli import add_commands
    from .provider.cli import add_commands as add_provider_commands

    add_commands(sub)
    add_campaign_commands(sub)
    add_testbed_commands(sub)
    add_provider_commands(sub)


def _show(args) -> None:
    print(load_vessel(args.manifest).model_dump_json(indent=2))


def _testbed(args) -> None:
    from .experiments.testbed import run

    run(args)


def _inventory(args):
    name = getattr(args, "name", None) or args.vessel_id
    class_name = getattr(args, "class_name", "station")
    if os.name == "nt":
        from .discovery.windows import GenericWindowsDiscovery

        return GenericWindowsDiscovery(
            args.vessel_id,
            name,
            class_name,
            resource_prefix=args.resource_prefix,
        ).discover()
    else:
        from .discovery.linux import GenericLinuxDiscovery

        return GenericLinuxDiscovery(args.vessel_id, name, class_name).discover()


def _discover(args) -> None:
    vessel = _inventory(args)
    rendered = vessel.model_dump_json(indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n")
    print(rendered)


def _reference(args) -> None:
    from .reference import run

    result = run(
        args.binary,
        args.model,
        args.output,
        args.timeout,
        vessel_id=args.vessel_id,
        vessel_name=args.vessel_name,
        resource_prefix=args.resource_prefix,
    )
    print(result.model_dump_json(indent=2))


def _benchmark(args) -> None:
    from .benchmark_matrix import run

    print(json.dumps(run(args.binary, args.model, args.manifest, args.output, args.timeout), indent=2))


def _replay(args) -> None:
    from .benchmark_scheduler import run
    from .benchmarks import Workload
    from .runtime import RuntimeIdentity

    spec = Workload.model_validate_json(args.workload_spec.read_bytes()) if args.workload_spec else None
    runtimes = tuple(RuntimeIdentity.model_validate_json(path.read_bytes()) for path in args.runtime)
    if args.workload and spec and spec.name != args.workload:
        raise SystemExit("benchmark-scheduler: conflicting workload names")
    result = run(args.vessel, args.matrix_report, args.benchmarks, workload=spec.name if spec else args.workload,
                 current_runtimes=runtimes, workload_spec=spec, evidence_not_before=args.evidence_not_before,
                 now=args.as_of)
    print(json.dumps(result, indent=2))


def _native(args) -> None:
    from .llama_bench_import import import_profile

    result = import_profile(args.manifest, args.profile_id, args.raw, args.output)
    print(json.dumps(result, indent=2))


def _replay_trajectory(args) -> None:
    from .work.trace_replay import replay_trajectory_files

    try:
        report = replay_trajectory_files(
            args.result, args.trace, expected_result_fingerprint=args.expected_result_fingerprint,
            max_bytes=args.max_bytes, policy=args.progress_policy,
        )
    except (OSError, ValueError) as exc:
        raise SystemExit(f"trajectory replay: {exc}") from None
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    if args.command in {"campaign", "calibrate", "estimate-transfers", "review-campaign"}:
        from .experiments.campaign_cli import run as run_experiment

        try:
            result = run_experiment(args, _inventory)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            parser.error(str(error))
        print(json.dumps(result, indent=2, allow_nan=False))
        if result.get("failures") or result.get("status") == "partial":
            raise SystemExit(1)
        return
    if args.command == "local":
        from .local_cli import run

        raise SystemExit(run(args))
    if args.command == "provider":
        from .provider.cli import run as run_provider

        raise SystemExit(run_provider(args))
    handlers = {
        "show": _show,
        "testbed": _testbed,
        "discover": _discover,
        "validate-reference": _reference,
        "benchmark-matrix": _benchmark,
        "benchmark-scheduler": _replay,
        "replay-trajectory": _replay_trajectory,
        "import-llama-bench": _native,
    }
    handler = handlers.get(args.command)
    if handler is None:
        parser.error("a command is required")
    handler(args)


if __name__ == "__main__":
    main()
