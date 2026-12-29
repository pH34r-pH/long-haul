"""Launch settings shared by Home and local jobs, independent of project admission."""

from .adapters.local_llama import SingleCudaOptions

PREFERRED = "ministral"
WORKERS = (PREFERRED, "kolibri")


def worker_strategy(name: str) -> str:
    if name == "kolibri":
        return "cpu"
    if name == "ministral":
        return "single-cuda"
    raise ValueError("unknown experimental worker")


def worker_launch(name: str, devices: str | None):
    """Share launch flags between admitted work and direct provider conversations."""
    strategy = worker_strategy(name)
    if strategy == "cpu" and devices is not None:
        raise ValueError(
            "experimental worker settings conflict with manual launch overrides"
        )
    if strategy == "cpu":
        return strategy, None, SingleCudaOptions(), True
    return (
        strategy,
        devices,
        SingleCudaOptions(cpu_moe_layers=0, draft_depth=0, kv_cache="q8_0"),
        False,
    )
