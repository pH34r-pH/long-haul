"""Optional Rust subprocess backend for read-only JSONL event log scanning and verification.

Locking, authority, Pydantic validation, fold applicability (`unapplicable_reason`), anchor
persistence, quarantine policy, and durable writes remain in Python. This module delegates only
read-only JSONL framing, JSON parsing, canonical serialization, SHA-256 hashing, and hash-chain /
anchor verification to the `long-haul-event-scanner` binary when enabled.

Environment variables:
    LONG_HAUL_EVENT_SCANNER_BACKEND: "auto", "rust", or "python" (default for typed replay).
        - "auto": prefer the local Rust build for scans of at least 1 MiB.
        - "rust": require the Rust binary and fail closed with ReplayError if missing or invalid.
        - "python": always use the pure-Python reference oracle.
    LONG_HAUL_EVENT_SCANNER: explicit path to the `long-haul-event-scanner` executable.

Fail-closed contract:
    Corruption, torn tails, invalid JSON, hash/anchor mismatches, protocol errors, and missing
    explicitly-requested binaries NEVER fall back to Python. Only an explicit
    ``status == "unsupported_edge_case"`` response (for rare JSON/Unicode edge cases such as lone
    UTF-16 surrogates, non-finite floats in hashed records, or excessive nesting depth) defers to
    the Python reference oracle.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .integrity import ChainCheckpoint, IntegrityStatus, ReplayDiagnostic, ReplayError

PROTOCOL_VERSION = 1
BACKEND_ENV = "LONG_HAUL_EVENT_SCANNER_BACKEND"
BINARY_ENV = "LONG_HAUL_EVENT_SCANNER"

BackendMode = Literal["auto", "rust", "python"]
ActiveBackend = Literal["rust", "python"]

_EXE_NAME = "long-haul-event-scanner.exe" if os.name == "nt" else "long-haul-event-scanner"


@dataclass(frozen=True)
class RustScanResponse:
    """Typed decoded response from `long-haul-event-scanner scan`."""

    status: Literal["ok", "error", "unsupported_edge_case"]
    fallback_reason: str | None
    integrity_status: IntegrityStatus
    checkpoint: ChainCheckpoint | None
    incomplete_tail: ReplayDiagnostic | None
    end_offset: int | None
    record_count: int
    parse_error: ReplayDiagnostic | None
    chain_error_kind: Literal["replay", "stale_checkpoint"] | None
    chain_error: ReplayDiagnostic | None
    records: list[tuple[int, int, int, str, bool, bool]]


def _repo_root() -> Path:
    # src/long_haul/events/rust_scanner.py -> repo root is 3 levels above `src`.
    return Path(__file__).resolve().parents[3]


def resolve_scanner_binary() -> Path | None:
    """Locate the compiled Rust scanner binary without mutating environment or filesystem."""
    explicit = os.environ.get(BINARY_ENV, "").strip()
    if explicit:
        return Path(explicit).absolute()
    root = _repo_root()
    for profile in ("release", "debug"):
        candidate = root / "rust" / "event-scanner" / "target" / profile / _EXE_NAME
        if candidate.is_file():
            return candidate
    return None


def configured_backend_mode() -> BackendMode:
    raw = os.environ.get(BACKEND_ENV, "python").strip().lower()
    if not raw:
        return "python"
    if raw in ("auto", "rust", "python"):
        return raw  # type: ignore[return-value]
    raise ReplayError(
        ReplayDiagnostic("<config>", 0, 0, f"invalid {BACKEND_ENV}: {raw!r} (expected auto, rust, or python)")
    )


def active_backend(path: Path | None = None, *, offset: int = 0, head_only: bool = False) -> ActiveBackend:
    """Return the active read-only scanner backend (`rust` or `python`)."""
    mode = configured_backend_mode()
    if mode == "python":
        return "python"
    if mode == "rust" or os.environ.get(BINARY_ENV, "").strip():
        return "rust"
    # Keep small scans and single-record lookups in-process in automatic mode.
    if head_only:
        return "python"
    if path is not None:
        try:
            if path.stat().st_size - offset < 1024 * 1024:
                return "python"
        except FileNotFoundError:
            return "python"
    binary = resolve_scanner_binary()
    return "rust" if (binary is not None and binary.is_file()) else "python"


def _fail_protocol(display_path: str, reason: str) -> ReplayError:
    return ReplayError(ReplayDiagnostic(display_path, 0, 0, f"rust event scanner protocol error: {reason}"))


def _run_cli(
    args: list[str],
    *,
    display_path: str,
    stdin_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    binary = resolve_scanner_binary()
    if binary is None or not binary.is_file():
        location = str(binary) if binary is not None else "<unset>"
        raise ReplayError(
            ReplayDiagnostic(display_path, 0, 0, f"rust event scanner binary not found: {location}")
        )
    try:
        proc = subprocess.run(
            [str(binary), *args],
            input=stdin_bytes,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReplayError(ReplayDiagnostic(display_path, 0, 0, "rust event scanner timed out")) from exc
    except OSError as exc:
        raise ReplayError(
            ReplayDiagnostic(display_path, 0, 0, f"failed to execute rust event scanner: {exc}")
        ) from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        msg = detail[0][:240] if detail else f"exit status {proc.returncode}"
        raise ReplayError(
            ReplayDiagnostic(display_path, 0, 0, f"rust event scanner failed: {msg}")
        )
    return proc


def _run_json_cli(
    args: list[str],
    *,
    display_path: str,
    stdin_bytes: bytes | None = None,
) -> dict[str, Any]:
    proc = _run_cli(args, display_path=display_path, stdin_bytes=stdin_bytes)
    try:
        doc = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _fail_protocol(display_path, f"invalid JSON response: {exc}") from exc
    if not isinstance(doc, dict):
        raise _fail_protocol(display_path, "response must be a JSON object")
    if doc.get("protocol_version") != PROTOCOL_VERSION and args[0] not in ("canonical", "hash"):
        raise _fail_protocol(
            display_path,
            f"unsupported protocol_version: {doc.get('protocol_version')!r} (expected {PROTOCOL_VERSION})",
        )
    return doc


def _host_json_reason(reason: str) -> str:
    # CPython 3.13 introduced specific diagnostics for trailing commas.
    if sys.version_info >= (3, 13):
        return reason
    return {
        "malformed JSON: Illegal trailing comma before end of object":
            "malformed JSON: Expecting property name enclosed in double quotes",
        "malformed JSON: Illegal trailing comma before end of array":
            "malformed JSON: Expecting value",
    }.get(reason, reason)


def _decode_diagnostic(raw: Any) -> ReplayDiagnostic | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _fail_protocol("<scanner>", "diagnostic must be an object")
    return ReplayDiagnostic(
        path=str(raw["path"]),
        line=int(raw["line"]),
        offset=int(raw["offset"]),
        reason=_host_json_reason(str(raw["reason"])),
        event_id=raw.get("event_id"),
        raw_type=raw.get("raw_type"),
        schema_version=raw.get("schema_version"),
    )


def _decode_checkpoint(raw: Any) -> ChainCheckpoint | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _fail_protocol("<scanner>", "checkpoint must be an object")
    return ChainCheckpoint(
        log_id=str(raw["log_id"]),
        seq=int(raw["seq"]),
        head_hash=str(raw["head_hash"]),
        event_count=int(raw["event_count"]),
        offset=int(raw["offset"]) if raw.get("offset") is not None else None,
    )


def _checkpoint_args(flag: str, cp: ChainCheckpoint) -> list[str]:
    return [flag, cp.log_id, str(cp.seq), cp.head_hash, str(cp.event_count)]


def _decode_scan_response(doc: dict[str, Any], display_path: str) -> RustScanResponse:
    status = doc.get("status")
    if status not in ("ok", "error", "unsupported_edge_case"):
        raise _fail_protocol(display_path, f"invalid status: {status!r}")
    integrity_status = doc.get("integrity_status", "legacy_unverified")
    if integrity_status not in (
        "verified_against_anchor",
        "locally_consistent_unanchored",
        "legacy_unverified",
        "corrupted",
    ):
        raise _fail_protocol(display_path, f"invalid integrity_status: {integrity_status!r}")
    chain_error_raw = doc.get("chain_error")
    chain_error_kind: Literal["replay", "stale_checkpoint"] | None = None
    chain_error_diag: ReplayDiagnostic | None = None
    if chain_error_raw is not None:
        if not isinstance(chain_error_raw, dict):
            raise _fail_protocol(display_path, "chain_error must be an object")
        kind = chain_error_raw.get("kind")
        if kind not in ("replay", "stale_checkpoint"):
            raise _fail_protocol(display_path, f"invalid chain_error.kind: {kind!r}")
        chain_error_kind = kind
        chain_error_diag = _decode_diagnostic(chain_error_raw.get("diagnostic"))

    raw_records = doc.get("records", [])
    if not isinstance(raw_records, list):
        raise _fail_protocol(display_path, "records must be a list")
    records: list[tuple[int, int, int, str, bool, bool]] = []
    for item in raw_records:
        if not isinstance(item, dict):
            raise _fail_protocol(display_path, "record entry must be an object")
        records.append(
            (
                int(item["l"]),
                int(item["o"]),
                int(item["e"]),
                str(item["t"]),
                bool(item["n"]),
                bool(item["z"]),
            )
        )

    end_offset_raw = doc.get("end_offset")
    return RustScanResponse(
        status=status,
        fallback_reason=doc.get("fallback_reason"),
        integrity_status=integrity_status,
        checkpoint=_decode_checkpoint(doc.get("checkpoint")),
        incomplete_tail=_decode_diagnostic(doc.get("incomplete_tail")),
        end_offset=int(end_offset_raw) if end_offset_raw is not None else None,
        record_count=int(doc.get("record_count", len(records))),
        parse_error=_decode_diagnostic(doc.get("parse_error")),
        chain_error_kind=chain_error_kind,
        chain_error=chain_error_diag,
        records=records,
    )


def scanner_info_rust() -> dict[str, Any]:
    """Query the Rust scanner binary version and protocol version."""
    return _run_json_cli(["info"], display_path="<scanner>")


def genesis_hash_rust(log_id: str) -> str:
    """Compute the genesis hash via the Rust scanner binary."""
    proc = _run_cli(["genesis", log_id], display_path="<scanner>")
    digest = proc.stdout.decode("utf-8").strip()
    if len(digest) != 64:
        raise _fail_protocol("<scanner>", f"unexpected genesis hash length: {len(digest)}")
    return digest


def canonical_event_json_rust(raw_json: str) -> str | None:
    """Canonicalize one JSON object via Rust, or return ``None`` on an explicit edge case."""
    doc = _run_json_cli(
        ["canonical"],
        display_path="<canonical>",
        stdin_bytes=raw_json.encode("utf-8"),
    )
    status = doc.get("status")
    if status == "ok":
        value = doc.get("canonical")
        if not isinstance(value, str):
            raise _fail_protocol("<canonical>", "missing canonical string")
        return value
    if status == "unsupported_edge_case":
        return None
    raise ReplayError(ReplayDiagnostic("<canonical>", 0, 0, str(doc.get("error", "canonicalization failed"))))


def compute_event_hash_rust(raw_json: str) -> str | None:
    """Compute the event SHA-256 hash via Rust, or return ``None`` on an explicit edge case."""
    doc = _run_json_cli(
        ["hash"],
        display_path="<hash>",
        stdin_bytes=raw_json.encode("utf-8"),
    )
    status = doc.get("status")
    if status == "ok":
        value = doc.get("hash")
        if not isinstance(value, str) or len(value) != 64:
            raise _fail_protocol("<hash>", "invalid hash digest")
        return value
    if status == "unsupported_edge_case":
        return None
    raise ReplayError(ReplayDiagnostic("<hash>", 0, 0, str(doc.get("error", "hash computation failed"))))


def scan_log_rust(
    path: Path,
    *,
    start_offset: int = 0,
    start_line: int = 0,
    include_records: bool = True,
    anchor: ChainCheckpoint | None = None,
    since: ChainCheckpoint | None = None,
    suffix_from: ChainCheckpoint | None = None,
) -> RustScanResponse:
    """Scan and verify a JSONL event log read-only using the Rust scanner binary."""
    display_path = str(path)
    args = ["scan", display_path, "--display-path", display_path]
    if start_offset:
        args.extend(["--start-offset", str(start_offset)])
    if start_line:
        args.extend(["--start-line", str(start_line)])
    if not include_records:
        args.append("--no-records")
    if anchor is not None:
        args.extend(_checkpoint_args("--anchor", anchor))
    if since is not None:
        args.extend(_checkpoint_args("--since", since))
    if suffix_from is not None:
        args.extend(_checkpoint_args("--suffix-from", suffix_from))
    doc = _run_json_cli(args, display_path=display_path)
    return _decode_scan_response(doc, display_path)


def verify_head_rust(
    path: Path,
    *,
    offset: int,
    seq: int,
    head_hash: str,
    log_id: str,
) -> bool | None:
    """Verify the record ending at ``offset`` via Rust; returns ``None`` only on edge-case fallback."""
    display_path = str(path)
    args = [
        "verify-head",
        display_path,
        "--offset",
        str(offset),
        "--seq",
        str(seq),
        "--hash",
        head_hash,
        "--log-id",
        log_id,
    ]
    doc = _run_json_cli(args, display_path=display_path)
    status = doc.get("status")
    if status == "ok":
        return bool(doc.get("matched"))
    if status == "unsupported_edge_case":
        return None
    raise _fail_protocol(display_path, f"invalid verify-head status: {status!r}")


def export_jsonl_rust(path: Path) -> tuple[Literal["ok", "error", "unsupported_edge_case"], str | RustScanResponse]:
    """Read-only verbatim export via Rust, returning raw text or structured failure."""
    display_path = str(path)
    doc = _run_json_cli(["export", display_path, "--display-path", display_path], display_path=display_path)
    status = doc.get("status")
    if status == "ok":
        text = doc.get("text")
        if not isinstance(text, str):
            raise _fail_protocol(display_path, "missing export text")
        return "ok", text
    if status == "unsupported_edge_case":
        return "unsupported_edge_case", _decode_scan_response(doc, display_path)
    if status == "error":
        return "error", _decode_scan_response(doc, display_path)
    raise _fail_protocol(display_path, f"invalid export status: {status!r}")
