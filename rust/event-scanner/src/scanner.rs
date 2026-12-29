//! Read-only JSONL event log framing, replay scanning, hash-chain verification, and export.

use std::collections::{BTreeMap, HashMap};
use std::fs::File;
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom};
use std::path::Path;

use crate::json::{
    canonical_event_json, is_python_blank, parse_json, ParseError, Value,
};
use crate::sha256::sha256_hex;

pub const PROTOCOL_VERSION: u32 = 1;
const HEAD_READ_CHUNK: u64 = 65_536;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReplayDiagnostic {
    pub path: String,
    pub line: usize,
    pub offset: u64,
    pub reason: String,
    pub event_id: Option<String>,
    pub raw_type: Option<String>,
    pub schema_version: Option<i128>,
}

impl ReplayDiagnostic {
    #[must_use]
    pub fn simple(path: &str, line: usize, offset: u64, reason: impl Into<String>) -> Self {
        Self {
            path: path.to_string(),
            line,
            offset,
            reason: reason.into(),
            event_id: None,
            raw_type: None,
            schema_version: None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IntegrityStatus {
    VerifiedAgainstAnchor,
    LocallyConsistentUnanchored,
    LegacyUnverified,
    Corrupted,
}

impl IntegrityStatus {
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::VerifiedAgainstAnchor => "verified_against_anchor",
            Self::LocallyConsistentUnanchored => "locally_consistent_unanchored",
            Self::LegacyUnverified => "legacy_unverified",
            Self::Corrupted => "corrupted",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ChainCheckpoint {
    pub log_id: String,
    pub seq: usize,
    pub head_hash: String,
    pub event_count: usize,
    pub offset: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScannedRecord {
    pub line: usize,
    pub offset: u64,
    pub end_offset: u64,
    pub text: String,
    pub ended_with_newline: bool,
    pub is_last: bool,
    pub seq: Option<usize>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorKind {
    Replay,
    StaleCheckpoint,
}

impl ErrorKind {
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Replay => "replay",
            Self::StaleCheckpoint => "stale_checkpoint",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScanError {
    pub kind: ErrorKind,
    pub diagnostic: ReplayDiagnostic,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScanOptions {
    pub start_offset: u64,
    pub start_line: usize,
    pub include_records: bool,
    pub anchor: Option<ChainCheckpoint>,
    pub since: Option<ChainCheckpoint>,
    pub suffix_from: Option<ChainCheckpoint>,
}

impl Default for ScanOptions {
    fn default() -> Self {
        Self {
            start_offset: 0,
            start_line: 0,
            include_records: true,
            anchor: None,
            since: None,
            suffix_from: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScanOutput {
    pub integrity_status: IntegrityStatus,
    pub checkpoint: Option<ChainCheckpoint>,
    pub incomplete_tail: Option<ReplayDiagnostic>,
    pub end_offset: Option<u64>,
    pub parse_error: Option<ReplayDiagnostic>,
    pub chain_error: Option<ScanError>,
    pub records: Vec<ScannedRecord>,
    pub fallback_reason: Option<String>,
    pub record_count: usize,
}

impl ScanOutput {
    fn fallback(reason: String) -> Self {
        Self {
            integrity_status: IntegrityStatus::LegacyUnverified,
            checkpoint: None,
            incomplete_tail: None,
            end_offset: None,
            parse_error: None,
            chain_error: None,
            records: Vec::new(),
            fallback_reason: Some(reason),
            record_count: 0,
        }
    }
}

#[must_use]
pub fn genesis_hash(log_id: &str) -> String {
    let mut input = String::with_capacity("long-haul-event-genesis-v1:".len() + log_id.len());
    input.push_str("long-haul-event-genesis-v1:");
    input.push_str(log_id);
    sha256_hex(input.as_bytes())
}

pub fn compute_event_hash(map: &BTreeMap<String, Value>) -> Result<String, ParseError> {
    let canonical = canonical_event_json(map)?;
    Ok(sha256_hex(canonical.as_bytes()))
}

struct ParsedLine {
    line: usize,
    offset: u64,
    map: BTreeMap<String, Value>,
}

fn event_id_of(map: &BTreeMap<String, Value>) -> Option<String> {
    match map.get("id") {
        None | Some(Value::Null) => None,
        Some(v) => Some(v.to_python_str()),
    }
}

fn has_chain_fields(map: &BTreeMap<String, Value>) -> bool {
    let is_present = |key: &str| matches!(map.get(key), Some(v) if !v.is_null());
    is_present("event_hash") || is_present("seq") || is_present("prev_hash")
}

fn verify_one_chained_record(
    path_str: &str,
    line_no: usize,
    offset: u64,
    rec: &BTreeMap<String, Value>,
    expected_log_id: Option<&str>,
    expected_seq: usize,
    expected_prev: Option<&str>,
) -> Result<(String, String), VerifyFailure> {
    let event_id = event_id_of(rec);
    let rec_log_id = match rec.get("log_id") {
        Some(Value::Str(s)) if !s.is_empty() => s.as_str(),
        _ => {
            return Err(VerifyFailure::Diag(ReplayDiagnostic {
                path: path_str.to_string(),
                line: line_no,
                offset,
                reason: "missing log_id in chained record".to_string(),
                event_id,
                raw_type: None,
                schema_version: None,
            }));
        }
    };

    let log_id = expected_log_id.unwrap_or(rec_log_id);
    let owned_genesis;
    let prev_expected = match expected_log_id {
        None => {
            owned_genesis = genesis_hash(log_id);
            owned_genesis.as_str()
        }
        Some(_) => expected_prev.unwrap_or(""),
    };

    if rec_log_id != log_id {
        return Err(VerifyFailure::Diag(ReplayDiagnostic {
            path: path_str.to_string(),
            line: line_no,
            offset,
            reason: format!("log_id mismatch: expected {log_id}, got {rec_log_id}"),
            event_id,
            raw_type: None,
            schema_version: None,
        }));
    }

    let seq_val = rec.get("seq");
    let seq_ok = seq_val.is_some_and(|v| v.py_eq_usize(expected_seq));
    if !seq_ok {
        let got = seq_val.map_or_else(|| "None".to_string(), Value::to_python_str);
        return Err(VerifyFailure::Diag(ReplayDiagnostic {
            path: path_str.to_string(),
            line: line_no,
            offset,
            reason: format!("sequence mismatch: expected {expected_seq}, got {got}"),
            event_id,
            raw_type: None,
            schema_version: None,
        }));
    }

    let prev_val = rec.get("prev_hash");
    let prev_ok = matches!(prev_val, Some(Value::Str(s)) if s == prev_expected);
    if !prev_ok {
        let got = prev_val.map_or_else(|| "None".to_string(), Value::to_python_str);
        return Err(VerifyFailure::Diag(ReplayDiagnostic {
            path: path_str.to_string(),
            line: line_no,
            offset,
            reason: format!(
                "prev_hash mismatch at seq {expected_seq}: expected {prev_expected}, got {got}"
            ),
            event_id,
            raw_type: None,
            schema_version: None,
        }));
    }

    let actual_hash = compute_event_hash(rec).map_err(|err| match err {
        ParseError::UnsupportedEdgeCase(r) => VerifyFailure::Fallback(r),
        ParseError::Malformed(r) => VerifyFailure::Fallback(r),
    })?;
    let hash_val = rec.get("event_hash");
    let hash_ok = matches!(hash_val, Some(Value::Str(s)) if s == &actual_hash);
    if !hash_ok {
        let got = hash_val.map_or_else(|| "None".to_string(), Value::to_python_str);
        return Err(VerifyFailure::Diag(ReplayDiagnostic {
            path: path_str.to_string(),
            line: line_no,
            offset,
            reason: format!(
                "event_hash mismatch at seq {expected_seq}: expected {actual_hash}, got {got}"
            ),
            event_id,
            raw_type: None,
            schema_version: None,
        }));
    }

    Ok((log_id.to_string(), actual_hash))
}

enum VerifyFailure {
    Diag(ReplayDiagnostic),
    Fallback(String),
}

fn verify_anchor(
    path_str: &str,
    checkpoint: &ChainCheckpoint,
    seen_hashes: &HashMap<usize, String>,
    record_count: usize,
    anchor: &ChainCheckpoint,
) -> Result<IntegrityStatus, ReplayDiagnostic> {
    if anchor.log_id != checkpoint.log_id {
        return Err(ReplayDiagnostic::simple(
            path_str,
            1,
            0,
            format!(
                "anchor log_id mismatch: expected {}, got {}",
                anchor.log_id, checkpoint.log_id
            ),
        ));
    }
    if checkpoint.seq < anchor.seq {
        return Err(ReplayDiagnostic::simple(
            path_str,
            record_count,
            0,
            format!(
                "log truncated/rolled back: head seq {} < anchor seq {}",
                checkpoint.seq, anchor.seq
            ),
        ));
    }
    if seen_hashes.get(&anchor.seq).map(String::as_str) != Some(anchor.head_hash.as_str()) {
        return Err(ReplayDiagnostic::simple(
            path_str,
            anchor.seq,
            0,
            format!(
                "anchor hash mismatch at seq {}: history rewritten",
                anchor.seq
            ),
        ));
    }
    Ok(IntegrityStatus::VerifiedAgainstAnchor)
}

fn verify_chain_records_internal(
    path_str: &str,
    parsed: &[ParsedLine],
    anchor: Option<&ChainCheckpoint>,
    since: Option<&ChainCheckpoint>,
) -> Result<(IntegrityStatus, Option<ChainCheckpoint>, Option<ScanError>), String> {
    if parsed.is_empty() {
        if let Some(a) = anchor {
            if a.seq > 0 {
                return Ok((
                    IntegrityStatus::Corrupted,
                    None,
                    Some(ScanError {
                        kind: ErrorKind::Replay,
                        diagnostic: ReplayDiagnostic::simple(
                            path_str,
                            0,
                            0,
                            "log is empty but trusted anchor requires records",
                        ),
                    }),
                ));
            }
        }
        let status = if anchor.is_some() {
            IntegrityStatus::VerifiedAgainstAnchor
        } else {
            IntegrityStatus::LegacyUnverified
        };
        let cp = anchor.cloned();
        if let Some(s) = since {
            if s.seq > 0 {
                return Ok((
                    status,
                    cp,
                    Some(ScanError {
                        kind: ErrorKind::StaleCheckpoint,
                        diagnostic: ReplayDiagnostic::simple(
                            path_str,
                            0,
                            0,
                            "log is empty but trusted anchor requires records",
                        ),
                    }),
                ));
            }
        }
        return Ok((status, cp, None));
    }

    let chained = parsed.iter().any(|p| has_chain_fields(&p.map));
    if !chained {
        if anchor.is_some() {
            return Ok((
                IntegrityStatus::Corrupted,
                None,
                Some(ScanError {
                    kind: ErrorKind::Replay,
                    diagnostic: ReplayDiagnostic::simple(
                        path_str,
                        1,
                        0,
                        "legacy unchained log cannot satisfy trusted anchor",
                    ),
                }),
            ));
        }
        if since.is_some() {
            return Ok((
                IntegrityStatus::LegacyUnverified,
                None,
                Some(ScanError {
                    kind: ErrorKind::StaleCheckpoint,
                    diagnostic: ReplayDiagnostic::simple(
                        path_str,
                        1,
                        0,
                        "legacy unchained log cannot satisfy trusted anchor",
                    ),
                }),
            ));
        }
        return Ok((IntegrityStatus::LegacyUnverified, None, None));
    }

    let mut log_id: Option<String> = None;
    let mut prev_hash: Option<String> = None;
    let mut last_hash = String::new();
    let mut seen_hashes = HashMap::with_capacity(if anchor.is_some() || since.is_some() {
        parsed.len()
    } else {
        0
    });
    let track_hashes = anchor.is_some() || since.is_some();

    for (idx, item) in parsed.iter().enumerate() {
        let seq = idx + 1;
        match verify_one_chained_record(
            path_str,
            item.line,
            item.offset,
            &item.map,
            log_id.as_deref(),
            seq,
            prev_hash.as_deref(),
        ) {
            Ok((id, hash)) => {
                if track_hashes {
                    seen_hashes.insert(seq, hash.clone());
                }
                log_id = Some(id);
                last_hash = hash.clone();
                prev_hash = Some(hash);
            }
            Err(VerifyFailure::Fallback(reason)) => return Err(reason),
            Err(VerifyFailure::Diag(diag)) => {
                return Ok((
                    IntegrityStatus::Corrupted,
                    None,
                    Some(ScanError {
                        kind: ErrorKind::Replay,
                        diagnostic: diag,
                    }),
                ));
            }
        }
    }

    let checkpoint = ChainCheckpoint {
        log_id: log_id.expect("non-empty verified chain has log_id"),
        seq: parsed.len(),
        head_hash: last_hash,
        event_count: parsed.len(),
        offset: None,
    };

    let status = if let Some(a) = anchor {
        match verify_anchor(path_str, &checkpoint, &seen_hashes, parsed.len(), a) {
            Ok(s) => s,
            Err(diag) => {
                return Ok((
                    IntegrityStatus::Corrupted,
                    None,
                    Some(ScanError {
                        kind: ErrorKind::Replay,
                        diagnostic: diag,
                    }),
                ));
            }
        }
    } else {
        IntegrityStatus::LocallyConsistentUnanchored
    };

    if let Some(s) = since {
        if let Err(diag) = verify_anchor(path_str, &checkpoint, &seen_hashes, parsed.len(), s) {
            return Ok((
                status,
                Some(checkpoint),
                Some(ScanError {
                    kind: ErrorKind::StaleCheckpoint,
                    diagnostic: diag,
                }),
            ));
        }
    }

    Ok((status, Some(checkpoint), None))
}

fn verify_chain_suffix_internal(
    path_str: &str,
    parsed: &[ParsedLine],
    start: &ChainCheckpoint,
) -> Result<(IntegrityStatus, Option<ChainCheckpoint>, Option<ScanError>), String> {
    let mut log_id = start.log_id.clone();
    let mut expected_prev = start.head_hash.clone();
    let mut last_hash = start.head_hash.clone();

    for (idx, item) in parsed.iter().enumerate() {
        let seq = start.seq + idx + 1;
        match verify_one_chained_record(
            path_str,
            item.line,
            item.offset,
            &item.map,
            Some(&log_id),
            seq,
            Some(&expected_prev),
        ) {
            Ok((id, hash)) => {
                log_id = id;
                last_hash = hash.clone();
                expected_prev = hash;
            }
            Err(VerifyFailure::Fallback(reason)) => return Err(reason),
            Err(VerifyFailure::Diag(diag)) => {
                return Ok((
                    IntegrityStatus::Corrupted,
                    None,
                    Some(ScanError {
                        kind: ErrorKind::Replay,
                        diagnostic: diag,
                    }),
                ));
            }
        }
    }

    let count = start.seq + parsed.len();
    Ok((
        IntegrityStatus::LocallyConsistentUnanchored,
        Some(ChainCheckpoint {
            log_id,
            seq: count,
            head_hash: last_hash,
            event_count: count,
            offset: None,
        }),
        None,
    ))
}

/// Read-only JSONL replay scan and hash-chain verification matching `EventStore._scan_unlocked`
/// and `verify_chain_records` / `verify_chain_suffix`.
pub fn scan_file(path: &Path, display_path: &str, options: &ScanOptions) -> io::Result<ScanOutput> {
    if !path.exists() {
        let empty: Vec<ParsedLine> = Vec::new();
        return match verify_chain_records_internal(
            display_path,
            &empty,
            options.anchor.as_ref(),
            options.since.as_ref(),
        ) {
            Ok((status, checkpoint, chain_error)) => Ok(ScanOutput {
                integrity_status: status,
                checkpoint,
                incomplete_tail: None,
                end_offset: None,
                parse_error: None,
                chain_error,
                records: Vec::new(),
                fallback_reason: None,
                record_count: 0,
            }),
            Err(reason) => Ok(ScanOutput::fallback(reason)),
        };
    }

    let file = File::open(path)?;
    let file_size = file.metadata()?.len();
    let mut reader = BufReader::with_capacity(64 * 1024, file);
    if options.start_offset > 0 {
        reader.seek(SeekFrom::Start(options.start_offset))?;
    }

    let mut pos = options.start_offset;
    let mut line_no = options.start_line;
    let mut raw = Vec::with_capacity(512);
    let mut parsed: Vec<ParsedLine> = Vec::new();
    let mut records: Vec<ScannedRecord> = Vec::new();
    let mut incomplete_tail: Option<ReplayDiagnostic> = None;
    let mut parse_error: Option<ReplayDiagnostic> = None;
    let mut end_offset: Option<u64> = None;

    loop {
        raw.clear();
        let bytes_read = reader.read_until(b'\n', &mut raw)?;
        if bytes_read == 0 {
            break;
        }
        let offset = pos;
        pos = pos.saturating_add(bytes_read as u64);
        line_no += 1;
        let line_end = pos;
        let is_last = line_end >= file_size;
        let ended_with_newline = raw.ends_with(b"\n");

        let decoded = String::from_utf8_lossy(&raw);
        let text_slice = decoded.trim_end_matches(['\r', '\n']);

        if is_python_blank(text_slice) {
            end_offset = Some(line_end);
            continue;
        }

        let value = match parse_json(text_slice) {
            Ok(v) => v,
            Err(ParseError::UnsupportedEdgeCase(reason)) => {
                return Ok(ScanOutput::fallback(reason));
            }
            Err(ParseError::Malformed(msg)) => {
                let diag = ReplayDiagnostic::simple(
                    display_path,
                    line_no,
                    offset,
                    format!("malformed JSON: {msg}"),
                );
                if is_last && !ended_with_newline {
                    incomplete_tail = Some(diag);
                } else {
                    parse_error = Some(diag);
                }
                break;
            }
        };

        let map = match value {
            Value::Object(map) => map,
            _ => {
                parse_error = Some(ReplayDiagnostic::simple(
                    display_path,
                    line_no,
                    offset,
                    "event record must be a JSON object",
                ));
                break;
            }
        };

        if options.include_records {
            records.push(ScannedRecord {
                line: line_no,
                offset,
                end_offset: line_end,
                text: text_slice.to_string(),
                ended_with_newline,
                is_last,
                seq: None,
            });
        }
        parsed.push(ParsedLine {
            line: line_no,
            offset,
            map,
        });
        end_offset = Some(line_end);
    }

    let record_count = parsed.len();
    let verify_res = if let Some(ref start) = options.suffix_from {
        verify_chain_suffix_internal(display_path, &parsed, start)
    } else {
        verify_chain_records_internal(
            display_path,
            &parsed,
            options.anchor.as_ref(),
            options.since.as_ref(),
        )
    };

    let (status, mut checkpoint, chain_error) = match verify_res {
        Ok(tuple) => tuple,
        Err(reason) => return Ok(ScanOutput::fallback(reason)),
    };

    if options.suffix_from.is_some() {
        if let Some(ref mut cp) = checkpoint {
            let start_off = options.start_offset;
            cp.offset = Some(match end_offset {
                Some(end) if end > start_off => end,
                _ => start_off,
            });
        }
    } else if record_count > 0 {
        if let (Some(ref mut cp), Some(end)) = (&mut checkpoint, end_offset) {
            cp.offset = Some(end);
        }
    }

    Ok(ScanOutput {
        integrity_status: status,
        checkpoint,
        incomplete_tail,
        end_offset,
        parse_error,
        chain_error,
        records,
        fallback_reason: None,
        record_count,
    })
}

/// Read the JSON object whose line ends at byte `end` (terminator optional) in 64 KiB
/// backward chunks and verify its chain identity (`seq`, `log_id`, `event_hash`, recomputed hash).
pub fn verify_head_record(
    path: &Path,
    end: u64,
    expected_seq: usize,
    expected_hash: &str,
    expected_log_id: &str,
) -> Result<bool, String> {
    if end == 0 {
        return Ok(false);
    }
    let mut file = match File::open(path) {
        Ok(f) => f,
        Err(_) => return Ok(false),
    };
    let file_len = match file.metadata() {
        Ok(m) => m.len(),
        Err(_) => return Ok(false),
    };
    let mut position = end.min(file_len);
    let mut buffer: Vec<u8> = Vec::new();
    let mut line_bytes: &[u8] = &[];

    while position > 0 {
        let step = HEAD_READ_CHUNK.min(position);
        position -= step;
        if file.seek(SeekFrom::Start(position)).is_err() {
            return Ok(false);
        }
        let mut chunk = vec![0u8; step as usize];
        if file.read_exact(&mut chunk).is_err() {
            return Ok(false);
        }
        if buffer.is_empty() {
            buffer = chunk;
        } else {
            chunk.extend_from_slice(&buffer);
            buffer = chunk;
        }
        let mut trimmed_len = buffer.len();
        while trimmed_len > 0 && matches!(buffer[trimmed_len - 1], b'\r' | b'\n') {
            trimmed_len -= 1;
        }
        let trimmed = &buffer[..trimmed_len];
        if let Some(nl) = trimmed.iter().rposition(|&b| b == b'\n') {
            line_bytes = &trimmed[nl + 1..];
            break;
        }
        line_bytes = trimmed;
    }

    let text = match std::str::from_utf8(line_bytes) {
        Ok(s) => s,
        Err(_) => return Ok(false),
    };
    let value = match parse_json(text) {
        Ok(v) => v,
        Err(ParseError::UnsupportedEdgeCase(r)) => return Err(r),
        Err(ParseError::Malformed(_)) => return Ok(false),
    };
    let map = match value {
        Value::Object(m) => m,
        _ => return Ok(false),
    };
    if !map.get("seq").is_some_and(|v| v.py_eq_usize(expected_seq)) {
        return Ok(false);
    }
    if map.get("log_id").and_then(Value::as_str) != Some(expected_log_id) {
        return Ok(false);
    }
    if map.get("event_hash").and_then(Value::as_str) != Some(expected_hash) {
        return Ok(false);
    }
    let actual = compute_event_hash(&map).map_err(|e| match e {
        ParseError::UnsupportedEdgeCase(r) | ParseError::Malformed(r) => r,
    })?;
    Ok(actual == expected_hash)
}

/// Produce verbatim committed JSONL export (omitting blanks and torn trailing fragments)
/// after verifying the log has no corruption.
pub fn export_jsonl(path: &Path, display_path: &str) -> io::Result<Result<String, ScanOutput>> {
    let options = ScanOptions {
        include_records: true,
        ..ScanOptions::default()
    };
    let scan = scan_file(path, display_path, &options)?;
    if scan.fallback_reason.is_some() || scan.parse_error.is_some() || scan.chain_error.is_some() {
        return Ok(Err(scan));
    }
    let mut out = String::new();
    for rec in &scan.records {
        out.push_str(&rec.text);
        out.push('\n');
    }
    Ok(Ok(out))
}
