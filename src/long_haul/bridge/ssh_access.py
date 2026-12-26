"""Use the SSH access the owner already has; never create or copy any.

Only hosts the owner has named in their own ``~/.ssh/config`` are candidates, so Long Haul cannot be
pointed at an arbitrary ``user@host``. Connections use the system OpenSSH client in batch mode with
forwarding disabled and normal host-key checking: the owner connects once themselves to trust a new
host, and a changed key fails the run.
"""
from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
               "-o", "LogLevel=ERROR"]
ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


@dataclass(frozen=True)
class Result:
    code: int
    out: bytes
    err: str


Runner = Callable[[list[str], bytes | None, float], Result]


def run_process(command: list[str], stdin: bytes | None = None, timeout: float = 60.0) -> Result:
    try:
        done = subprocess.run(command, input=stdin, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return Result(124, b"", "timed out")
    except OSError as error:
        return Result(127, b"", str(error))
    return Result(done.returncode, done.stdout, done.stderr.decode(errors="replace").strip())


def config_aliases(config: Path | None = None) -> list[str]:
    """Concrete ``Host`` names from the owner's SSH config (no wildcards or negations)."""
    path = config or Path.home() / ".ssh" / "config"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    names: list[str] = []
    for line in lines:
        parts = line.split("#", 1)[0].split()
        if len(parts) > 1 and parts[0].lower() == "host":
            names += [n for n in parts[1:] if ALIAS.fullmatch(n)]
    return list(dict.fromkeys(names))


def resolve(alias: str, run: Runner = run_process) -> dict[str, str]:
    """``ssh -G`` output for an alias: the effective hostname and user."""
    result = run(["ssh", "-G", alias], None, 10.0)
    fields: dict[str, str] = {}
    for line in result.out.decode(errors="replace").splitlines():
        key, _, value = line.partition(" ")
        if key in {"hostname", "user", "port"}:
            fields[key] = value.strip()
    return fields


def match_alias(peer: dict[str, Any], aliases: Iterable[str], run: Runner = run_process) -> str | None:
    """The owner's alias for a tailnet peer, matched by name, MagicDNS name or tailnet address."""
    short = str(peer.get("name", "")).casefold()
    dns = str(peer.get("dnsName", "")).casefold()
    addresses = {str(a) for a in peer.get("addresses", [])}
    for alias in aliases:
        if alias.casefold() in {short, dns.split(".")[0]}:
            return alias
    for alias in aliases:
        host = resolve(alias, run).get("hostname", "").casefold()
        if host and (host in {short, dns} or host in addresses or host.split(".")[0] == short):
            return alias
    return None


def check_access(alias: str, run: Runner = run_process) -> tuple[str, str]:
    """``(status, detail)`` where status is ok, denied, host-key, or unreachable."""
    result = run(["ssh", *SSH_OPTIONS, alias, "true"], None, 20.0)
    if result.code == 0:
        return "ok", "SSH works without a prompt."
    text = result.err.lower()
    if "permission denied" in text:
        return "denied", f"The host refused your key. Make `ssh {alias}` work without a password prompt, then try again."
    if "host key" in text or "remote host identification" in text:
        return "host-key", f"Trust the host first: run `ssh {alias}` once yourself and accept its key."
    return "unreachable", f"Could not connect to `{alias}` ({result.err.splitlines()[-1] if result.err else 'no response'})."
