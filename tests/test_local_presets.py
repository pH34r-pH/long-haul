"""Explicit, measured experimental workers for prepared projects."""

import argparse
from types import SimpleNamespace

import pytest

from long_haul import local_cli, local_job
from long_haul.adapters.local_llama import _server_config
from long_haul.local_presets import launch, measured, require_worker


def parse(*parts):
    parser = argparse.ArgumentParser()
    local_cli.add_commands(parser.add_subparsers(required=True))
    return parser.parse_args(["local", *parts])


def command(worker, *extra):
    return parse(
        "plan",
        "--worker",
        worker,
        "--model",
        "model",
        "--llama-server",
        "server",
        "--repo",
        "src",
        "--kit",
        "kit",
        "--admission",
        "plan.json",
        *extra,
    )


@pytest.mark.parametrize("key,shape", [("kolibri", "body"), ("ministral", "function")])
def test_pinned_worker_and_launch(key, shape):
    profile = measured(key)
    assert profile.output == shape and not profile.staged
    args = command(key)
    require_worker(key, SimpleNamespace(design=SimpleNamespace(worker=profile)))
    strategy, devices, options, cpu_mmap = launch(args)
    assert strategy == profile.profile_id
    argv, resources, _ = _server_config(
        "server", "model", 12000, strategy, devices, options, cpu_mmap=cpu_mmap
    )
    if key == "kolibri":
        assert not resources and "--no-repack" in argv
        assert argv[-6:] == ["--load-mode", "mmap", "-b", "64", "-ub", "64"]
    else:
        assert resources == ["0"] and "--no-repack" not in argv
        assert "q8_0" in argv and "-ncmoe" not in argv and "draft-mtp" not in argv
    with pytest.raises(ValueError, match="admission"):
        require_worker(key, None)
    with pytest.raises(ValueError, match="admission"):
        require_worker(
            key,
            SimpleNamespace(
                design=SimpleNamespace(worker=profile.model_copy(update={"body": 0}))
            ),
        )


def test_conflicts_and_legacy_defaults():
    with pytest.raises(SystemExit):
        command("kolibri", "--profile", "cpu")
    with pytest.raises(SystemExit):
        parse(
            "prepare",
            "--worker",
            "kolibri",
            "--worker-profile",
            "x",
            "--repo",
            "s",
            "--kit",
            "k",
            "--admission",
            "a",
            "--out",
            "o",
        )
    for key, flag in [("kolibri", "--devices"), ("ministral", "--draft-depth")]:
        with pytest.raises(ValueError):
            launch(command(key, flag, "1"))
    assert launch(command("ministral", "--devices", "1"))[1] == "1"
    legacy = parse("demo", "--model", "m", "--llama-server", "l")
    assert launch(legacy)[0] == "resident-mtp2"
    assert "--no-repack" not in _server_config("s", "m", 12000, "cpu", None)[0]
    with pytest.raises(ValueError):
        _server_config("s", "m", 12000, "single-cuda", None, cpu_mmap=True)


def test_submit_forwards_selector_without_an_implicit_strategy(tmp_path):
    args = command("kolibri")
    args.admission = tmp_path / "admitted.json"
    args.admission.write_text("{}")
    child = parse(*local_job._arguments(args, tmp_path)[1:])
    assert child.worker == "kolibri" and launch(child) == launch(args)
