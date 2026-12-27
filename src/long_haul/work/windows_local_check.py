"""Evaluator-owned Python checks on a read-only native Windows candidate tree."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from ..bounded_process import BoundedResult
from ..windows_appcontainer import appcontainer, grant, run_appcontainer


def _stage_python(destination: Path) -> Path:
    source = Path(sys.base_prefix).resolve(strict=True)
    destination.mkdir()
    for pattern in ("python.exe", "python*.dll", "python*.zip", "vcruntime*.dll"):
        for path in source.glob(pattern):
            if path.is_file():
                shutil.copyfile(path, destination / path.name)
    for name in ("Lib", "DLLs"):
        if (source / name).is_dir():
            shutil.copytree(source / name, destination / name,
                            ignore=shutil.ignore_patterns("site-packages", "__pycache__", "test", "*.pyc"))
    executable = destination / "python.exe"
    if not executable.is_file() or not ((destination / "Lib").is_dir() or list(destination.glob("python*.zip"))):
        raise RuntimeError("an installed Windows CPython standard library is required for native checks")
    return executable


def python_check(arena: Path, candidate: Path, program: str, arguments: list[str], *, timeout: float) -> BoundedResult:
    """Run a tracked Python entry point. The caller owns and just populated the arena."""
    deadline = time.monotonic() + timeout
    executable = arena / "python" / "python.exe"
    if not executable.is_file():
        executable = _stage_python(executable.parent)
    system = os.environ["SystemRoot"]
    bootstrap = ("import os,runpy,sys;"
                 "os.environ['TEMP']=os.environ['TMP']=os.environ['LONG_HAUL_SCRATCH'];"
                 "sys.path.insert(0,os.getcwd());"
                 "sys.argv=sys.argv[1:];"
                 "runpy.run_path(sys.argv[0],run_name='__main__')")
    with tempfile.TemporaryDirectory(prefix="scratch-", dir=arena) as directory, appcontainer() as (sid, sid_text):
        scratch = Path(directory)
        env = {"SystemRoot": system, "LONG_HAUL_SCRATCH": str(scratch),
               "LOCALAPPDATA": str(scratch), "PATH": str(executable.parent) + ";" + str(Path(system) / "System32")}
        grant(arena, sid_text, "RX")
        grant(scratch, sid_text, "M")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return BoundedResult("timeout", b"", b"", None)
        return run_appcontainer([str(executable), "-I", "-S", "-B", "-X", "utf8", "-c", bootstrap,
                                 program, *arguments], sid=sid, cwd=candidate, env=env,
                                timeout=remaining, max_output_bytes=1024 * 1024)
