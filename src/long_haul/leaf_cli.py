"""Stable CLI for verified coding leaves.

    python -m long_haul.leaf_cli run --repo REPO --task leaf.json --profile offline-fixture --out RUN \
        [--checks checks.json] [--fixture-replies replies.json | --llama-server EXE --model GGUF] ...
    python -m long_haul.leaf_cli verify RUN [--repo REPO] [--checks checks.json] [--expected-base SHA]

Every invocation prints exactly one JSON object on stdout. Exit codes are deterministic:

    0  run: ACCEPTED by sealed grading        verify: every gate passed
    1  run: handed back (REJECTED/INCOMPLETE)  verify: a gate failed (mutated, stale or unrecorded receipt)
    2  invalid input or infrastructure error
    3  run: policy refusal (admission, profile or binding)
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

EXIT_ACCEPTED = 0
EXIT_HANDED_BACK = 1
EXIT_VERIFY_FAILED = 1
EXIT_INVALID = 2
EXIT_REFUSED = 3


def _emit(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, sort_keys=True, ensure_ascii=True) + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="long-haul leaf", description="Verified local coding leaves")
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="run one leaf and write a receipt")
    run.add_argument("--repo", type=Path, required=True)
    run.add_argument("--task", type=Path, required=True, help="strict LocalTask JSON (leaf.json)")
    run.add_argument("--profile", required=True, help="trusted profile id")
    run.add_argument("--out", type=Path, required=True, help="new run directory")
    run.add_argument("--checks", type=Path, help="controller-owned VerificationPlan JSON (public + sealed)")
    run.add_argument("--profiles", type=Path, help="trusted profile registry JSON")
    run.add_argument("--run-id", help="defaults to leaf-<random>")
    run.add_argument("--caller", default="frontier", help="authorized frontier caller receiving hand backs")
    run.add_argument("--family", default="general", help="task family label for telemetry")
    run.add_argument("--mode", choices=("auto", "direct", "deterministic", "rlm"), default="auto")
    run.add_argument("--events", type=Path, help="hash-chained EventStore for coding-leaf-v1 observations")
    run.add_argument("--anchor", type=Path, help="independently retained anchor checkpoint file for --events")
    run.add_argument("--admission-command", nargs=argparse.REMAINDER,
                     help="host admission command (e.g. python policy.py --at {now} admit local_inference); last")
    run.add_argument("--fixture-replies", type=Path, help="offline fixture: JSON list of scripted replies")
    run.add_argument("--llama-server", type=Path, help="local gateway: llama-server executable")
    run.add_argument("--model", type=Path, help="local gateway: GGUF file or first shard")
    run.add_argument("--devices", help="local gateway: CUDA device ids")
    run.add_argument("--appcontainer", action="store_true", help="run checks in the Windows AppContainer runner")
    run.add_argument("--review-worktree", action="store_true", help="create a detached review worktree on acceptance")
    verify = sub.add_parser("verify", help="re-derive and check a run receipt")
    verify.add_argument("run_dir", type=Path)
    verify.add_argument("--repo", type=Path, help="repository holding the candidate commit")
    verify.add_argument("--checks", type=Path, help="current controller-owned VerificationPlan JSON")
    verify.add_argument("--expected-base", help="the caller's current pinned base commit")
    verify.add_argument("--events", type=Path, help="EventStore that must record the receipt")
    verify.add_argument("--anchor", type=Path, help="independently retained anchor checkpoint file")
    return parser


def _plan(path: Path | None, task):
    from .work.leaf_verification import VerificationPlan, plan_from_contract

    if path is None:
        return plan_from_contract(task.contract)
    return VerificationPlan.model_validate_json(path.read_bytes()).bind(task.contract)


def _store(events: Path | None, anchor: Path | None):
    from .events.anchors import FileAnchorSink
    from .events.store import EventStore

    if events is None:
        return None
    return EventStore(events, chain_integrity=True, anchor_sink=FileAnchorSink(anchor) if anchor else None)


def _run(args: argparse.Namespace) -> int:
    from .work.leaf import FixtureGenerator, GatewayGenerator, LeafRequest, LeafRunner
    from .work.leaf_policy import (
        command_admission_hook,
        load_registry,
        offline_fixture_hook,
    )
    from .work.leaf_signals import LeafSignalEmitter
    from .work.leaf_verification import AppContainerCheckRunner, SubprocessCheckRunner
    from .work.local_executor import LocalTask
    from .work.local_git import LocalGit

    task = LocalTask.model_validate_json(args.task.read_bytes())
    plan = _plan(args.checks, task)
    registry = load_registry(args.profiles)
    if args.fixture_replies is not None:
        if args.llama_server or args.model:
            raise ValueError("choose either --fixture-replies or --llama-server/--model")
        replies = json.loads(args.fixture_replies.read_bytes())
        if not isinstance(replies, list):
            raise ValueError("fixture replies must be a JSON list")
        generator: Any = FixtureGenerator(replies)
    elif args.llama_server and args.model:
        generator = GatewayGenerator(llama_server=args.llama_server, model=args.model, devices=args.devices)
    else:
        raise ValueError("a generator is required: --fixture-replies or --llama-server and --model")
    if args.admission_command:
        hook = command_admission_hook(list(args.admission_command))
    elif generator.backend == "offline-fixture":
        hook = offline_fixture_hook
    else:
        hook = None  # live inference without a host policy is refused
    store = _store(args.events, args.anchor)
    # Fail closed for live generation: candidate verification MUST run in AppContainer.
    # SubprocessCheckRunner is permitted ONLY for offline fixture runs.
    if generator.backend == "offline-fixture" and not args.appcontainer:
        check_runner: Any = SubprocessCheckRunner()
    else:
        check_runner = AppContainerCheckRunner()
    runner = LeafRunner(LocalGit(args.repo), registry=registry, admission_hook=hook, generator=generator,
                        check_runner=check_runner,
                        emitter=LeafSignalEmitter(store) if store is not None else None)
    request = LeafRequest(run_id=args.run_id or "leaf-" + uuid.uuid4().hex[:12], task=task, plan=plan,
                          profile_id=args.profile, caller=args.caller, task_family=args.family, mode=args.mode,
                          review_worktree=args.review_worktree)
    receipt = runner.run(request, args.out)
    _emit({"command": "run", "output": str(args.out.resolve()), "receipt": receipt.model_dump(mode="json")})
    if receipt.terminal == "accepted":
        return EXIT_ACCEPTED
    return EXIT_REFUSED if receipt.escalation_reason == "policy_refusal" else EXIT_HANDED_BACK


def _verify(args: argparse.Namespace) -> int:
    from .events.anchors import FileAnchorSink
    from .work.leaf import verify_run
    from .work.local_executor import LocalTask
    from .work.local_git import LocalGit

    plan = None
    if args.checks is not None:
        plan = _plan(args.checks, LocalTask.model_validate_json((args.run_dir / "task.json").read_bytes()))
    anchor = FileAnchorSink(args.anchor).latest() if args.anchor else None
    store = _store(args.events, args.anchor)
    result = verify_run(args.run_dir, git=LocalGit(args.repo) if args.repo else None, plan=plan,
                        expected_base=args.expected_base, store=store, anchor=anchor)
    _emit({"command": "verify", **result.as_dict()})
    return EXIT_ACCEPTED if result.ok else EXIT_VERIFY_FAILED


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args) if args.action == "run" else _verify(args)
    except (OSError, ValueError, RuntimeError) as error:
        _emit({"command": args.action, "error": type(error).__name__, "detail": str(error)[:2000]})
        return EXIT_INVALID


if __name__ == "__main__":
    raise SystemExit(main())
