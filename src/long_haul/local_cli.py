"""Windows setup inputs and entry points for the local task executor."""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .adapters.local_llama import PROFILES
from .local_presets import PREFERRED, WORKERS, launch, measured, require_worker
from .work.local_context import MODES


def add_commands(parent) -> None:
    local = parent.add_parser("local", help="implement and evaluate a local task on Windows")
    sub = local.add_subparsers(dest="action", required=True)
    costs = sub.add_parser("compare-cost", help="compare direct and supervised implementation costs")
    costs.add_argument("--study", type=Path, required=True)
    usage = sub.add_parser("usage", help="read task or plan usage without launching a worker")
    usage.add_argument("--run", type=Path, required=True)
    usage.add_argument("--input-per-million", help="hypothetical USD per million local input tokens")
    usage.add_argument("--output-per-million", help="hypothetical USD per million local output tokens")
    review = sub.add_parser("prepare", help="inspect a pinned project and prepare an owner-reviewable admission")
    boundaries = review.add_mutually_exclusive_group()
    boundaries.add_argument("--boundary-answers", type=Path,
                            help="add reviewed outputs from a matching boundary worksheet")
    boundaries.add_argument("--suggest-boundaries", type=int, choices=range(1, 9), metavar="N",
                        help="suggest up to N literal inputs per task for review (1-8)")
    choice = review.add_mutually_exclusive_group()
    choice.add_argument("--worker", choices=WORKERS, nargs="?", const=PREFERRED,
                        help="experimental worker (default Ministral when selected)")
    choice.add_argument("--worker-profile", type=Path, help="reviewed focused task comparisons for one worker")
    for name in ("repo", "kit", "admission", "out", "clarifications", "design"):
        review.add_argument("--" + name, type=Path, required=name not in ("clarifications", "design"))
    waiting = sub.add_parser("wait", help="wait for an existing plan job or read its result")
    waiting.add_argument("--out", type=Path, required=True, help="job directory returned by submit")
    waiting.add_argument("--timeout", type=int, help="wait at most this many seconds, zero for status")
    for action, description in (("demo", "implement the bundled counter task"),
                                ("run", "implement a pinned repository task"),
                                ("plan", "execute reviewed Specified Development tasks"),
                                ("submit", "hand off a plan to a background worker"),
                                ("chat", "discuss small edits or direct an admitted plan")):
        command = sub.add_parser(action, help=description)
        command.add_argument("--llama-server", type=Path, required=True)
        command.add_argument("--model", type=Path, required=True, help="GGUF file or first shard")
        target = command.add_mutually_exclusive_group()
        target.add_argument("--profile", choices=PROFILES, help="manual strategy (default resident-mtp2)")
        command.set_defaults(worker=None)
        if action in ("plan", "submit", "chat"):
            target.add_argument("--worker", choices=WORKERS, nargs="?", const=PREFERRED,
                                help="prepared experimental worker (default Ministral when selected)")
        command.add_argument("--devices", help="select CUDA device IDs; defaults to 0 for single-cuda or 0,1 for a pair")
        command.add_argument("--cpu-moe-layers", type=int, choices=range(33), metavar="0-32",
                             help="single-cuda: host-backed expert layers (default 32; 0 keeps experts on GPU)")
        command.add_argument("--draft-depth", type=int, choices=(0, 1, 2),
                             help="single-cuda: speculative MTP depth (default 2; 0 disables MTP)")
        command.add_argument("--kv-cache", choices=("f16", "q8_0"), help="single-cuda: target KV cache type (default f16)")
        command.add_argument("--expert-io", choices=("mmap", "direct"), help="single-cuda: host-backed expert reads (default mmap)")
        command.add_argument("--out", type=Path, help="new output directory")
        modes = (*MODES, "inspect", "guided", "structured", "compute", "targeted") if action == "run" else MODES
        if action in ("demo", "run"):
            command.add_argument("--mode", choices=modes, default="auto")
        if action == "chat":
            command.add_argument("--repo", type=Path, required=True)
            command.add_argument("--check", help="tracked Python checker for small changes")
            command.add_argument("--kit", type=Path)
            command.add_argument("--admission", type=Path)
            command.add_argument("--resume", type=Path, help="prior human escalation directory")
        if action in ("plan", "submit"):
            from .work.local_supervision import POLICIES

            command.add_argument("--review-policy", choices=POLICIES,
                                 help="retry order per blocker with --auto-reviews (default guided)")
            command.add_argument("--auto-reviews", type=int, choices=(1, 2, 3),
                                 help="allow up to N guidance-only continuations with Ministral")
            command.add_argument("--audience", choices=("agent", "human"), default="agent" if action == "submit" else "human")
            command.add_argument("--resume", type=Path, help="prior escalated run directory")
            command.add_argument("--reply", type=Path, help="review reply JSON bound to the escalation")
            command.add_argument("--kit", type=Path, required=True, help="trusted Specified Development checkout")
            command.add_argument("--repo", type=Path, required=True)
            command.add_argument("--admission", type=Path, required=True, help="owner-approved plan or local-project-v1 bindings")
        if action == "run":
            command.add_argument("--repo", type=Path, required=True)
            command.add_argument("--task", type=Path, required=True, help="local task JSON")


@contextmanager
def _project_session(factory, out):
    """One lazy local lease per project run. Replays need no model."""
    with ExitStack() as resources:
        active = None

        @contextmanager
        def session(attempt, deadline):
            nonlocal active
            if active is None:
                runtime = out / "project-runtime.logs"
                runtime.mkdir()
                active = resources.enter_context(factory(runtime, deadline))
            active.deadline = deadline
            yield active

        yield session


def _plan(args, out, session):
    from .work.local_git import LocalGit
    from .work.local_handoff import Reply, load_record
    from .work.local_project import Project, ProjectReply, read_admission
    from .work.local_specified import run_plan

    admission = read_admission(args.admission)
    require_worker(args.worker, admission)
    response = ProjectReply if isinstance(admission, Project) else Reply
    reply = response.model_validate(load_record(args.reply)) if args.reply else None
    with ExitStack() as stack:
        factory = stack.enter_context(_project_session(session, out)) if isinstance(admission, Project) else session
        options = {"kit": args.kit, "session_factory": factory, "audience": args.audience, "resume": args.resume, "reply": reply}
        if args.auto_reviews:
            from .work.local_supervision import supervise

            return supervise(LocalGit(args.repo), admission, out, limit=args.auto_reviews,
                             policy=args.review_policy or "guided", **options)
        return run_plan(LocalGit(args.repo), admission, out, **options)


def _inspect(args, out):
    from .local_job import wait
    from .work.local_git import LocalGit
    from .work.local_review import Preparation, prepare

    if args.action == "prepare":
        options = Preparation(
            args.clarifications, args.design, measured(args.worker) if args.worker else args.worker_profile,
            args.suggest_boundaries, args.boundary_answers,
        )
        report = prepare(LocalGit(args.repo), args.admission, args.kit, out, options)
        print(json.dumps(report, ensure_ascii=True))
        return int(bool(report["findings"]))
    code, job = wait(out, args.timeout)
    print(json.dumps(job, ensure_ascii=True))
    return code


def run(args: argparse.Namespace) -> int:
    if args.action == "compare-cost":
        from .work.local_cost import compare

        try:
            print(json.dumps(compare(args.study), indent=2, default=str))
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            print(f"long-haul local compare-cost: {error}", file=sys.stderr)
            return 2
        return 0
    if args.action == "usage":
        from .work.local_usage import report

        try:
            print(json.dumps(report(args.run, args.input_per_million, args.output_per_million), indent=2))
        except (OSError, ValueError) as error:
            print(f"long-haul local usage: {error}", file=sys.stderr)
            return 2
        return 0
    if os.name != "nt" and args.action != "prepare":
        print("long-haul local currently requires native Windows", file=sys.stderr)
        return 2
    from .adapters.local_llama import local_completion
    from .work.local_executor import LocalTask, demo, run_task
    from .work.local_git import LocalGit

    out = args.out or Path(os.environ["LOCALAPPDATA"]) / "LongHaul" / "runs" / uuid.uuid4().hex
    out = out.resolve()
    try:
        if args.action in ("prepare", "wait"):
            return _inspect(args, out)
        if getattr(args, "review_policy", None) and not args.auto_reviews:
            raise ValueError("--review-policy requires --auto-reviews")
        strategy, devices, options, cpu_mmap = launch(args)
        if args.action == "run":
            task = LocalTask.model_validate_json(args.task.read_bytes())
            git = LocalGit(args.repo)
        out.mkdir(parents=True, exist_ok=False)
        if args.action == "submit":
            from .local_job import submit

            print(json.dumps(submit(args, out), ensure_ascii=True))
            return 0
        if args.action == "demo":
            git, task = demo(out / "demo-source")

        def session(attempt, deadline):
            return local_completion(binary=args.llama_server, model=args.model, strategy=strategy,
                                    devices=devices, out=attempt, deadline=deadline, options=options,
                                    cpu_mmap=cpu_mmap)

        if args.action == "chat":
            from .local_chat import chat

            return chat(args, out, session)
        if args.action == "plan":
            result = _plan(args, out, session)
            if args.auto_reviews:
                from .work.local_supervision import result_folder

                out = result_folder(out, result)
        else:
            result = run_task(git, task, out, mode=args.mode, session_factory=session)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"long-haul local: {error}\nRun directory: {out}", file=sys.stderr)
        return 2
    print(json.dumps(result | {"output": str(out)}, indent=2, ensure_ascii=True))
    return 0 if result["disposition"] == "ACCEPTED" else 1
