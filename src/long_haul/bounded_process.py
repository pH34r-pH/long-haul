"""Bounded local process I/O; POSIX process groups only, not a sandbox."""
from __future__ import annotations

import math
import os
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class BoundedResult:
    status: str
    stdout: bytes
    stderr: bytes
    returncode: int | None


def read_bounded(process, stdin_bytes: bytes, *, deadline: float, max_output_bytes: int):
    """Read both pipes and write bounded caller data until EOF or one deadline."""
    stdout, stderr = bytearray(), bytearray()
    with selectors.DefaultSelector() as selector:
        for stream, target in ((process.stdout, stdout), (process.stderr, stderr)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, target)
        os.set_blocking(process.stdin.fileno(), False)
        selector.register(process.stdin, selectors.EVENT_WRITE, memoryview(stdin_bytes))
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", bytes(stdout), bytes(stderr)
            for key, _ in selector.select(timeout=min(0.1, remaining)):
                if key.events == selectors.EVENT_WRITE:
                    if key.data:
                        try:
                            written = os.write(key.fd, key.data)
                            selector.modify(key.fileobj, selectors.EVENT_WRITE, key.data[written:])
                            continue
                        except BrokenPipeError:
                            pass
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    process.stdin = None
                    continue
                chunk = os.read(key.fd, min(4096, max_output_bytes + 1 - len(stdout) - len(stderr)))
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                key.data.extend(chunk)
                if len(stdout) + len(stderr) > max_output_bytes:
                    out = bytes(stdout[:max_output_bytes])
                    return "output_limit", out, bytes(stderr[:max_output_bytes - len(out)])
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return "timeout", bytes(stdout), bytes(stderr)
    return "completed", bytes(stdout), bytes(stderr)


def cleanup_process_group(process, *, timeout: float = 2.0) -> bool:
    """Kill the owned POSIX session group, close pipes and reap its leader."""
    clean = True
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        clean = False
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                clean = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        clean = False
    return clean


def run_bounded(argv: list[str], *, env: dict[str, str], timeout: float, max_output_bytes: int) -> BoundedResult:
    """Run an owned POSIX process group; report inability to establish cleanup."""
    if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
            or type(max_output_bytes) is not int or max_output_bytes <= 0):
        raise ValueError("positive deadline and output bound required")
    if os.name == "nt":
        from .windows_bounded_process import run_windows

        return BoundedResult(*run_windows(argv, env=env, timeout=timeout, max_output_bytes=max_output_bytes))
    if os.name != "posix":
        raise NotImplementedError("unsupported bounded process platform")
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    try:
        status, stdout, stderr = read_bounded(process, b"", deadline=deadline, max_output_bytes=max_output_bytes)
    except OSError:
        status = "io_error" if cleanup_process_group(process) else "cleanup_failed"
        return BoundedResult(status, b"", b"", process.returncode)
    except BaseException:
        cleanup_process_group(process)
        raise
    if not cleanup_process_group(process):
        status = "cleanup_failed"
    return BoundedResult(status, stdout, stderr, process.returncode)
