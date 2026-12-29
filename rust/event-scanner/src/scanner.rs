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

type VerifyOutcome = Result<(IntegrityStatus, Option<ChainCheckpoint>, Option<ScanError>), String>;

struct RecordCtx<'a> {
    path_str: &'a str,
    line: usize,
    offset: u64,
    event_id: Option<String>,
}

impl RecordCtx<'_> {
    fn diag(&self, reason: impl Into<String>) -> VerifyFailure {
        VerifyFailure::Diag(ReplayDiagnostic {
            path: self.path_str.to_string(),
            line: self.line,
            offset: self.offset,
            reason: reason.into(),
            event_id: self.event_id.clone(),
            raw_type: None,
            schema_version: None,
        })
    }
}

fn scan_err(kind: ErrorKind, diagnostic: ReplayDiagnostic) -> Option<ScanError> {
    Some(ScanError { kind, diagnostic })
}

fn replay_corrupted(diagnostic: ReplayDiagnostic) -> VerifyOutcome {
    Ok((
        IntegrityStatus::Corrupted,
        None,
        scan_err(ErrorKind::Replay, diagnostic),
    ))
}

fn verify_failure_outcome(err: VerifyFailure) -> VerifyOutcome {
    match err {
        VerifyFailure::Fallback(reason) => Err(reason),
        VerifyFailure::Diag(diag) => replay_corrupted(diag),
    }
}

fn field_repr(val: Option<&Value>) -> String {
    val.map_or_else(|| "None".to_string(), Value::to_python_str)
}

fn verify_one_chained_record(
    ctx: &RecordCtx<'_>,
    rec: &BTreeMap<String, Value>,
    expected_log_id: Option<&str>,
    expected_seq: usize,
    expected_prev: Option<&str>,
) -> Result<(String, String), VerifyFailure> {
    let rec_log_id = match rec.get("log_id") {
        Some(Value::Str(s)) if !s.is_empty() => s.as_str(),
        _ => return Err(ctx.diag("missing log_id in chained record")),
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
        return Err(ctx.diag(format!("log_id mismatch: expected {log_id}, got {rec_log_id}")));
    }

    let seq_val = rec.get("seq");
    if !seq_val.is_some_and(|v| v.py_eq_usize(expected_seq)) {
        return Err(ctx.diag(format!(
            "sequence mismatch: expected {expected_seq}, got {}",
            field_repr(seq_val)
        )));
    }

    let prev_val = rec.get("prev_hash");
    if !matches!(prev_val, Some(Value::Str(s)) if s == prev_expected) {
        return Err(ctx.diag(format!(
            "prev_hash mismatch at seq {expected_seq}: expected {prev_expected}, got {}",
            field_repr(prev_val)
        )));
    }

    let actual_hash = compute_event_hash(rec).map_err(|err| match err {
        ParseError::UnsupportedEdgeCase(r) | ParseError::Malformed(r) => VerifyFailure::Fallback(r),
    })?;
    let hash_val = rec.get("event_hash");
    if !matches!(hash_val, Some(Value::Str(s)) if s == &actual_hash) {
        return Err(ctx.diag(format!(
            "event_hash mismatch at seq {expected_seq}: expected {actual_hash}, got {}",
            field_repr(hash_val)
        )));
    }

    Ok((log_id.to_string(), actual_hash))
}

fn verify_parsed_line(
    path_str: &str,
    item: &ParsedLine,
    expected_log_id: Option<&str>,
    expected_seq: usize,
    expected_prev: Option<&str>,
) -> Result<(String, String), VerifyFailure> {
    let ctx = RecordCtx {
        path_str,
        line: item.line,
        offset: item.offset,
        event_id: event_id_of(&item.map),
    };
    verify_one_chained_record(&ctx, &item.map, expected_log_id, expected_seq, expected_prev)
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

fn verify_empty_chain(
    path_str: &str,
    anchor: Option<&ChainCheckpoint>,
    since: Option<&ChainCheckpoint>,
) -> VerifyOutcome {
    if anchor.is_some_and(|a| a.seq > 0) {
        return replay_corrupted(ReplayDiagnostic::simple(
            path_str,
            0,
            0,
            "log is empty but trusted anchor requires records",
        ));
    }
    let status = if anchor.is_some() {
        IntegrityStatus::VerifiedAgainstAnchor
    } else {
        IntegrityStatus::LegacyUnverified
    };
    let cp = anchor.cloned();
    let err = since
        .filter(|s| s.seq > 0)
        .map(|_| {
            ScanError {
                kind: ErrorKind::StaleCheckpoint,
                diagnostic: ReplayDiagnostic::simple(
                    path_str,
                    0,
                    0,
                    "log is empty but trusted anchor requires records",
                ),
            }
        });
    Ok((status, cp, err))
}

fn verify_unchained_log(
    path_str: &str,
    anchor: Option<&ChainCheckpoint>,
    since: Option<&ChainCheckpoint>,
) -> VerifyOutcome {
    let diag = || {
        ReplayDiagnostic::simple(
            path_str,
            1,
            0,
            "legacy unchained log cannot satisfy trusted anchor",
        )
    };
    if anchor.is_some() {
        return replay_corrupted(diag());
    }
    let err = since.map(|_| ScanError {
        kind: ErrorKind::StaleCheckpoint,
        diagnostic: diag(),
    });
    Ok((IntegrityStatus::LegacyUnverified, None, err))
}

fn verify_chain_records_internal(
    path_str: &str,
    parsed: &[ParsedLine],
    anchor: Option<&ChainCheckpoint>,
    since: Option<&ChainCheckpoint>,
) -> VerifyOutcome {
    if parsed.is_empty() {
        return verify_empty_chain(path_str, anchor, since);
    }
    if !parsed.iter().any(|p| has_chain_fields(&p.map)) {
        return verify_unchained_log(path_str, anchor, since);
    }

    let track_hashes = anchor.is_some() || since.is_some();
    let mut log_id: Option<String> = None;
    let mut prev_hash: Option<String> = None;
    let mut last_hash = String::new();
    let mut seen_hashes = HashMap::with_capacity(if track_hashes { parsed.len() } else { 0 });

    for (idx, item) in parsed.iter().enumerate() {
        let seq = idx + 1;
        let (id, hash) = match verify_parsed_line(
            path_str,
            item,
            log_id.as_deref(),
            seq,
            prev_hash.as_deref(),
        ) {
            Ok(pair) => pair,
            Err(err) => return verify_failure_outcome(err),
        };
        if track_hashes {
            seen_hashes.insert(seq, hash.clone());
        }
        log_id = Some(id);
        last_hash = hash.clone();
        prev_hash = Some(hash);
    }

    let checkpoint = ChainCheckpoint {
        log_id: log_id.expect("non-empty verified chain has log_id"),
        seq: parsed.len(),
        head_hash: last_hash,
        event_count: parsed.len(),
        offset: None,
    };
    let status = match anchor {
        Some(a) => match verify_anchor(path_str, &checkpoint, &seen_hashes, parsed.len(), a) {
            Ok(s) => s,
            Err(diag) => return replay_corrupted(diag),
        },
        None => IntegrityStatus::LocallyConsistentUnanchored,
    };
    let stale = since.and_then(|s| {
        verify_anchor(path_str, &checkpoint, &seen_hashes, parsed.len(), s)
            .err()
            .and_then(|diag| scan_err(ErrorKind::StaleCheckpoint, diag))
    });
    Ok((status, Some(checkpoint), stale))
}

fn verify_chain_suffix_internal(
    path_str: &str,
    parsed: &[ParsedLine],
    start: &ChainCheckpoint,
) -> VerifyOutcome {
    let mut log_id = start.log_id.clone();
    let mut expected_prev = start.head_hash.clone();
    let mut last_hash = start.head_hash.clone();

    for (idx, item) in parsed.iter().enumerate() {
        let seq = start.seq + idx + 1;
        let (id, hash) = match verify_parsed_line(
            path_str,
            item,
            Some(&log_id),
            seq,
            Some(&expected_prev),
        ) {
            Ok(pair) => pair,
            Err(err) => return verify_failure_outcome(err),
        };
        log_id = id;
        last_hash = hash.clone();
        expected_prev = hash;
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

struct LineSpan {
    line_no: usize,
    offset: u64,
    end_offset: u64,
    is_last: bool,
}

enum LineOutcome {
    Blank,
    Parsed(Option<ScannedRecord>, ParsedLine),
    Fallback(String),
    IncompleteTail(ReplayDiagnostic),
    ParseError(ReplayDiagnostic),
}

fn parse_jsonl_line(
    display_path: &str,
    span: LineSpan,
    raw: &[u8],
    include_records: bool,
) -> LineOutcome {
    let ended_with_newline = raw.ends_with(b"\n");
    let decoded = String::from_utf8_lossy(raw);
    let text_slice = decoded.trim_end_matches(['\r', '\n']);

    if is_python_blank(text_slice) {
        return LineOutcome::Blank;
    }
    let value = match parse_json(text_slice) {
        Ok(v) => v,
        Err(ParseError::UnsupportedEdgeCase(reason)) => return LineOutcome::Fallback(reason),
        Err(ParseError::Malformed(msg)) => {
            let diag = ReplayDiagnostic::simple(
                display_path,
                span.line_no,
                span.offset,
                format!("malformed JSON: {msg}"),
            );
            return if span.is_last && !ended_with_newline {
                LineOutcome::IncompleteTail(diag)
            } else {
                LineOutcome::ParseError(diag)
            };
        }
    };
    let Value::Object(map) = value else {
        return LineOutcome::ParseError(ReplayDiagnostic::simple(
            display_path,
            span.line_no,
            span.offset,
            "event record must be a JSON object",
        ));
    };
    let rec = include_records.then(|| ScannedRecord {
        line: span.line_no,
        offset: span.offset,
        end_offset: span.end_offset,
        text: text_slice.to_string(),
        ended_with_newline,
        is_last: span.is_last,
        seq: None,
    });
    let parsed = ParsedLine {
        line: span.line_no,
        offset: span.offset,
        map,
    };
    LineOutcome::Parsed(rec, parsed)
}

fn scan_missing_file(display_path: &str, options: &ScanOptions) -> ScanOutput {
    let empty: Vec<ParsedLine> = Vec::new();
    match verify_chain_records_internal(
        display_path,
        &empty,
        options.anchor.as_ref(),
        options.since.as_ref(),
    ) {
        Ok((status, checkpoint, chain_error)) => ScanOutput {
            integrity_status: status,
            checkpoint,
            incomplete_tail: None,
            end_offset: None,
            parse_error: None,
            chain_error,
            records: Vec::new(),
            fallback_reason: None,
            record_count: 0,
        },
        Err(reason) => ScanOutput::fallback(reason),
    }
}

fn attach_checkpoint_offset(
    checkpoint: &mut Option<ChainCheckpoint>,
    options: &ScanOptions,
    record_count: usize,
    end_offset: Option<u64>,
) {
    let Some(ref mut cp) = checkpoint else {
        return;
    };
    if options.suffix_from.is_some() {
        let start_off = options.start_offset;
        cp.offset = Some(end_offset.filter(|&end| end > start_off).unwrap_or(start_off));
    } else if record_count > 0 {
        if let Some(end) = end_offset {
            cp.offset = Some(end);
        }
    }
}

struct ReadLinesState {
    parsed: Vec<ParsedLine>,
    records: Vec<ScannedRecord>,
    incomplete_tail: Option<ReplayDiagnostic>,
    parse_error: Option<ReplayDiagnostic>,
    end_offset: Option<u64>,
    fallback_reason: Option<String>,
}

fn read_jsonl_lines(
    reader: &mut BufReader<File>,
    file_size: u64,
    display_path: &str,
    options: &ScanOptions,
) -> io::Result<ReadLinesState> {
    let mut state = ReadLinesState {
        parsed: Vec::new(),
        records: Vec::new(),
        incomplete_tail: None,
        parse_error: None,
        end_offset: None,
        fallback_reason: None,
    };
    let mut pos = options.start_offset;
    let mut line_no = options.start_line;
    let mut raw = Vec::with_capacity(512);

    loop {
        raw.clear();
        let bytes_read = reader.read_until(b'\n', &mut raw)?;
        if bytes_read == 0 {
            break;
        }
        let span = LineSpan {
            line_no: {
                line_no += 1;
                line_no
            },
            offset: pos,
            end_offset: {
                pos = pos.saturating_add(bytes_read as u64);
                pos
            },
            is_last: pos >= file_size,
        };
        match parse_jsonl_line(display_path, span, &raw, options.include_records) {
            LineOutcome::Blank => state.end_offset = Some(pos),
            LineOutcome::Parsed(rec, item) => {
                if let Some(r) = rec {
                    state.records.push(r);
                }
                state.parsed.push(item);
                state.end_offset = Some(pos);
            }
            LineOutcome::Fallback(reason) => {
                state.fallback_reason = Some(reason);
                break;
            }
            LineOutcome::IncompleteTail(diag) => {
                state.incomplete_tail = Some(diag);
                break;
            }
            LineOutcome::ParseError(diag) => {
                state.parse_error = Some(diag);
                break;
            }
        }
    }
    Ok(state)
}

/// Read-only JSONL replay scan and hash-chain verification matching `EventStore._scan_unlocked`
/// and `verify_chain_records` / `verify_chain_suffix`.
pub fn scan_file(path: &Path, display_path: &str, options: &ScanOptions) -> io::Result<ScanOutput> {
    if !path.exists() {
        return Ok(scan_missing_file(display_path, options));
    }
    let file = File::open(path)?;
    let file_size = file.metadata()?.len();
    let mut reader = BufReader::with_capacity(64 * 1024, file);
    if options.start_offset > 0 {
        reader.seek(SeekFrom::Start(options.start_offset))?;
    }

    let state = read_jsonl_lines(&mut reader, file_size, display_path, options)?;
    if let Some(reason) = state.fallback_reason {
        return Ok(ScanOutput::fallback(reason));
    }
    let record_count = state.parsed.len();
    let verify_res = match options.suffix_from {
        Some(ref start) => verify_chain_suffix_internal(display_path, &state.parsed, start),
        None => verify_chain_records_internal(
            display_path,
            &state.parsed,
            options.anchor.as_ref(),
            options.since.as_ref(),
        ),
    };
    let (status, mut checkpoint, chain_error) = match verify_res {
        Ok(tuple) => tuple,
        Err(reason) => return Ok(ScanOutput::fallback(reason)),
    };
    attach_checkpoint_offset(&mut checkpoint, options, record_count, state.end_offset);

    Ok(ScanOutput {
        integrity_status: status,
        checkpoint,
        incomplete_tail: state.incomplete_tail,
        end_offset: state.end_offset,
        parse_error: state.parse_error,
        chain_error,
        records: state.records,
        fallback_reason: None,
        record_count,
    })
}

fn read_line_ending_at(file: &mut File, end: u64) -> Option<Vec<u8>> {
    let file_len = file.metadata().ok()?.len();
    let mut position = end.min(file_len);
    let mut buffer: Vec<u8> = Vec::new();
    while position > 0 {
        let step = HEAD_READ_CHUNK.min(position);
        position -= step;
        file.seek(SeekFrom::Start(position)).ok()?;
        let mut chunk = vec![0u8; step as usize];
        file.read_exact(&mut chunk).ok()?;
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
            return Some(trimmed[nl + 1..].to_vec());
        }
        if position == 0 {
            return Some(trimmed.to_vec());
        }
    }
    Some(Vec::new())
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
    let Ok(mut file) = File::open(path) else {
        return Ok(false);
    };
    let Some(line_bytes) = read_line_ending_at(&mut file, end) else {
        return Ok(false);
    };
    let Ok(text) = std::str::from_utf8(&line_bytes) else {
        return Ok(false);
    };
    let value = match parse_json(text) {
        Ok(v) => v,
        Err(ParseError::UnsupportedEdgeCase(r)) => return Err(r),
        Err(ParseError::Malformed(_)) => return Ok(false),
    };
    let Value::Object(map) = value else {
        return Ok(false);
    };
    let fields_match = map.get("seq").is_some_and(|v| v.py_eq_usize(expected_seq))
        && map.get("log_id").and_then(Value::as_str) == Some(expected_log_id)
        && map.get("event_hash").and_then(Value::as_str) == Some(expected_hash);
    if !fields_match {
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
