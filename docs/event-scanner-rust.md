# Rust Read-Only Event Log Scanner

`rust/event-scanner/` provides a Rust binary (`long-haul-event-scanner`) for read-only JSONL event log framing, JSON parsing, canonical serialization, SHA-256 hashing, and hash-chain and anchor verification.

## Boundary

Rust owns only pure, read-only byte and integrity work:

- Byte-accurate JSONL line framing (`line`, `offset`, `end_offset`, `ended_with_newline`, `is_last`).
- UTF-8 lossy decoding matching `raw.decode("utf-8", errors="replace").rstrip("\r\n")`.
- Python 3.13 whitespace blank-line skipping (`str.isspace()` ranges).
- JSON parsing (duplicate keys last-wins, arbitrary-precision integers, IEEE-754 floats, surrogate pairs, Python 3.13 error messages, non-object rejection).
- Exact canonical JSON serialization excluding top-level `event_hash` (`sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=False`, `allow_nan=False`).
- RustCrypto SHA-256 (`genesis_hash`, `compute_event_hash`).
- Monotonic sequence, `log_id`, `prev_hash`, `event_hash`, legacy unchained, suffix, and anchor verification.
- Reverse-chunked (`64 KiB`) head record verification for warm appends and `read_since`.
- Torn-tail detection (only when an invalid JSON fragment is on the final line without a trailing newline).

Python retains all authority, state mutation, and policy:

- Cross-platform file and thread locking (`exclusive_file_lock`).
- Pydantic `Event` schema validation, `KNOWN_EVENT_TYPES`, and `SUPPORTED_SCHEMA_VERSION` classification (`_classify_parsed_record`).
- Fold applicability checking (`unapplicable_reason`) and quarantine policy.
- `AnchorSink` reads, persistence, and HMAC authentication.
- Conditional/validated appends and durable fsync writes.
- `recover_torn_tail` backup preservation and truncation.
- `src/long_haul/events/integrity.py` remains the pure-Python reference oracle.

## Build and configuration

Build with the locked RustCrypto dependency set. After fetching those dependencies, offline builds are supported.

```sh
cargo test --manifest-path rust/event-scanner/Cargo.toml --locked
cargo build --release --manifest-path rust/event-scanner/Cargo.toml --locked
```

No `maturin`, PyO3, or Rust toolchain dependency is added to `pyproject.toml`.

Runtime selection uses two environment variables:

| Variable | Values | Default | Behavior |
| --- | --- | --- | --- |
| `LONG_HAUL_EVENT_SCANNER_BACKEND` | `auto`, `rust`, `python` | `python` | For typed replay, `auto` prefers a local build for scans of at least 1 MiB and leaves head checks in Python. An explicit binary overrides the threshold. `rust` requires the scanner. |
| `LONG_HAUL_EVENT_SCANNER` | executable path | unset | Overrides the repository's release or debug build. A missing explicit binary fails closed in auto and rust modes. |

The launcher never searches PATH. It stops the scanner after 120 seconds and reports a replay error.

## Fail-closed and edge-case contract

Corruption, malformed JSON, non-object lines, torn tails, hash/anchor mismatches, protocol errors, exit codes other than `0`, and missing explicitly requested binaries never fall back to Python.

Only an explicit `status == "unsupported_edge_case"` response defers to the Python reference oracle. Those cases are:

1. Lone UTF-16 surrogates inside JSON strings (`\uD800`–`\uDFFF` without a valid pair).
2. Non-finite floats (`NaN`, `Infinity`, `-Infinity`, or float overflow) inside hashed records where `allow_nan=False` must raise Python's `ValueError`.
3. JSON nesting deeper than 512 levels.

## Differential testing

`tests/test_event_scanner_differential.py` compares the Rust backend directly against the Python reference oracle on synthetic data covering canonical JSON bytes, SHA-256 hashes, genesis hashes, line spans, offsets, Unicode, CRLF/LF/CR endings, invalid UTF-8 replacement, duplicate keys, arbitrary-precision ints, floats/exponents, torn tails at every byte offset, interior corruption, quarantine records, anchor rollback/rewrite/mismatch, `read_since` (with and without locators), `export_jsonl`, >200 KiB head verification, and fail-closed backend errors.

## Known limits

- Subprocess invocation adds per-call process startup overhead; for single-event hashing on `append()`, Python stays in-process to avoid spawning a subprocess per write. In the existing 91-test event suite on Windows (many tiny 1–60 record logs), running `EventStore` through the Rust subprocess took `44.76s` vs `19.79s` for the pure-Python backend because process creation dominates small reads.
- Run `python scripts/benchmark_event_scanner.py` with the package available. On Windows, five timed runs with 10,000 synthetic events gave median integrity-only times of 67 ms in Rust and 146 ms in Python. Typed replay took 254 ms via Rust and 223 ms in Python. Prefer the Rust CLI for bulk verification and retain in-process Python for typed reads until transfer overhead falls.
- Because `EventStore` still constructs Pydantic `Event` objects and executes `_classify_parsed_record` in Python, cold `read_replay` / `verify_chain` transfers raw line strings back from Rust and validates each record in Python. Use `scan_log_rust(..., include_records=False)` or `long-haul-event-scanner scan --no-records` for pure integrity verification without Python object materialization.
- `read_since` preserves the baseline Python behavior where `start_line=0` is used for suffix scans, so line numbers in suffix-only diagnostics are relative to `start_offset`.
- `EventStore._read_since_full` preserves the baseline Python quarantine filter (`(q.parsed.get("seq") or 0) > since.seq`).
- No real or private log data was used during development or testing.
