"""Waitable Windows plan jobs. A detached process owns one fresh run directory."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from .work.local_handoff import digest, load_record


def _publish(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=True), encoding="utf8")
    tmp.replace(path)


def _arguments(args, folder):
    command = ["local", "plan", "--out", str(folder / "run")]
    for key in (
        "repo",
        "kit",
        "llama_server",
        "model",
        "profile",
        "worker",
        "devices",
        "cpu_moe_layers",
        "draft_depth",
        "kv_cache",
        "expert_io",
        "auto_reviews",
        "audience",
        "resume",
    ):
        value = getattr(args, key)
        if value is not None:
            command.extend(["--" + key.replace("_", "-"), str(value)])
    if getattr(args, "review_policy", None):
        command.extend(["--review-policy", args.review_policy])
    for key in ("admission", "reply"):
        path = getattr(args, key)
        if path:
            frozen = folder / f"{key}.json"
            frozen.write_bytes(path.read_bytes())
            command.extend(["--" + key, str(frozen)])
    return command


def _created(handle):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(wintypes.HANDLE(handle), *(ctypes.byref(t) for t in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def submit(args, folder):
    identity = uuid.uuid4().hex
    command = [sys.executable, "-P", "-m", "long_haul.local_job", str(folder), identity, *_arguments(args, folder)]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    with (folder / "worker.log").open("xb") as log:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    job = {"job_id": identity, "pid": process.pid, "output": str(folder), "state": "SUBMITTED"}
    job["created"] = _created(int(process._handle))
    if args.auto_reviews:
        job["auto_reviews"] = args.auto_reviews
    _publish(folder / "job.json", job)
    return job


def _wait_for_pid(pid, created, timeout):
    import _winapi

    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 0x1000, False, pid)  # limited query access
    except OSError as exc:
        if exc.winerror == 87:  # Process already exited.
            return True
        raise
    try:
        if _created(handle) != created:
            return True
        ms = _winapi.INFINITE if timeout is None else 1000 * timeout
        return _winapi.WaitForSingleObject(handle, ms) == _winapi.WAIT_OBJECT_0
    finally:
        _winapi.CloseHandle(handle)


def _running(folder, job):
    # A concurrent write may leave the optional progress snapshot unreadable.
    state = {**job, "state": "RUNNING"}
    try:
        run = folder / "run"
        if job.get("auto_reviews"):
            from .work.local_supervision import MAX_REVIEWS

            for index in reversed(range(MAX_REVIEWS + 1)):
                current = run / f"round-{index}"
                if (current / "plan-result.json").is_file():
                    run = current
                    state["review_round"] = index
                    break
        summary = load_record(run / "plan-result.json")
        if summary.get("kind") == "local-project-v1":
            pending = {key.partition("/")[0] for key in summary["pending"]}
            state["progress"] = {
                "completed_tasks": len(summary["completed"]),
                "total_tasks": len(summary["completed"]) + len(summary["pending"]),
                "completed_features": len(set(summary["features"]) - pending),
                "total_features": len(summary["features"]),
            }
    except (OSError, ValueError, KeyError):
        pass
    return state


def wait(folder: Path, timeout: int | None):
    if timeout is not None and not 0 <= timeout <= 4294967:
        raise ValueError("timeout must be between 0 and 4294967 seconds")
    job = load_record(folder / "job.json")
    marker = folder / "finished.json"
    if not marker.exists():
        exited = _wait_for_pid(job["pid"], job["created"], timeout)
        if not marker.exists():
            return (2, {**job, "state": "INTERRUPTED"}) if exited else (3, _running(folder, job))
    return _finished(folder, job, marker)


def _finished(folder, job, marker):
    final = load_record(marker)
    if final["job_id"] != job["job_id"]:
        raise ValueError("worker receipt belongs to another job")
    if final["exit_code"] not in (0, 1):
        return 2, {**job, "state": "ERROR", "log": str(folder / "worker.log")}
    result = load_record(folder / "run" / "plan-result.json")
    if digest(result) != final.get("result_sha256"):
        raise ValueError("plan result changed after the worker finished")
    from .work.local_supervision import result_folder

    run = result_folder(folder / "run", result)
    accepted = result["disposition"] == "ACCEPTED"
    if accepted != (final["exit_code"] == 0) or (accepted and (result.get("gaps") != [] or result["pending"])):
        raise ValueError("worker exit and plan disposition disagree")
    if accepted and result.get("kind") == "local-project-v1":
        from .work.local_project import project_receipt

        if project_receipt(run, result) != result.get("verification"):
            raise ValueError("project evidence changed after worker completion")
    state = "ESCALATED" if "escalation" in result else result["disposition"]
    return final["exit_code"], {**job, "state": state, "run": str(run), "result": result}


def _worker():
    from .local_cli import add_commands, run

    folder, identity, *args = sys.argv[1:]
    code = 2
    try:
        parser = argparse.ArgumentParser()
        add_commands(parser.add_subparsers(dest="command", required=True))
        code = run(parser.parse_args(args))
        return code
    finally:
        final = {"job_id": identity, "exit_code": code}
        if code in (0, 1):
            final["result_sha256"] = digest(load_record(Path(folder) / "run" / "plan-result.json"))
        _publish(Path(folder) / "finished.json", final)


if __name__ == "__main__":
    raise SystemExit(_worker())
