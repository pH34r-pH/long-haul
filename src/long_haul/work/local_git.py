"""Construct and materialize a local candidate from exact Git objects."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .repository_models import repository_path

_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_RESERVED = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])", re.IGNORECASE)


def windows_path(value: str) -> str:
    repository_path(value)
    for part in value.split("/"):
        if (part.casefold() == ".git" or part[-1:] in {" ", "."}
                or _RESERVED.fullmatch(part.split(".")[0].rstrip(" "))
                or any(char in '<>"|?*' or ord(char) < 32 for char in part)):
            raise ValueError(f"path cannot be materialized safely on Windows: {value!r}")
    return value


class LocalGit:
    def __init__(self, repo: Path, executable: Path | None = None):
        binary = str(executable) if executable else shutil.which("git")
        if not binary:
            raise ValueError("Git is required on PATH")
        self.git = str(Path(binary).resolve(strict=True))
        self.repo = repo.resolve()
        self.env = {
            "PATH": str(Path(self.git).parent) + os.pathsep + os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "",
            "GIT_AUTHOR_NAME": "Long Haul Local", "GIT_AUTHOR_EMAIL": "local@long-haul.invalid",
            "GIT_COMMITTER_NAME": "Long Haul Local", "GIT_COMMITTER_EMAIL": "local@long-haul.invalid",
        }
        if os.name == "nt":
            self.env["SystemRoot"] = os.environ["SystemRoot"]

    def argv(self, *args: str) -> list[str]:
        return [self.git, "--no-pager", "-C", str(self.repo), "-c", "core.fsmonitor=false",
                "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}", *args]

    def run(self, *args: str, data: bytes | None = None, index: Path | None = None) -> bytes:
        env = dict(self.env)
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index.resolve())
        result = subprocess.run(self.argv(*args), input=data, capture_output=True, env=env, timeout=120, check=False)
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"git {args[0]} failed: {detail}")
        return result.stdout

    def require_commit(self, commit: str) -> str:
        if not _OBJECT_ID.fullmatch(commit) or self.run("cat-file", "-t", commit).strip() != b"commit":
            raise ValueError("task revision must be an exact local Git commit")
        return commit

    def entries(self, commit: str) -> Iterator[tuple[str, str, str]]:
        data = self.run("ls-tree", "-r", "-z", "--full-tree", commit)
        for record in data.split(b"\0"):
            if record:
                metadata, name = record.split(b"\t", 1)
                mode, _, object_id = metadata.decode("ascii").split()
                yield name.decode("utf-8"), mode, object_id

    def source_text(self, entry: tuple[str, str]) -> str:
        mode, object_id = entry
        if mode not in {"100644", "100755"}:
            raise ValueError("context and edits require regular Git blobs")
        if int(self.run("cat-file", "-s", object_id)) > 1048576:
            raise ValueError("source selected for the model exceeds one MiB; pin a smaller source file")
        return self.run("cat-file", "blob", object_id).decode("utf-8")

    def commit(self, base: str, replacements: dict[str, tuple[str, bytes]], index: Path) -> str:
        self.run("read-tree", base, index=index)
        for path, (mode, content) in replacements.items():
            oid = self.run("hash-object", "-w", "--stdin", data=content).decode().strip()
            self.run("update-index", "--add", "--cacheinfo", mode, oid, windows_path(path), index=index)
        tree = self.run("write-tree", index=index).decode().strip()
        return self.run("commit-tree", tree, "-p", base, "-m", "Implement local Long Haul task").decode().strip()

    def changed(self, base: str, commit: str) -> set[str]:
        return {windows_path(p.decode("utf-8")) for p in
                self.run("diff-tree", "-r", "--no-commit-id", "--no-renames", "--name-only", "-z", base, commit).split(b"\0") if p}

    @contextmanager
    def _blob_reader(self):
        proc = subprocess.Popen(self.argv("cat-file", "--batch"), env=self.env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            yield proc
            proc.stdin.close()
            if proc.wait(timeout=10):
                raise RuntimeError("Git blob streaming failed")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            proc.stdout.close()
            proc.stdin.close()

    def materialize(self, commit: str, destination: Path) -> None:
        """Stream raw tracked bytes into an executor-owned empty directory."""
        directories: dict[str, str] = {}
        files: set[str] = set()
        with self._blob_reader() as proc:
            for path, mode, object_id in self.entries(commit):
                windows_path(path)
                if mode not in {"100644", "100755"}:
                    raise ValueError(f"unsupported Git entry {path!r} (mode {mode})")
                if path.casefold() in files:
                    raise ValueError(f"case-colliding Git files at {path!r}")
                files.add(path.casefold())
                target = destination / path
                relative = target.parent.relative_to(destination)
                for parent in [relative, *relative.parents]:
                    spelling = parent.as_posix()
                    if directories.setdefault(spelling.casefold(), spelling) != spelling:
                        raise ValueError(f"case-colliding Git directories at {path!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                proc.stdin.write(object_id.encode("ascii") + b"\n")
                proc.stdin.flush()
                header = proc.stdout.readline(256).split()
                if len(header) != 3 or header[:2] != [object_id.encode("ascii"), b"blob"]:
                    raise ValueError(f"unexpected Git object while copying {path!r}")
                remaining = int(header[2])
                with target.open("xb") as stream:
                    while remaining:
                        block = proc.stdout.read(min(remaining, 1024 * 1024))
                        if not block:
                            raise ValueError(f"truncated Git blob for {path!r}")
                        stream.write(block)
                        remaining -= len(block)
                if proc.stdout.read(1) != b"\n":
                    raise ValueError(f"missing Git blob delimiter for {path!r}")

    def review_worktree(self, commit: str, destination: Path) -> None:
        root = destination.parent.resolve(strict=True)
        destination = destination.resolve()
        if destination.parent != root or destination.exists():
            raise ValueError("the review worktree needs a fresh directory inside the run")
        self.run("worktree", "add", "--detach", "--no-checkout", str(destination), commit)
        try:
            self.materialize(commit, destination)
            LocalGit(destination, Path(self.git)).run("read-tree", commit)
        except BaseException:
            self.run("worktree", "remove", "--force", "--", str(destination))
            raise
