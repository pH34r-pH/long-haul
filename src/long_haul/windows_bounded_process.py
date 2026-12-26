"""Windows Job Object launcher with a gate before the target may start."""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes


class _BasicLimits(ctypes.Structure):
    _fields_ = [("ProcessUserTimeLimit", ctypes.c_longlong), ("JobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount",
        "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _create_job(*, memory_mib: int | None = None):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if memory_mib is not None:
        limits.BasicLimitInformation.LimitFlags |= 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY
        limits.JobMemoryLimit = memory_mib * 1024 * 1024
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        error = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise ctypes.WinError(error)
    return kernel, job


def _read_stream(stream, target, buffers, lock, exceeded, read_failed, limit):
    try:
        while chunk := stream.read1(4096):
            with lock:
                remaining = limit - sum(map(len, buffers))
                target.extend(chunk[:max(0, remaining)])
                if len(chunk) > remaining:
                    exceeded.set()
                    return
    except (OSError, ValueError):
        read_failed.set()
    finally:
        stream.close()


def _read_launch_status(fd, read_failed, launch_failure=None):
    try:
        with os.fdopen(fd, "rb", buffering=0) as stream:
            code = stream.read(1)
            if code != b"S":
                if launch_failure is not None:
                    launch_failure.append({b"M": "missing", b"D": "denied"}.get(code, "io_error"))
                read_failed.set()
    except OSError:
        read_failed.set()


def _await_result(process, threads, exceeded, read_failed, deadline):
    while True:
        if read_failed.is_set():
            return "io_error"
        if exceeded.is_set():
            return "output_limit"
        if process.poll() is not None and not any(thread.is_alive() for thread in threads):
            if read_failed.is_set():
                return "io_error"
            return "output_limit" if exceeded.is_set() else "completed"
        if time.monotonic() >= deadline:
            return "timeout"
        time.sleep(min(0.01, max(0, deadline - time.monotonic())))


def _cleanup(kernel, job, process, threads, assigned, reader_streams):
    closed = bool(kernel.CloseHandle(job))
    if process is None:
        return closed
    deadline = time.monotonic() + 2
    if process.poll() is None and (not closed or not assigned):
        process.kill()
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        closed = False
    for thread in threads:
        thread.join(timeout=max(0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in threads):
        closed = False  # Readers close their own pipes when their read eventually returns.
    if process.stdin is not None:
        process.stdin.close()
    for stream in (process.stdout, process.stderr):
        if stream is not None and stream not in reader_streams:
            stream.close()
    return closed


def _start_launcher(argv, env, launcher):
    import msvcrt

    read_fd, write_fd = os.pipe()
    try:
        handle = msvcrt.get_osfhandle(write_fd)
        os.set_handle_inheritable(handle, True)
        startup = subprocess.STARTUPINFO()
        startup.lpAttributeList = {"handle_list": [handle]}
        process = subprocess.Popen([sys.executable, '-I', '-S', '-c', launcher, str(handle), *argv], env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   startupinfo=startup, close_fds=True)
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    return process, read_fd


def run_windows(argv, *, env, timeout, max_output_bytes):
    """Return status, byte streams and leader code; gate target until job assignment."""
    kernel, job = _create_job()
    process = None
    assigned = False
    buffers = [bytearray(), bytearray()]
    lock = threading.Lock()
    exceeded = threading.Event()
    read_failed = threading.Event()
    launch_failure = []
    threads = []
    reader_streams = []
    status = "cleanup_failed"
    deadline = time.monotonic() + timeout
    # Control handle is inherited only by the launcher, not the target.
    launcher = ("import msvcrt,os,subprocess,sys\n"
                "control=msvcrt.open_osfhandle(int(sys.argv[1]),0)\n"
                "gate=sys.stdin.buffer.read(1)\n"
                "try:\n"
                "    if gate!=b'G': raise OSError('launcher gate closed')\n"
                "    child=subprocess.Popen(sys.argv[2:],stdin=subprocess.DEVNULL,close_fds=True)\n"
                "except FileNotFoundError:\n"
                "    os.write(control,b'M'); os.close(control); sys.exit(125)\n"
                "except PermissionError:\n"
                "    os.write(control,b'D'); os.close(control); sys.exit(125)\n"
                "except OSError:\n"
                "    os.write(control,b'E'); os.close(control); sys.exit(125)\n"
                "os.write(control,b'S'); os.close(control); sys.exit(child.wait())")
    read_fd = None
    try:
        process, read_fd = _start_launcher(argv, env, launcher)
        if not kernel.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle))):
            raise ctypes.WinError(ctypes.get_last_error())

        assigned = True
        control_thread = threading.Thread(target=_read_launch_status, args=(read_fd, read_failed, launch_failure), daemon=True)
        control_thread.start()
        threads.append(control_thread)
        read_fd = None

        for index, stream in enumerate((process.stdout, process.stderr)):
            thread = threading.Thread(target=_read_stream, args=(stream, buffers[index], buffers, lock, exceeded, read_failed, max_output_bytes), daemon=True)
            thread.start()
            threads.append(thread)
            reader_streams.append(stream)
        process.stdin.write(b'G')
        process.stdin.close()
        process.stdin = None
        status = _await_result(process, threads, exceeded, read_failed, deadline)
    finally:
        if read_fd is not None:
            os.close(read_fd)
        if not _cleanup(kernel, job, process, threads, assigned, reader_streams):
            status = "cleanup_failed"
    if status == "io_error" and launch_failure:
        status = launch_failure[0]
    return status, bytes(buffers[0]), bytes(buffers[1]), process.returncode
