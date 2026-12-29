//! Python-compatible JSON parser, canonical serializer, and string/number helpers.
//!
//! Designed to match Python 3.13 `json.loads` and
//! `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)`
//! byte-for-byte. Rare edge cases that Rust `String` or `allow_nan=False` cannot
//! represent directly (lone UTF-16 surrogates, non-finite floats in hashed records,
//! excessive nesting depth) are surfaced explicitly as `UnsupportedEdgeCase` so the
//! Python oracle handles them with exact exception semantics.

use std::collections::BTreeMap;
use std::fmt::Write as _;

const MAX_NESTING_DEPTH: usize = 512;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NonFinite {
    NaN,
    Infinity,
    NegInfinity,
}

impl NonFinite {
    #[must_use]
    pub fn python_name(self) -> &'static str {
        match self {
            Self::NaN => "nan",
            Self::Infinity => "inf",
            Self::NegInfinity => "-inf",
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    Int(i128),
    BigInt(String),
    Float(f64),
    NonFinite(NonFinite),
    Str(String),
    Array(Vec<Value>),
    Object(BTreeMap<String, Value>),
}

impl Value {
    #[must_use]
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Self::Str(s) => Some(s.as_str()),
            _ => None,
        }
    }

    #[must_use]
    pub fn as_object(&self) -> Option<&BTreeMap<String, Value>> {
        match self {
            Self::Object(map) => Some(map),
            _ => None,
        }
    }

    #[must_use]
    pub fn is_null(&self) -> bool {
        matches!(self, Self::Null)
    }

    /// Python equality against an expected positive integer (`expected` >= 1).
    /// Matches Python's `True == 1`, `False == 0`, `1.0 == 1`.
    #[must_use]
    pub fn py_eq_usize(&self, expected: usize) -> bool {
        match self {
            Self::Int(n) => *n == expected as i128,
            Self::BigInt(s) => s == &expected.to_string(),
            Self::Bool(b) => usize::from(*b) == expected,
            Self::Float(f) => {
                if !f.is_finite() || f.fract() != 0.0 || *f < 0.0 {
                    return false;
                }
                // Check exact integer equality without precision loss.
                let as_u128 = *f as u128;
                (as_u128 as f64) == *f && as_u128 == expected as u128
            }
            _ => false,
        }
    }

    /// Python `str(value)` formatting for diagnostic messages.
    #[must_use]
    pub fn to_python_str(&self) -> String {
        match self {
            Self::Null => "None".to_string(),
            Self::Bool(true) => "True".to_string(),
            Self::Bool(false) => "False".to_string(),
            Self::Int(n) => n.to_string(),
            Self::BigInt(s) => s.clone(),
            Self::Float(f) => format_py_float(*f),
            Self::NonFinite(NonFinite::NaN) => "nan".to_string(),
            Self::NonFinite(NonFinite::Infinity) => "inf".to_string(),
            Self::NonFinite(NonFinite::NegInfinity) => "-inf".to_string(),
            Self::Str(s) => s.clone(),
            Self::Array(items) => {
                let mut out = String::from("[");
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    out.push_str(&item.to_python_repr());
                }
                out.push(']');
                out
            }
            Self::Object(map) => {
                let mut out = String::from("{");
                for (i, (k, v)) in map.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    push_py_quoted_str(&mut out, k);
                    out.push_str(": ");
                    out.push_str(&v.to_python_repr());
                }
                out.push('}');
                out
            }
        }
    }

    #[must_use]
    fn to_python_repr(&self) -> String {
        match self {
            Self::Str(s) => {
                let mut out = String::with_capacity(s.len() + 2);
                push_py_quoted_str(&mut out, s);
                out
            }
            _ => self.to_python_str(),
        }
    }
}

fn push_py_quoted_str(out: &mut String, s: &str) {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c == '\x7f' => {
                let _ = write!(out, "\\x{:02x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ParseError {
    Malformed(String),
    UnsupportedEdgeCase(String),
}

/// Exact Python 3.13 `str.isspace()` predicate.
#[must_use]
pub fn is_python_whitespace(c: char) -> bool {
    matches!(
        c,
        '\u{0009}'..='\u{000d}'
            | '\u{001c}'..='\u{0020}'
            | '\u{0085}'
            | '\u{00a0}'
            | '\u{1680}'
            | '\u{2000}'..='\u{200a}'
            | '\u{2028}'..='\u{2029}'
            | '\u{202f}'
            | '\u{205f}'
            | '\u{3000}'
    )
}

#[must_use]
pub fn is_python_blank(s: &str) -> bool {
    s.chars().all(is_python_whitespace)
}

pub fn parse_json(input: &str) -> Result<Value, ParseError> {
    let mut parser = Parser {
        bytes: input.as_bytes(),
        pos: 0,
        depth: 0,
    };
    parser.skip_ws();
    let value = parser.parse_value()?;
    parser.skip_ws();
    if parser.pos < parser.bytes.len() {
        return Err(ParseError::Malformed("Extra data".to_string()));
    }
    Ok(value)
}

struct Parser<'a> {
    bytes: &'a [u8],
    pos: usize,
    depth: usize,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn skip_ws(&mut self) {
        while let Some(b) = self.peek() {
            match b {
                b' ' | b'\t' | b'\n' | b'\r' => self.pos += 1,
                _ => break,
            }
        }
    }

    fn starts_with(&self, needle: &[u8]) -> bool {
        self.bytes[self.pos..].starts_with(needle)
    }

    fn parse_value(&mut self) -> Result<Value, ParseError> {
        match self.peek() {
            Some(b'{') => self.parse_object(),
            Some(b'[') => self.parse_array(),
            Some(b'"') => self.parse_string().map(Value::Str),
            Some(b't') if self.starts_with(b"true") => {
                self.pos += 4;
                Ok(Value::Bool(true))
            }
            Some(b'f') if self.starts_with(b"false") => {
                self.pos += 5;
                Ok(Value::Bool(false))
            }
            Some(b'n') if self.starts_with(b"null") => {
                self.pos += 4;
                Ok(Value::Null)
            }
            Some(b'N') if self.starts_with(b"NaN") => {
                self.pos += 3;
                Ok(Value::NonFinite(NonFinite::NaN))
            }
            Some(b'I') if self.starts_with(b"Infinity") => {
                self.pos += 8;
                Ok(Value::NonFinite(NonFinite::Infinity))
            }
            Some(b'-') if self.starts_with(b"-Infinity") => {
                self.pos += 9;
                Ok(Value::NonFinite(NonFinite::NegInfinity))
            }
            Some(b'-' | b'0'..=b'9') => self.parse_number(),
            _ => Err(ParseError::Malformed("Expecting value".to_string())),
        }
    }

    fn enter_container(&mut self) -> Result<(), ParseError> {
        if self.depth >= MAX_NESTING_DEPTH {
            return Err(ParseError::UnsupportedEdgeCase("max_nesting_depth".to_string()));
        }
        self.depth += 1;
        Ok(())
    }

    fn parse_object(&mut self) -> Result<Value, ParseError> {
        self.enter_container()?;
        self.pos += 1; // '{'
        let mut map = BTreeMap::new();
        self.skip_ws();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(Value::Object(map));
        }
        loop {
            if self.peek() != Some(b'"') {
                return Err(ParseError::Malformed(
                    "Expecting property name enclosed in double quotes".to_string(),
                ));
            }
            let key = self.parse_string()?;
            self.skip_ws();
            if self.peek() != Some(b':') {
                return Err(ParseError::Malformed("Expecting ':' delimiter".to_string()));
            }
            self.pos += 1;
            self.skip_ws();
            let val = self.parse_value()?;
            map.insert(key, val); // Duplicate keys: last wins, matching Python json.loads.
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                    self.skip_ws();
                    if self.peek() == Some(b'}') {
                        return Err(ParseError::Malformed(
                            "Illegal trailing comma before end of object".to_string(),
                        ));
                    }
                }
                Some(b'}') => {
                    self.pos += 1;
                    self.depth -= 1;
                    return Ok(Value::Object(map));
                }
                _ => {
                    return Err(ParseError::Malformed("Expecting ',' delimiter".to_string()));
                }
            }
        }
    }

    fn parse_array(&mut self) -> Result<Value, ParseError> {
        self.enter_container()?;
        self.pos += 1; // '['
        let mut items = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b']') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(Value::Array(items));
        }
        loop {
            let val = self.parse_value()?;
            items.push(val);
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                    self.skip_ws();
                    if self.peek() == Some(b']') {
                        return Err(ParseError::Malformed(
                            "Illegal trailing comma before end of array".to_string(),
                        ));
                    }
                }
                Some(b']') => {
                    self.pos += 1;
                    self.depth -= 1;
                    return Ok(Value::Array(items));
                }
                _ => {
                    return Err(ParseError::Malformed("Expecting ',' delimiter".to_string()));
                }
            }
        }
    }

    fn parse_string(&mut self) -> Result<String, ParseError> {
        self.pos += 1; // opening '"'
        let mut out = String::new();
        let mut chunk_start = self.pos;
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b'"' {
                if chunk_start < self.pos {
                    let slice = std::str::from_utf8(&self.bytes[chunk_start..self.pos])
                        .expect("input is valid UTF-8");
                    out.push_str(slice);
                }
                self.pos += 1;
                return Ok(out);
            }
            if b < 0x20 {
                return Err(ParseError::Malformed("Invalid control character at".to_string()));
            }
            if b == b'\\' {
                if chunk_start < self.pos {
                    let slice = std::str::from_utf8(&self.bytes[chunk_start..self.pos])
                        .expect("input is valid UTF-8");
                    out.push_str(slice);
                }
                self.pos += 1;
                let esc = self.peek().ok_or_else(|| {
                    ParseError::Malformed("Unterminated string starting at".to_string())
                })?;
                self.pos += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\u{0008}'),
                    b'f' => out.push('\u{000c}'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        let code = self.parse_hex4()?;
                        if (0xD800..=0xDBFF).contains(&code) {
                            if self.starts_with(b"\\u") {
                                self.pos += 2;
                                let low = self.parse_hex4()?;
                                if (0xDC00..=0xDFFF).contains(&low) {
                                    let combined = 0x10000
                                        + (((code as u32) - 0xD800) << 10)
                                        + ((low as u32) - 0xDC00);
                                    let ch = char::from_u32(combined)
                                        .expect("valid Unicode scalar from surrogate pair");
                                    out.push(ch);
                                } else {
                                    return Err(ParseError::UnsupportedEdgeCase(
                                        "lone_surrogate".to_string(),
                                    ));
                                }
                            } else {
                                return Err(ParseError::UnsupportedEdgeCase(
                                    "lone_surrogate".to_string(),
                                ));
                            }
                        } else if (0xDC00..=0xDFFF).contains(&code) {
                            return Err(ParseError::UnsupportedEdgeCase(
                                "lone_surrogate".to_string(),
                            ));
                        } else {
                            let ch = char::from_u32(code as u32).expect("non-surrogate BMP char");
                            out.push(ch);
                        }
                    }
                    _ => return Err(ParseError::Malformed("Invalid \\escape".to_string())),
                }
                chunk_start = self.pos;
            } else {
                self.pos += 1;
            }
        }
        Err(ParseError::Malformed("Unterminated string starting at".to_string()))
    }

    fn parse_hex4(&mut self) -> Result<u16, ParseError> {
        if self.pos + 4 > self.bytes.len() {
            return Err(ParseError::Malformed("Invalid \\uXXXX escape".to_string()));
        }
        let mut acc: u16 = 0;
        for i in 0..4 {
            let d = match self.bytes[self.pos + i] {
                b'0'..=b'9' => (self.bytes[self.pos + i] - b'0') as u16,
                b'a'..=b'f' => (self.bytes[self.pos + i] - b'a' + 10) as u16,
                b'A'..=b'F' => (self.bytes[self.pos + i] - b'A' + 10) as u16,
                _ => return Err(ParseError::Malformed("Invalid \\uXXXX escape".to_string())),
            };
            acc = (acc << 4) | d;
        }
        self.pos += 4;
        Ok(acc)
    }

    fn parse_number(&mut self) -> Result<Value, ParseError> {
        let start = self.pos;
        let negative = if self.peek() == Some(b'-') {
            self.pos += 1;
            true
        } else {
            false
        };
        match self.peek() {
            Some(b'0') => self.pos += 1,
            Some(b'1'..=b'9') => {
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(ParseError::Malformed("Expecting value".to_string())),
        }

        let mut is_float = false;
        if self.peek() == Some(b'.') {
            if matches!(self.bytes.get(self.pos + 1), Some(b'0'..=b'9')) {
                is_float = true;
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            let mut look = self.pos + 1;
            if matches!(self.bytes.get(look), Some(b'+' | b'-')) {
                look += 1;
            }
            if matches!(self.bytes.get(look), Some(b'0'..=b'9')) {
                is_float = true;
                self.pos = look + 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
        }

        let slice = std::str::from_utf8(&self.bytes[start..self.pos])
            .expect("number bytes are ASCII");
        if !is_float {
            if let Ok(n) = slice.parse::<i128>() {
                return Ok(Value::Int(n));
            }
            let normalized = if negative && slice[1..].bytes().all(|b| b == b'0') {
                "0".to_string()
            } else {
                slice.to_string()
            };
            return Ok(Value::BigInt(normalized));
        }

        let val = slice
            .parse::<f64>()
            .map_err(|_| ParseError::UnsupportedEdgeCase("unparseable_float".to_string()))?;
        if val.is_nan() {
            Ok(Value::NonFinite(NonFinite::NaN))
        } else if val.is_infinite() {
            Ok(Value::NonFinite(if val.is_sign_negative() {
                NonFinite::NegInfinity
            } else {
                NonFinite::Infinity
            }))
        } else {
            Ok(Value::Float(val))
        }
    }
}

/// Format an `f64` identically to Python's `json.dumps` (`_Py_dg_dtoa` repr rules).
#[must_use]
pub fn format_py_float(value: f64) -> String {
    if value == 0.0 {
        return if value.is_sign_negative() {
            "-0.0".to_string()
        } else {
            "0.0".to_string()
        };
    }
    let neg = value.is_sign_negative();
    let abs = value.abs();
    let sci = format!("{abs:e}");
    let (mantissa, exp_str) = sci.split_once('e').expect("scientific format contains e");
    let exp: i32 = exp_str.parse().expect("valid exponent");
    let mut digits = String::with_capacity(mantissa.len());
    for b in mantissa.bytes() {
        if b != b'.' {
            digits.push(b as char);
        }
    }

    let mut out = String::with_capacity(digits.len() + 8);
    if neg {
        out.push('-');
    }
    if !(-4..16).contains(&exp) {
        out.push_str(&digits[..1]);
        if digits.len() > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        out.push('e');
        if exp >= 0 {
            out.push('+');
        } else {
            out.push('-');
        }
        let _ = write!(out, "{:02}", exp.unsigned_abs());
    } else if exp >= 0 {
        let int_digits = (exp + 1) as usize;
        if digits.len() <= int_digits {
            out.push_str(&digits);
            for _ in digits.len()..int_digits {
                out.push('0');
            }
            out.push_str(".0");
        } else {
            out.push_str(&digits[..int_digits]);
            out.push('.');
            out.push_str(&digits[int_digits..]);
        }
    } else {
        out.push_str("0.");
        for _ in 0..((-exp - 1) as usize) {
            out.push('0');
        }
        out.push_str(&digits);
    }
    out
}

/// Write a JSON string escaped identically to Python `json.dumps(s, ensure_ascii=False)`.
pub fn push_json_string(out: &mut String, s: &str) {
    out.push('"');
    let mut chunk_start = 0;
    for (idx, ch) in s.char_indices() {
        let replacement = match ch {
            '"' => Some("\\\""),
            '\\' => Some("\\\\"),
            '\u{0008}' => Some("\\b"),
            '\u{000c}' => Some("\\f"),
            '\n' => Some("\\n"),
            '\r' => Some("\\r"),
            '\t' => Some("\\t"),
            c if (c as u32) < 0x20 => {
                if chunk_start < idx {
                    out.push_str(&s[chunk_start..idx]);
                }
                let _ = write!(out, "\\u{:04x}", c as u32);
                chunk_start = idx + c.len_utf8();
                continue;
            }
            _ => None,
        };
        if let Some(esc) = replacement {
            if chunk_start < idx {
                out.push_str(&s[chunk_start..idx]);
            }
            out.push_str(esc);
            chunk_start = idx + ch.len_utf8();
        }
    }
    if chunk_start < s.len() {
        out.push_str(&s[chunk_start..]);
    }
    out.push('"');
}

/// Serialize `value` with `sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False`.
pub fn write_canonical_json(out: &mut String, value: &Value) -> Result<(), ParseError> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Int(n) => {
            let _ = write!(out, "{n}");
        }
        Value::BigInt(s) => out.push_str(s),
        Value::Float(f) => out.push_str(&format_py_float(*f)),
        Value::NonFinite(nf) => {
            return Err(ParseError::UnsupportedEdgeCase(format!(
                "non_finite_float:{}",
                nf.python_name()
            )));
        }
        Value::Str(s) => push_json_string(out, s),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_canonical_json(out, item)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            for (i, (k, v)) in map.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                push_json_string(out, k);
                out.push(':');
                write_canonical_json(out, v)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

/// Serialize an event mapping excluding top-level `event_hash`, matching
/// `long_haul.events.integrity.canonical_event_json`.
pub fn canonical_event_json(map: &BTreeMap<String, Value>) -> Result<String, ParseError> {
    let mut out = String::with_capacity(256);
    out.push('{');
    let mut first = true;
    for (k, v) in map {
        if k == "event_hash" {
            continue;
        }
        if !first {
            out.push(',');
        }
        first = false;
        push_json_string(&mut out, k);
        out.push(':');
        write_canonical_json(&mut out, v)?;
    }
    out.push('}');
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn float_formatting_matches_python() {
        let cases = [
            (0.0, "0.0"),
            (-0.0, "-0.0"),
            (1.0, "1.0"),
            (1e15, "1000000000000000.0"),
            (1e16, "1e+16"),
            (1e20, "1e+20"),
            (1e-4, "0.0001"),
            (1e-5, "1e-05"),
            (9.999999999999999e-5, "9.999999999999999e-05"),
            (0.1 + 0.2, "0.30000000000000004"),
            (1e308, "1e+308"),
            (1.7976931348623157e308, "1.7976931348623157e+308"),
        ];
        for (val, expected) in cases {
            assert_eq!(format_py_float(val), expected, "for {val:?}");
        }
    }

    #[test]
    fn canonical_sorts_keys_excludes_event_hash_and_keeps_unicode() {
        let v = parse_json(
            r#"{"z":1,"event_hash":"abc","a":"αβγ\n/\"","m":{"b":2,"a":1},"a":"override"}"#,
        )
        .unwrap();
        let map = v.as_object().unwrap();
        assert_eq!(
            canonical_event_json(map).unwrap(),
            r#"{"a":"override","m":{"a":1,"b":2},"z":1}"#
        );
    }

    #[test]
    fn surrogate_pair_decodes_and_lone_surrogate_is_explicit_edge_case() {
        let v = parse_json(r#"{"e":"\uD83D\uDE00"}"#).unwrap();
        assert_eq!(v.as_object().unwrap().get("e").unwrap().as_str(), Some("😀"));
        assert!(matches!(
            parse_json(r#"{"e":"\uD800"}"#),
            Err(ParseError::UnsupportedEdgeCase(_))
        ));
    }

    #[test]
    fn bigint_and_nonfinite_roundtrip_semantics() {
        let v = parse_json(r#"{"big":1234567890123456789012345678901234567890,"x":NaN}"#).unwrap();
        let map = v.as_object().unwrap();
        assert!(matches!(map.get("big"), Some(Value::BigInt(_))));
        assert!(matches!(map.get("x"), Some(Value::NonFinite(NonFinite::NaN))));
        assert!(matches!(
            canonical_event_json(map),
            Err(ParseError::UnsupportedEdgeCase(_))
        ));
    }
}
