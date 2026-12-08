"""Native Windows AppContainer command execution with bounded Job Object lifetime."""
from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from ctypes import wintypes as wt
from pathlib import Path

from .bounded_process import BoundedResult
from .windows_bounded_process import _await_result, _create_job, _read_stream


class _SecurityCapabilities(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("capabilities", ctypes.c_void_p),
                ("count", wt.DWORD), ("reserved", wt.DWORD)]


class _StartupInfo(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("reserved", wt.LPWSTR), ("desktop", wt.LPWSTR),
                ("title", wt.LPWSTR), ("x", wt.DWORD), ("y", wt.DWORD), ("width", wt.DWORD),
                ("height", wt.DWORD), ("x_count", wt.DWORD), ("y_count", wt.DWORD),
                ("fill", wt.DWORD), ("flags", wt.DWORD), ("show", wt.WORD), ("reserved_size", wt.WORD),
                ("reserved_data", ctypes.c_void_p), ("stdin", wt.HANDLE), ("stdout", wt.HANDLE), ("stderr", wt.HANDLE)]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("info", _StartupInfo), ("attributes", ctypes.c_void_p)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


def _api(dll, name, result, *arguments):
    call = getattr(dll, name)
    call.restype = result
    call.argtypes = list(arguments)
    return call


@contextmanager
def appcontainer():
    if os.name != "nt":
        raise NotImplementedError("Windows AppContainer requires native Windows")
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = _api(userenv, "CreateAppContainerProfile", ctypes.c_long, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR,
                  ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p))
    delete = _api(userenv, "DeleteAppContainerProfile", ctypes.c_long, wt.LPCWSTR)
    free_sid = _api(advapi, "FreeSid", ctypes.c_void_p, ctypes.c_void_p)
    sid_string = _api(advapi, "ConvertSidToStringSidW", wt.BOOL, ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR))
    free_local = _api(kernel, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
    name = "LongHaul." + uuid.uuid4().hex
    sid = ctypes.c_void_p()
    result = create(name, name, "Long Haul local evaluator", None, 0, ctypes.byref(sid))
    if result != 0:
        raise OSError(f"CreateAppContainerProfile failed (0x{result & 0xffffffff:08x})")
    sid_text = wt.LPWSTR()
    try:
        if not sid_string(sid, ctypes.byref(sid_text)):
            raise ctypes.WinError(ctypes.get_last_error())
        yield sid, sid_text.value
    finally:
        if sid_text:
            free_local(ctypes.cast(sid_text, ctypes.c_void_p))
        free_sid(sid)
        result = delete(name)
        if result != 0:
            raise OSError(f"DeleteAppContainerProfile failed (0x{result & 0xffffffff:08x})")


def grant(root: Path, sid: str, access: str) -> None:
    system = Path(os.environ["SystemRoot"])
    commands = [("/grant", f"*{sid}:(OI)(CI)({access})")]
    if access == "M":
        commands.append(("/setintegritylevel", "(OI)(CI)L"))
    for command in commands:
        result = subprocess.run([str(system / "System32" / "icacls.exe"), str(root), *command],
                                env={"SystemRoot": str(system)}, capture_output=True, timeout=60, check=False)
        if result.returncode:
            raise OSError(f"cannot grant AppContainer access to {root}: {result.stdout.decode(errors='replace').strip()}")


@contextmanager
def _attributes(kernel, handles, sid):
    size = ctypes.c_size_t()
    init = _api(kernel, "InitializeProcThreadAttributeList", wt.BOOL, ctypes.c_void_p, wt.DWORD, wt.DWORD,
                ctypes.POINTER(ctypes.c_size_t))
    update = _api(kernel, "UpdateProcThreadAttribute", wt.BOOL, ctypes.c_void_p, wt.DWORD, ctypes.c_size_t,
                  ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p)
    delete = _api(kernel, "DeleteProcThreadAttributeList", None, ctypes.c_void_p)
    init(None, 2, 0, ctypes.byref(size))
    buffer = ctypes.create_string_buffer(size.value)
    if not init(buffer, 2, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    capabilities = _SecurityCapabilities(sid, None, 0, 0)
    try:
        for key, value in ((0x00020002, handles), (0x00020009, capabilities)):
            if not update(buffer, 0, key, ctypes.byref(value), ctypes.sizeof(value), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        yield ctypes.cast(buffer, ctypes.c_void_p)
    finally:
        delete(buffer)


def _launch(kernel, job, sid, argv, env, cwd, fds):
    import msvcrt

    handles = (wt.HANDLE * 3)(*(msvcrt.get_osfhandle(fd) for fd in fds))
    for handle in handles:
        os.set_handle_inheritable(handle, True)
    create = _api(kernel, "CreateProcessW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                  wt.BOOL, wt.DWORD, ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(_StartupInfoEx),
                  ctypes.POINTER(_ProcessInfo))
    resume = _api(kernel, "ResumeThread", wt.DWORD, wt.HANDLE)
    terminate = _api(kernel, "TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)
    process = _ProcessInfo()
    command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
    environment = ctypes.create_unicode_buffer("\0".join(f"{key}={env[key]}" for key in sorted(env, key=str.upper)) + "\0\0")
    with _attributes(kernel, handles, sid) as attributes:
        startup = _StartupInfoEx()
        startup.info.size = ctypes.sizeof(startup)
        startup.info.flags = 0x100  # STARTF_USESTDHANDLES
        startup.info.stdin, startup.info.stdout, startup.info.stderr = handles
        startup.attributes = attributes
        # Suspended, Unicode environment, extended startup info, no console window.
        if not create(argv[0], command, None, None, True, 0x08080404, environment, str(cwd),
                      ctypes.byref(startup), ctypes.byref(process)):
            raise ctypes.WinError(ctypes.get_last_error())
    try:
        _verify_appcontainer(kernel, process.process)
        if not kernel.AssignProcessToJobObject(job, process.process) or resume(process.thread) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return process.process
    except BaseException:
        terminate(process.process, 125)
        kernel.CloseHandle(process.process)
        raise
    finally:
        kernel.CloseHandle(process.thread)


def _verify_appcontainer(kernel, process):
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    open_token = _api(advapi, "OpenProcessToken", wt.BOOL, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE))
    query = _api(advapi, "GetTokenInformation", wt.BOOL, wt.HANDLE, ctypes.c_int,
                 ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD))
    token, isolated, size = wt.HANDLE(), wt.DWORD(), wt.DWORD()
    if not open_token(process, 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not query(token, 29, ctypes.byref(isolated), ctypes.sizeof(isolated), ctypes.byref(size)) or not isolated.value:
            raise OSError("Windows did not create an AppContainer process")
    finally:
        kernel.CloseHandle(token)


class _WaitingProcess:
    def __init__(self, kernel, handle):
        self.handle = handle
        self.wait = _api(kernel, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
        self.exit_code = _api(kernel, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, ctypes.POINTER(wt.DWORD))

    def poll(self):
        state = self.wait(self.handle, 0)
        if state == 0x102:
            return None
        status = wt.DWORD()
        if state != 0 or not self.exit_code(self.handle, ctypes.byref(status)):
            raise ctypes.WinError(ctypes.get_last_error())
        return status.value


def run_appcontainer(argv, *, sid, cwd, env, timeout, max_output_bytes, memory_mib=512) -> BoundedResult:
    """Start with zero capabilities and grant only the listed standard handles."""
    kernel, job = _create_job(memory_mib=memory_mib)
    read_out, write_out = os.pipe()
    read_err, write_err = os.pipe()
    stdin = os.open(os.devnull, os.O_RDONLY)
    handle = None
    threads = []
    buffers = [bytearray(), bytearray()]
    lock = threading.Lock()
    exceeded, failed = threading.Event(), threading.Event()
    status, code = "io_error", None
    deadline = time.monotonic() + timeout
    try:
        try:
            handle = _launch(kernel, job, sid, argv, env, cwd, (stdin, write_out, write_err))
        finally:
            for fd in (stdin, write_out, write_err):
                os.close(fd)
        process = _WaitingProcess(kernel, handle)
        for fd, target in ((read_out, buffers[0]), (read_err, buffers[1])):
            thread = threading.Thread(target=_read_stream, daemon=True,
                                      args=(os.fdopen(fd, "rb"), target, buffers, lock, exceeded, failed, max_output_bytes))
            thread.start()
            threads.append(thread)
        status = _await_result(process, threads, exceeded, failed, deadline)
        code = process.poll()
    finally:
        if not kernel.CloseHandle(job):
            status = "cleanup_failed"
        if handle is None:
            for fd in (read_out, read_err):
                os.close(fd)
        else:
            if process.wait(handle, 2000) != 0:
                status = "cleanup_failed"
            kernel.CloseHandle(handle)
            for thread in threads:
                thread.join(timeout=1)
            if any(thread.is_alive() for thread in threads):
                status = "cleanup_failed"
    return BoundedResult(status, bytes(buffers[0]), bytes(buffers[1]), code)
