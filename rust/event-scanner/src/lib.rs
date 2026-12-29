//! Read-only JSONL event log replay scanner and SHA-256 hash-chain verifier for `long-haul`.

pub mod json;
pub mod scanner;
pub mod sha256;

pub use json::{canonical_event_json, is_python_blank, is_python_whitespace, parse_json, ParseError, Value};
pub use scanner::{
    compute_event_hash, export_jsonl, genesis_hash, scan_file, verify_head_record,
    ChainCheckpoint, ErrorKind, IntegrityStatus, ReplayDiagnostic, ScanError, ScanOptions,
    ScanOutput, ScannedRecord, PROTOCOL_VERSION,
};
pub use sha256::sha256_hex;
