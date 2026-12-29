"""Opt-in local experiments. Measurements confer no scheduler qualification."""

from .adapters.local_llama import SingleCudaOptions
from .local_launch import PREFERRED, WORKERS, worker_launch, worker_strategy
from .work.local_worker import WorkerProfile

__all__ = ["PREFERRED", "WORKERS", "launch", "measured", "require_worker", "worker_launch"]


def measured(name: str) -> WorkerProfile:
    """Return a fresh observation so a caller cannot mutate the next admission."""
    if name == "kolibri":
        return WorkerProfile(
            artifact_key="artifact-v2:3b658bf04ef1257122a147fbad10a50d78971fc5148cde752c08d4bcfb423c88",
            build_id="c0a2dd506b672e7b",
            profile_id=worker_strategy(name),
            evidence="long-haul-project-05/scores.csv kolibri CPU mmap no repack, batch 64",
            planned=9,
            body=9,
            function=8,
        )
    if name == "ministral":
        return WorkerProfile(
            artifact_key="artifact-v2:476ac19c29daa8f7eddeaaef385f25a4ab496bb0058d474b994c4e11072074b0",
            build_id="7e3ed4f7576e6cb8",
            profile_id=worker_strategy(name),
            evidence="long-haul-project-05/scores.csv mini body and ministral-fix function CUDA 1 q8_0 no MTP",
            planned=9,
            body=8,
            function=9,
        )
    raise ValueError("unknown experimental worker")


def require_worker(name, admission):
    design = getattr(admission, "design", None)
    if name and (design is None or design.worker != measured(name)):
        raise ValueError("use an admission prepared with the same experimental worker")


def launch(args):
    """Keep existing manual launches independent from experimental settings."""
    if getattr(args, "auto_reviews", None):
        if args.profile or args.worker not in (None, PREFERRED):
            raise ValueError("automatic review uses the Ministral preset")
        args.worker = PREFERRED
    options = SingleCudaOptions(
        args.cpu_moe_layers, args.draft_depth, args.kv_cache, args.expert_io
    )
    if not args.worker:
        return args.profile or "resident-mtp2", args.devices, options, False
    if options != SingleCudaOptions():
        raise ValueError("experimental worker settings conflict with manual launch overrides")
    return worker_launch(args.worker, args.devices)
