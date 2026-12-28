"""Shared durable writes for append-only UTF-8 JSONL stores."""
from __future__ import annotations

import os
from pathlib import Path


def append_utf8_jsonl_line(path: Path, line: str) -> int:
    """Append one UTF-8 JSONL line, syncing file data and the directory on first creation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    created = not path.exists()
    data = line.encode("utf-8")
    if not data.endswith(b"\n"):
        data += b"\n"
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        size = os.fstat(handle.fileno()).st_size
    if created and os.name != "nt":
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    return size
