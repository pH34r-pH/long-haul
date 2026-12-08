"""Windows setup inputs and entry points for the local task executor."""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path


def add_commands(parent) -> None:
    local = parent.add_parser("local", help="implement and evaluate a local task on Windows")
    sub = local.add_subparsers(dest="action", required=True)
    for action, description in (("demo", "implement the bundled counter task"),
                                ("run", "implement a pinned repository task")):
        command = sub.add_parser(action, help=description)
        command.add_argument("--llama-server", type=Path, required=True)
        command.add_argument("--model", type=Path, required=True, help="GGUF file or first shard")
        command.add_argument("--profile", choices=("resident-mtp2", "partial-mmap-mtp2", "cpu"), default="resident-mtp2")
        command.add_argument("--devices", help="comma-separated CUDA device IDs; defaults to 0,1 on CUDA profiles")
        command.add_argument("--out", type=Path, help="new output directory")
        command.add_argument("--mode", choices=("auto", "direct", "deterministic", "rlm"), default="auto")
        if action == "run":
            command.add_argument("--repo", type=Path, required=True)
            command.add_argument("--task", type=Path, required=True, help="local task JSON")


def run(args: argparse.Namespace) -> int:
    if os.name != "nt":
        print("long-haul local currently requires native Windows", file=sys.stderr)
        return 2
    from .adapters.local_llama import local_completion
    from .work.local_executor import LocalTask, demo, run_task
    from .work.local_git import LocalGit

    out = args.out or Path(os.environ["LOCALAPPDATA"]) / "LongHaul" / "runs" / uuid.uuid4().hex
    out = out.resolve()
    try:
        if args.action == "run":
            task = LocalTask.model_validate_json(args.task.read_bytes())
            git = LocalGit(args.repo)
        out.mkdir(parents=True, exist_ok=False)
        if args.action == "demo":
            git, task = demo(out / "demo-source")

        def session(attempt, deadline):
            return local_completion(binary=args.llama_server, model=args.model, strategy=args.profile,
                                    devices=args.devices, out=attempt, deadline=deadline)

        result = run_task(git, task, out, mode=args.mode, session_factory=session)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"long-haul local: {error}\nRun directory: {out}", file=sys.stderr)
        return 2
    print(json.dumps(result | {"output": str(out)}, indent=2, ensure_ascii=True))
    return 0 if result["disposition"] == "ACCEPTED" else 1
