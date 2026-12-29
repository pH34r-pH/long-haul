# `long-haul-event-scanner`

Rust read-only JSONL event log replay scanner and SHA-256 hash-chain verifier for `long-haul`.

## Build and test

```sh
cargo test --manifest-path rust/event-scanner/Cargo.toml --locked
cargo build --release --manifest-path rust/event-scanner/Cargo.toml --locked
```

## Subcommands

- `info` — print protocol version and backend metadata as JSON.
- `genesis <log_id>` — print SHA-256 genesis hash hex digest.
- `canonical` — read one JSON object from stdin and print exact Python-compatible canonical JSON excluding top-level `event_hash`.
- `hash` — read one JSON object from stdin and print SHA-256 hex digest of its canonical JSON.
- `verify-head <path> --offset <u64> --seq <usize> --hash <hex> --log-id <id>` — reverse-chunk read and verify the head record ending at `--offset`.
- `scan <path> [--display-path <str>] [--start-offset <u64>] [--start-line <usize>] [--no-records] [--anchor <log_id> <seq> <head_hash> <event_count>] [--since <log_id> <seq> <head_hash> <event_count>] [--suffix-from <log_id> <seq> <head_hash> <event_count>]`
- `export <path> [--display-path <str>]` — verify read-only and return verbatim committed JSONL lines (omitting blank lines and torn trailing fragments).

See [`docs/event-scanner-rust.md`](../../docs/event-scanner-rust.md) for architecture, boundary, differential oracle, and limits.
