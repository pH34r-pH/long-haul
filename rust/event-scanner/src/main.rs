//! CLI entrypoint for `long-haul-event-scanner`.
//!
//! Subcommands:
//!   info
//!   genesis <log_id>
//!   canonical            (reads one JSON object from stdin; writes canonical UTF-8 JSON to stdout)
//!   hash                 (reads one JSON object from stdin; writes SHA-256 hex digest to stdout)
//!   verify-head <path> --offset <u64> --seq <usize> --hash <hex> --log-id <id>
//!   scan <path> [--display-path <str>] [--start-offset <u64>] [--start-line <usize>]
//!               [--no-records] [--anchor <log_id> <seq> <head_hash> <event_count>]
//!               [--since <log_id> <seq> <head_hash> <event_count>]
//!               [--suffix-from <log_id> <seq> <head_hash> <event_count>]
//!   export <path> [--display-path <str>]
//!
//! Exit codes:
//!   0 = completed cleanly (inspect JSON `status` field for ok / error / unsupported_edge_case)
//!   2 = invalid invocation / I/O failure

use std::env;
use std::io::{self, Read, Write};
use std::path::Path;
use std::process::ExitCode;

use long_haul_event_scanner::json::{canonical_event_json, parse_json, push_json_string, ParseError, Value};
use long_haul_event_scanner::scanner::{
    compute_event_hash, export_jsonl, genesis_hash, scan_file, verify_head_record,
    ChainCheckpoint, ReplayDiagnostic, ScanOptions, ScanOutput, PROTOCOL_VERSION,
};

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let result = run(&args);
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(msg) => {
            let _ = writeln!(io::stderr(), "long-haul-event-scanner: {msg}");
            ExitCode::from(2)
        }
    }
}

fn run(args: &[String]) -> Result<(), String> {
    let Some(cmd) = args.first().map(String::as_str) else {
        return Err("missing subcommand (expected: info, genesis, canonical, hash, verify-head, scan, export)".to_string());
    };
    let rest = &args[1..];
    match cmd {
        "info" => {
            let out = format!(
                "{{\"protocol_version\":{PROTOCOL_VERSION},\"version\":\"{}\",\"backend\":\"rust\"}}\n",
                env!("CARGO_PKG_VERSION")
            );
            write_stdout(out.as_bytes())
        }
        "genesis" => {
            let [log_id] = rest else {
                return Err("usage: genesis <log_id>".to_string());
            };
            let digest = genesis_hash(log_id);
            write_stdout(format!("{digest}\n").as_bytes())
        }
        "canonical" => {
            let input = read_stdin_utf8()?;
            match parse_json(&input) {
                Ok(Value::Object(map)) => match canonical_event_json(&map) {
                    Ok(canon) => write_stdout(format!(
                        "{{\"status\":\"ok\",\"canonical\":{}}}\n",
                        json_str(&canon)
                    ).as_bytes()),
                    Err(ParseError::UnsupportedEdgeCase(r)) | Err(ParseError::Malformed(r)) => {
                        write_stdout(format!(
                            "{{\"status\":\"unsupported_edge_case\",\"fallback_reason\":{}}}\n",
                            json_str(&r)
                        ).as_bytes())
                    }
                },
                Ok(_) => write_stdout(b"{\"status\":\"error\",\"error\":\"event record must be a JSON object\"}\n"),
                Err(ParseError::UnsupportedEdgeCase(r)) => write_stdout(format!(
                    "{{\"status\":\"unsupported_edge_case\",\"fallback_reason\":{}}}\n",
                    json_str(&r)
                ).as_bytes()),
                Err(ParseError::Malformed(r)) => write_stdout(format!(
                    "{{\"status\":\"error\",\"error\":{}}}\n",
                    json_str(&format!("malformed JSON: {r}"))
                ).as_bytes()),
            }
        }
        "hash" => {
            let input = read_stdin_utf8()?;
            match parse_json(&input) {
                Ok(Value::Object(map)) => match compute_event_hash(&map) {
                    Ok(digest) => write_stdout(format!(
                        "{{\"status\":\"ok\",\"hash\":{}}}\n",
                        json_str(&digest)
                    ).as_bytes()),
                    Err(ParseError::UnsupportedEdgeCase(r)) | Err(ParseError::Malformed(r)) => {
                        write_stdout(format!(
                            "{{\"status\":\"unsupported_edge_case\",\"fallback_reason\":{}}}\n",
                            json_str(&r)
                        ).as_bytes())
                    }
                },
                Ok(_) => write_stdout(b"{\"status\":\"error\",\"error\":\"event record must be a JSON object\"}\n"),
                Err(ParseError::UnsupportedEdgeCase(r)) => write_stdout(format!(
                    "{{\"status\":\"unsupported_edge_case\",\"fallback_reason\":{}}}\n",
                    json_str(&r)
                ).as_bytes()),
                Err(ParseError::Malformed(r)) => write_stdout(format!(
                    "{{\"status\":\"error\",\"error\":{}}}\n",
                    json_str(&format!("malformed JSON: {r}"))
                ).as_bytes()),
            }
        }
        "verify-head" => run_verify_head(rest),
        "scan" => run_scan(rest),
        "export" => run_export(rest),
        other => Err(format!("unknown subcommand: {other}")),
    }
}

fn parse_checkpoint(args: &[String], idx: &mut usize, flag: &str) -> Result<ChainCheckpoint, String> {
    if *idx + 4 >= args.len() {
        return Err(format!("{flag} requires 4 arguments: <log_id> <seq> <head_hash> <event_count>"));
    }
    let log_id = args[*idx + 1].clone();
    let seq: usize = args[*idx + 2]
        .parse()
        .map_err(|_| format!("{flag}: invalid seq"))?;
    let head_hash = args[*idx + 3].clone();
    let event_count: usize = args[*idx + 4]
        .parse()
        .map_err(|_| format!("{flag}: invalid event_count"))?;
    *idx += 5;
    Ok(ChainCheckpoint {
        log_id,
        seq,
        head_hash,
        event_count,
        offset: None,
    })
}

fn run_verify_head(args: &[String]) -> Result<(), String> {
    let Some(path) = args.first() else {
        return Err("usage: verify-head <path> --offset <u64> --seq <usize> --hash <hex> --log-id <id>".to_string());
    };
    let mut offset: Option<u64> = None;
    let mut seq: Option<usize> = None;
    let mut hash: Option<String> = None;
    let mut log_id: Option<String> = None;
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--offset" if i + 1 < args.len() => {
                offset = Some(args[i + 1].parse().map_err(|_| "invalid --offset".to_string())?);
                i += 2;
            }
            "--seq" if i + 1 < args.len() => {
                seq = Some(args[i + 1].parse().map_err(|_| "invalid --seq".to_string())?);
                i += 2;
            }
            "--hash" if i + 1 < args.len() => {
                hash = Some(args[i + 1].clone());
                i += 2;
            }
            "--log-id" if i + 1 < args.len() => {
                log_id = Some(args[i + 1].clone());
                i += 2;
            }
            flag => return Err(format!("unknown argument for verify-head: {flag}")),
        }
    }
    let (Some(offset), Some(seq), Some(hash), Some(log_id)) = (offset, seq, hash, log_id) else {
        return Err("verify-head requires --offset, --seq, --hash, and --log-id".to_string());
    };
    match verify_head_record(Path::new(path), offset, seq, &hash, &log_id) {
        Ok(matched) => write_stdout(
            format!("{{\"protocol_version\":{PROTOCOL_VERSION},\"status\":\"ok\",\"matched\":{matched}}}\n").as_bytes()
        ),
        Err(reason) => write_stdout(
            format!(
                "{{\"protocol_version\":{PROTOCOL_VERSION},\"status\":\"unsupported_edge_case\",\"fallback_reason\":{}}}\n",
                json_str(&reason)
            ).as_bytes()
        ),
    }
}

fn run_scan(args: &[String]) -> Result<(), String> {
    let Some(path) = args.first() else {
        return Err("usage: scan <path> [options]".to_string());
    };
    let mut display_path = path.clone();
    let mut options = ScanOptions::default();
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--display-path" if i + 1 < args.len() => {
                display_path = args[i + 1].clone();
                i += 2;
            }
            "--start-offset" if i + 1 < args.len() => {
                options.start_offset = args[i + 1].parse().map_err(|_| "invalid --start-offset".to_string())?;
                i += 2;
            }
            "--start-line" if i + 1 < args.len() => {
                options.start_line = args[i + 1].parse().map_err(|_| "invalid --start-line".to_string())?;
                i += 2;
            }
            "--no-records" => {
                options.include_records = false;
                i += 1;
            }
            "--anchor" => {
                options.anchor = Some(parse_checkpoint(args, &mut i, "--anchor")?);
            }
            "--since" => {
                options.since = Some(parse_checkpoint(args, &mut i, "--since")?);
            }
            "--suffix-from" => {
                options.suffix_from = Some(parse_checkpoint(args, &mut i, "--suffix-from")?);
            }
            flag => return Err(format!("unknown argument for scan: {flag}")),
        }
    }
    let output = scan_file(Path::new(path), &display_path, &options)
        .map_err(|e| format!("failed to scan {path}: {e}"))?;
    let json = encode_scan_output(&output);
    write_stdout(json.as_bytes())
}

fn run_export(args: &[String]) -> Result<(), String> {
    let Some(path) = args.first() else {
        return Err("usage: export <path> [--display-path <str>]".to_string());
    };
    let mut display_path = path.clone();
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--display-path" if i + 1 < args.len() => {
                display_path = args[i + 1].clone();
                i += 2;
            }
            flag => return Err(format!("unknown argument for export: {flag}")),
        }
    }
    match export_jsonl(Path::new(path), &display_path).map_err(|e| format!("failed to export {path}: {e}"))? {
        Ok(text) => {
            let mut out = String::with_capacity(text.len() + 96);
            out.push_str("{\"protocol_version\":");
            out.push_str(&PROTOCOL_VERSION.to_string());
            out.push_str(",\"status\":\"ok\",\"text\":");
            push_json_string(&mut out, &text);
            out.push_str("}\n");
            write_stdout(out.as_bytes())
        }
        Err(scan) => {
            let json = encode_scan_output(&scan);
            write_stdout(json.as_bytes())
        }
    }
}

fn json_str(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    push_json_string(&mut out, s);
    out
}

fn push_diagnostic(out: &mut String, d: &ReplayDiagnostic) {
    out.push_str("{\"path\":");
    push_json_string(out, &d.path);
    out.push_str(",\"line\":");
    out.push_str(&d.line.to_string());
    out.push_str(",\"offset\":");
    out.push_str(&d.offset.to_string());
    out.push_str(",\"reason\":");
    push_json_string(out, &d.reason);
    out.push_str(",\"event_id\":");
    match &d.event_id {
        Some(v) => push_json_string(out, v),
        None => out.push_str("null"),
    }
    out.push_str(",\"raw_type\":");
    match &d.raw_type {
        Some(v) => push_json_string(out, v),
        None => out.push_str("null"),
    }
    out.push_str(",\"schema_version\":");
    match d.schema_version {
        Some(v) => out.push_str(&v.to_string()),
        None => out.push_str("null"),
    }
    out.push('}');
}

fn push_checkpoint(out: &mut String, cp: &ChainCheckpoint) {
    out.push_str("{\"log_id\":");
    push_json_string(out, &cp.log_id);
    out.push_str(",\"seq\":");
    out.push_str(&cp.seq.to_string());
    out.push_str(",\"head_hash\":");
    push_json_string(out, &cp.head_hash);
    out.push_str(",\"event_count\":");
    out.push_str(&cp.event_count.to_string());
    out.push_str(",\"offset\":");
    match cp.offset {
        Some(v) => out.push_str(&v.to_string()),
        None => out.push_str("null"),
    }
    out.push('}');
}

fn encode_scan_output(output: &ScanOutput) -> String {
    let mut out = String::with_capacity(256 + output.records.len() * 128);
    out.push_str("{\"protocol_version\":");
    out.push_str(&PROTOCOL_VERSION.to_string());
    out.push_str(",\"status\":");
    if output.fallback_reason.is_some() {
        out.push_str("\"unsupported_edge_case\"");
    } else if output.parse_error.is_some() || output.chain_error.is_some() {
        out.push_str("\"error\"");
    } else {
        out.push_str("\"ok\"");
    }
    out.push_str(",\"fallback_reason\":");
    match &output.fallback_reason {
        Some(r) => push_json_string(&mut out, r),
        None => out.push_str("null"),
    }
    out.push_str(",\"integrity_status\":\"");
    out.push_str(output.integrity_status.as_str());
    out.push_str("\",\"checkpoint\":");
    match &output.checkpoint {
        Some(cp) => push_checkpoint(&mut out, cp),
        None => out.push_str("null"),
    }
    out.push_str(",\"incomplete_tail\":");
    match &output.incomplete_tail {
        Some(d) => push_diagnostic(&mut out, d),
        None => out.push_str("null"),
    }
    out.push_str(",\"end_offset\":");
    match output.end_offset {
        Some(v) => out.push_str(&v.to_string()),
        None => out.push_str("null"),
    }
    out.push_str(",\"record_count\":");
    out.push_str(&output.record_count.to_string());
    out.push_str(",\"parse_error\":");
    match &output.parse_error {
        Some(d) => push_diagnostic(&mut out, d),
        None => out.push_str("null"),
    }
    out.push_str(",\"chain_error\":");
    match &output.chain_error {
        Some(e) => {
            out.push_str("{\"kind\":\"");
            out.push_str(e.kind.as_str());
            out.push_str("\",\"diagnostic\":");
            push_diagnostic(&mut out, &e.diagnostic);
            out.push('}');
        }
        None => out.push_str("null"),
    }
    out.push_str(",\"records\":[");
    for (i, rec) in output.records.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        out.push_str("{\"l\":");
        out.push_str(&rec.line.to_string());
        out.push_str(",\"o\":");
        out.push_str(&rec.offset.to_string());
        out.push_str(",\"e\":");
        out.push_str(&rec.end_offset.to_string());
        out.push_str(",\"n\":");
        out.push_str(if rec.ended_with_newline { "true" } else { "false" });
        out.push_str(",\"z\":");
        out.push_str(if rec.is_last { "true" } else { "false" });
        out.push_str(",\"t\":");
        push_json_string(&mut out, &rec.text);
        out.push('}');
    }
    out.push_str("]}\n");
    out
}

fn read_stdin_utf8() -> Result<String, String> {
    let mut buf = Vec::new();
    io::stdin()
        .read_to_end(&mut buf)
        .map_err(|e| format!("failed to read stdin: {e}"))?;
    String::from_utf8(buf).map_err(|e| format!("stdin is not valid UTF-8: {e}"))
}

fn write_stdout(data: &[u8]) -> Result<(), String> {
    let mut out = io::stdout().lock();
    out.write_all(data)
        .map_err(|e| format!("failed to write stdout: {e}"))?;
    out.flush().map_err(|e| format!("failed to flush stdout: {e}"))
}
