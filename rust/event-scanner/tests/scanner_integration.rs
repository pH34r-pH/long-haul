use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};

use long_haul_event_scanner::{
    canonical_event_json, compute_event_hash, export_jsonl, genesis_hash, parse_json, scan_file,
    verify_head_record, ChainCheckpoint, ErrorKind, IntegrityStatus, ScanOptions, Value,
};

static COUNTER: AtomicU64 = AtomicU64::new(0);

fn temp_dir(label: &str) -> PathBuf {
    let id = COUNTER.fetch_add(1, Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!(
        "lh-event-scanner-test-{}-{}-{id}",
        std::process::id(),
        label
    ));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).expect("create temp dir");
    dir
}

fn make_chained_line(
    log_id: &str,
    seq: usize,
    prev_hash: &str,
    event_id: &str,
    event_type: &str,
    payload_json: &str,
) -> (String, String) {
    let raw = format!(
        r#"{{"id":"{event_id}","timestamp":"2026-12-29T12:00:00Z","event_type":"{event_type}","actor":null,"source":null,"payload":{payload_json},"schema_version":1,"log_id":"{log_id}","seq":{seq},"prev_hash":"{prev_hash}"}}"#
    );
    let map = match parse_json(&raw).unwrap() {
        Value::Object(m) => m,
        _ => panic!("expected object"),
    };
    let hash = compute_event_hash(&map).unwrap();
    let mut with_hash = map;
    with_hash.insert("event_hash".to_string(), Value::Str(hash.clone()));
    let mut line = String::new();
    long_haul_event_scanner::json::write_canonical_json(&mut line, &Value::Object(with_hash))
        .unwrap();
    line.push('\n');
    (line, hash)
}

#[test]
fn scans_valid_chained_log_and_verifies_anchor() {
    let dir = temp_dir("valid-chain");
    let path = dir.join("events.jsonl");
    let log_id = "log-alpha";
    let g = genesis_hash(log_id);
    let (l1, h1) = make_chained_line(log_id, 1, &g, "e1", "observation", r#"{"msg":"αβγ😀"}"#);
    let (l2, h2) = make_chained_line(log_id, 2, &h1, "e2", "observation", r#"{"n":42}"#);
    fs::write(&path, format!("{l1}{l2}")).unwrap();

    let display = path.to_string_lossy().to_string();
    let res = scan_file(&path, &display, &ScanOptions::default()).unwrap();
    assert_eq!(res.integrity_status, IntegrityStatus::LocallyConsistentUnanchored);
    assert!(res.parse_error.is_none());
    assert!(res.chain_error.is_none());
    assert!(res.incomplete_tail.is_none());
    assert_eq!(res.records.len(), 2);
    let cp = res.checkpoint.expect("checkpoint");
    assert_eq!(cp.log_id, log_id);
    assert_eq!(cp.seq, 2);
    assert_eq!(cp.head_hash, h2);
    assert_eq!(cp.offset, Some((l1.len() + l2.len()) as u64));

    let anchored = scan_file(
        &path,
        &display,
        &ScanOptions {
            anchor: Some(ChainCheckpoint {
                log_id: log_id.to_string(),
                seq: 1,
                head_hash: h1,
                event_count: 1,
                offset: None,
            }),
            ..ScanOptions::default()
        },
    )
    .unwrap();
    assert_eq!(anchored.integrity_status, IntegrityStatus::VerifiedAgainstAnchor);
    assert!(anchored.chain_error.is_none());

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn detects_torn_tail_interior_corruption_and_exports_committed_prefix() {
    let dir = temp_dir("torn-tail");
    let path = dir.join("events.jsonl");
    let log_id = "log-torn";
    let g = genesis_hash(log_id);
    let (l1, _h1) = make_chained_line(log_id, 1, &g, "e1", "observation", r#"{"n":1}"#);
    fs::write(&path, format!("{l1}{{\"event_type\":\"obser")).unwrap();

    let display = path.to_string_lossy().to_string();
    let res = scan_file(&path, &display, &ScanOptions::default()).unwrap();
    assert!(res.parse_error.is_none());
    assert!(res.chain_error.is_none());
    let tail = res.incomplete_tail.expect("incomplete tail");
    assert_eq!(tail.line, 2);
    assert_eq!(tail.offset, l1.len() as u64);
    assert_eq!(res.records.len(), 1);

    let exported = export_jsonl(&path, &display).unwrap().expect("export ok");
    assert_eq!(exported, l1);

    // Interior malformed JSON must fail closed, never be treated as a torn tail.
    let bad = dir.join("interior.jsonl");
    fs::write(&bad, format!("{l1}{{bad\n{l1}")).unwrap();
    let bad_res = scan_file(&bad, "interior.jsonl", &ScanOptions::default()).unwrap();
    assert!(bad_res.incomplete_tail.is_none());
    let perr = bad_res.parse_error.expect("parse error");
    assert_eq!(perr.line, 2);
    assert_eq!(perr.offset, l1.len() as u64);

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn verifies_large_head_record_across_multiple_chunks() {
    let dir = temp_dir("large-head");
    let path = dir.join("events.jsonl");
    let log_id = "log-large";
    let g = genesis_hash(log_id);
    let big = "x".repeat(200_000);
    let (l1, h1) = make_chained_line(log_id, 1, &g, "e1", "observation", r#"{"n":1}"#);
    let (l2, h2) = make_chained_line(
        log_id,
        2,
        &h1,
        "e2",
        "observation",
        &format!(r#"{{"blob":"{big}"}}"#),
    );
    fs::write(&path, format!("{l1}{l2}")).unwrap();
    let end = (l1.len() + l2.len()) as u64;
    assert_eq!(verify_head_record(&path, end, 2, &h2, log_id), Ok(true));
    assert_eq!(verify_head_record(&path, end, 2, "0".repeat(64).as_str(), log_id), Ok(false));

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn detects_stale_since_checkpoint_and_supports_suffix_verification() {
    let dir = temp_dir("since");
    let path = dir.join("events.jsonl");
    let log_id = "log-since";
    let g = genesis_hash(log_id);
    let (l1, h1) = make_chained_line(log_id, 1, &g, "e1", "observation", r#"{"n":1}"#);
    let (l2, h2) = make_chained_line(log_id, 2, &h1, "e2", "observation", r#"{"n":2}"#);
    fs::write(&path, format!("{l1}{l2}")).unwrap();

    let suffix = scan_file(
        &path,
        "events.jsonl",
        &ScanOptions {
            start_offset: l1.len() as u64,
            suffix_from: Some(ChainCheckpoint {
                log_id: log_id.to_string(),
                seq: 1,
                head_hash: h1.clone(),
                event_count: 1,
                offset: Some(l1.len() as u64),
            }),
            ..ScanOptions::default()
        },
    )
    .unwrap();
    assert!(suffix.chain_error.is_none());
    assert_eq!(suffix.records.len(), 1);
    assert_eq!(suffix.checkpoint.unwrap().head_hash, h2);

    let stale = scan_file(
        &path,
        "events.jsonl",
        &ScanOptions {
            since: Some(ChainCheckpoint {
                log_id: log_id.to_string(),
                seq: 1,
                head_hash: "f".repeat(64),
                event_count: 1,
                offset: None,
            }),
            ..ScanOptions::default()
        },
    )
    .unwrap();
    let err = stale.chain_error.expect("stale error");
    assert_eq!(err.kind, ErrorKind::StaleCheckpoint);
    assert!(err.diagnostic.reason.contains("anchor hash mismatch at seq 1"));

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn canonical_and_cli_roundtrip() {
    let mut map = BTreeMap::new();
    map.insert("event_hash".to_string(), Value::Str("ignored".to_string()));
    map.insert("b".to_string(), Value::Float(1e16));
    map.insert("a".to_string(), Value::Str("ok\n".to_string()));
    assert_eq!(
        canonical_event_json(&map).unwrap(),
        r#"{"a":"ok\n","b":1e+16}"#
    );

    let bin = env!("CARGO_BIN_EXE_long-haul-event-scanner");
    let info = Command::new(bin).arg("info").output().unwrap();
    assert!(info.status.success());
    let stdout = String::from_utf8(info.stdout).unwrap();
    assert!(stdout.contains("\"protocol_version\":1"));
    assert!(stdout.contains("\"backend\":\"rust\""));
}
