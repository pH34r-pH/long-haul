"""Fail closed unless the Pi workspace has a dedicated, bounded tmpfs."""

import os
import re
import stat
import sys
from pathlib import Path


def _unescape_mount_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _check_mount(root: Path) -> None:
    entries = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        fields, filesystem = left.split(), right.split()
        if len(fields) < 6 or len(filesystem) < 3:
            raise ValueError("invalid mount metadata")
        entries.append((fields, filesystem))
    matches = [(fields, fs) for fields, fs in entries if _unescape_mount_path(fields[4]) == str(root)]
    if len(matches) != 1:
        raise ValueError("workspace must be a distinct mount point")
    fields, filesystem = matches[0]
    if (filesystem[0] != "tmpfs" or fields[3] != "/"
            or sum(other[2] == fields[2] for other, _ in entries) != 1):
        raise ValueError("workspace must be a dedicated tmpfs")
    if not {"nodev", "nosuid", "noexec"}.issubset(set(fields[5].split(","))):
        raise ValueError("workspace mount lacks required restrictions")


def verified_workspace_root(root: Path) -> Path:
    """Verify the operator-provisioned mount before creating worker files."""
    try:
        if sys.platform != "linux" or not root.is_absolute() or root.resolve(strict=True) != root:
            raise ValueError("workspace must be an absolute, symlink-free Linux path")
        info = root.stat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
            raise ValueError("workspace must be a private directory owned by the effective user")
        if next(root.iterdir(), None) is not None:
            raise ValueError("workspace must be empty")

        _check_mount(root)
        usage = os.statvfs(root)
        size = usage.f_blocks * usage.f_frsize
        if not (0 < size <= 16 * 1024 * 1024 and 0 < usage.f_files <= 1024):
            raise ValueError("workspace quota is missing or exceeds the limit")
        return root
    except (OSError, AttributeError, IndexError) as exc:
        raise ValueError("cannot verify workspace mount") from exc
