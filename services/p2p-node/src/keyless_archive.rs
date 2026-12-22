//! Strict verifier for the keyless hash-chained JSONL archive.
//!
//! The archive (`osiris.keyless-pipeline-record.v1`) is untrusted input:
//! it is a file on disk that feeds freshness/signal decisions, and a
//! tampered or ambiguously-encoded archive must never verify. Python
//! proposes (ingest + parse); this module is the Rust side of the trust
//! boundary that re-checks the raw bytes independently.
//!
//! Why a hand-rolled parser instead of `serde_json::Value`: the Python
//! writer hashes `json.dumps(..., sort_keys=True, separators=(",", ":"),
//! ensure_ascii=False, allow_nan=False)`, and verification must
//! reproduce those canonical bytes exactly while rejecting encodings
//! Python's `json.loads` silently tolerates:
//!
//! - duplicate object keys (including escape-disguised duplicates such
//!   as `"a"` vs `"\u0061"`), where last-wins parsing makes two
//!   different byte strings hash to the same record;
//! - `NaN` / `Infinity` tokens and non-finite numbers (`1e999`);
//! - raw control characters inside strings, lone UTF-16 surrogates;
//! - nesting deeper than [`MAX_DEPTH`] (stack-exhaustion guard);
//! - trailing garbage after a record, oversized records/archives.
//!
//! Numbers are canonicalized the way Python re-serializes them
//! (integers verbatim, floats via shortest round-trip digits formatted
//! with Python `repr` rules), so a record hash computed by the Python
//! writer verifies here, and any byte-level tampering breaks it.
//!
//! Labels are enforced exactly: `access="keyless"` and every
//! authorization label `false`. A verified archive is still
//! `licensed=false` research data; it never authorizes live trading
//! or peer relay.

use sha2::{Digest, Sha256};

pub const SCHEMA: &str = "osiris.keyless-pipeline-record.v1";
pub const GENESIS_HASH: &str =
    "0000000000000000000000000000000000000000000000000000000000000000";
pub const MAX_ARCHIVE_BYTES: usize = 64 * 1024 * 1024;
pub const MAX_RECORD_BYTES: usize = 64 * 1024;
pub const MAX_DEPTH: usize = 32;

const FALSE_LABELS: [&str; 5] = [
    "licensed",
    "vendor_rights_verified",
    "redistribution_authorized",
    "relay_to_peers_authorized",
    "live_trading_authorized",
];

#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    /// Canonical integer lexeme (grammar-checked, `-0` normalized).
    Int(String),
    Float(f64),
    Str(String),
    Array(Vec<Value>),
    Object(Vec<(String, Value)>),
}

impl Value {
    fn get<'a>(&'a self, key: &str) -> Option<&'a Value> {
        match self {
            Value::Object(entries) => entries
                .iter()
                .find(|(name, _)| name == key)
                .map(|(_, value)| value),
            _ => None,
        }
    }
}

/// Strict JSON parser: duplicate keys, control characters, lone
/// surrogates, non-finite numbers and excess depth are all errors.
/// Error strings are static reason codes; input is never echoed.
pub struct Parser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> Parser<'a> {
    pub fn new(input: &'a str) -> Self {
        Self {
            bytes: input.as_bytes(),
            pos: 0,
        }
    }

    pub fn parse_document(&mut self) -> Result<Value, &'static str> {
        let value = self.parse_value(0)?;
        self.skip_ws();
        if self.pos != self.bytes.len() {
            return Err("trailing_data");
        }
        Ok(value)
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn skip_ws(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\r' | b'\n')) {
            self.pos += 1;
        }
    }

    fn expect(&mut self, byte: u8) -> Result<(), &'static str> {
        self.skip_ws();
        if self.peek() == Some(byte) {
            self.pos += 1;
            Ok(())
        } else {
            Err("invalid_json")
        }
    }

    fn parse_value(&mut self, depth: usize) -> Result<Value, &'static str> {
        if depth > MAX_DEPTH {
            return Err("nesting_too_deep");
        }
        self.skip_ws();
        match self.peek() {
            Some(b'{') => self.parse_object(depth),
            Some(b'[') => self.parse_array(depth),
            Some(b'"') => Ok(Value::Str(self.parse_string()?)),
            Some(b't') => self.parse_literal("true", Value::Bool(true)),
            Some(b'f') => self.parse_literal("false", Value::Bool(false)),
            Some(b'n') => self.parse_literal("null", Value::Null),
            Some(b'-' | b'0'..=b'9') => self.parse_number(),
            _ => Err("invalid_json"),
        }
    }

    fn parse_literal(&mut self, literal: &str, value: Value) -> Result<Value, &'static str> {
        if self.bytes[self.pos..].starts_with(literal.as_bytes()) {
            self.pos += literal.len();
            Ok(value)
        } else {
            Err("invalid_json")
        }
    }

    fn parse_object(&mut self, depth: usize) -> Result<Value, &'static str> {
        self.expect(b'{')?;
        let mut entries: Vec<(String, Value)> = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(Value::Object(entries));
        }
        loop {
            self.skip_ws();
            if self.peek() != Some(b'"') {
                return Err("invalid_json");
            }
            let key = self.parse_string()?;
            if entries.iter().any(|(name, _)| *name == key) {
                return Err("duplicate_key");
            }
            self.expect(b':')?;
            let value = self.parse_value(depth + 1)?;
            entries.push((key, value));
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(Value::Object(entries));
                }
                _ => return Err("invalid_json"),
            }
        }
    }

    fn parse_array(&mut self, depth: usize) -> Result<Value, &'static str> {
        self.expect(b'[')?;
        let mut items = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(Value::Array(items));
        }
        loop {
            items.push(self.parse_value(depth + 1)?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Ok(Value::Array(items));
                }
                _ => return Err("invalid_json"),
            }
        }
    }

    fn parse_hex4(&mut self) -> Result<u32, &'static str> {
        let mut value: u32 = 0;
        for _ in 0..4 {
            let digit = match self.peek() {
                Some(b @ b'0'..=b'9') => u32::from(b - b'0'),
                Some(b @ b'a'..=b'f') => u32::from(b - b'a') + 10,
                Some(b @ b'A'..=b'F') => u32::from(b - b'A') + 10,
                _ => return Err("invalid_escape"),
            };
            value = value * 16 + digit;
            self.pos += 1;
        }
        Ok(value)
    }

    fn parse_string(&mut self) -> Result<String, &'static str> {
        // Caller checked the opening quote.
        self.pos += 1;
        let mut out: Vec<u8> = Vec::new();
        loop {
            let byte = self.peek().ok_or("unterminated_string")?;
            match byte {
                b'"' => {
                    self.pos += 1;
                    return String::from_utf8(out).map_err(|_| "invalid_utf8");
                }
                b'\\' => {
                    self.pos += 1;
                    let escape = self.peek().ok_or("invalid_escape")?;
                    self.pos += 1;
                    match escape {
                        b'"' => out.push(b'"'),
                        b'\\' => out.push(b'\\'),
                        b'/' => out.push(b'/'),
                        b'b' => out.push(0x08),
                        b'f' => out.push(0x0c),
                        b'n' => out.push(b'\n'),
                        b'r' => out.push(b'\r'),
                        b't' => out.push(b'\t'),
                        b'u' => {
                            let first = self.parse_hex4()?;
                            let code = if (0xd800..0xdc00).contains(&first) {
                                // High surrogate: a low one must follow.
                                if self.peek() != Some(b'\\') {
                                    return Err("lone_surrogate");
                                }
                                self.pos += 1;
                                if self.peek() != Some(b'u') {
                                    return Err("lone_surrogate");
                                }
                                self.pos += 1;
                                let second = self.parse_hex4()?;
                                if !(0xdc00..0xe000).contains(&second) {
                                    return Err("lone_surrogate");
                                }
                                0x10000 + ((first - 0xd800) << 10) + (second - 0xdc00)
                            } else if (0xdc00..0xe000).contains(&first) {
                                return Err("lone_surrogate");
                            } else {
                                first
                            };
                            let ch = char::from_u32(code).ok_or("invalid_escape")?;
                            let mut buf = [0u8; 4];
                            out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                        }
                        _ => return Err("invalid_escape"),
                    }
                }
                0x00..=0x1f => return Err("control_char_in_string"),
                _ => {
                    out.push(byte);
                    self.pos += 1;
                }
            }
        }
    }

    fn parse_number(&mut self) -> Result<Value, &'static str> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek() {
            Some(b'0') => self.pos += 1,
            Some(b'1'..=b'9') => {
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err("invalid_number"),
        }
        let mut is_float = false;
        if self.peek() == Some(b'.') {
            is_float = true;
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err("invalid_number");
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            is_float = true;
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err("invalid_number");
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        let lexeme = std::str::from_utf8(&self.bytes[start..self.pos])
            .map_err(|_| "invalid_number")?;
        if is_float {
            let value: f64 = lexeme.parse().map_err(|_| "invalid_number")?;
            if !value.is_finite() {
                return Err("non_finite_number");
            }
            Ok(Value::Float(value))
        } else if lexeme == "-0" {
            Ok(Value::Int("0".to_string()))
        } else {
            Ok(Value::Int(lexeme.to_string()))
        }
    }
}

/// Format a finite f64 the way Python `json.dumps` does (repr rules:
/// scientific outside `[1e-4, 1e16)`, `.0` on integral fixed values,
/// signed at-least-two-digit exponents). Digits come from Rust's
/// shortest round-trip formatting, which agrees with Python's.
fn python_float(value: f64) -> String {
    if value == 0.0 {
        return if value.is_sign_negative() {
            "-0.0".to_string()
        } else {
            "0.0".to_string()
        };
    }
    // e.g. "-1.2345e16", "5e-5", "1e2"
    let sci = format!("{value:e}");
    let (mantissa, exponent) = match sci.split_once('e') {
        Some(parts) => parts,
        None => return sci,
    };
    let exponent: i32 = exponent.parse().unwrap_or(0);
    let negative = mantissa.starts_with('-');
    let digits: String = mantissa
        .trim_start_matches('-')
        .chars()
        .filter(|c| *c != '.')
        .collect();
    let digits = digits.trim_end_matches('0');
    let digits = if digits.is_empty() { "0" } else { digits };
    let sign = if negative { "-" } else { "" };
    if exponent < -4 || exponent >= 16 {
        let rest = &digits[1..];
        let fraction = if rest.is_empty() {
            String::new()
        } else {
            format!(".{rest}")
        };
        format!(
            "{sign}{}{fraction}e{}{:02}",
            &digits[..1],
            if exponent < 0 { "-" } else { "+" },
            exponent.abs()
        )
    } else if exponent >= 0 {
        let int_len = (exponent + 1) as usize;
        if digits.len() > int_len {
            format!("{sign}{}.{}", &digits[..int_len], &digits[int_len..])
        } else {
            format!("{sign}{digits}{}.0", "0".repeat(int_len - digits.len()))
        }
    } else {
        format!(
            "{sign}0.{}{digits}",
            "0".repeat((-exponent - 1) as usize)
        )
    }
}

fn write_canonical_string(out: &mut Vec<u8>, text: &str) {
    out.push(b'"');
    for ch in text.chars() {
        match ch {
            '"' => out.extend_from_slice(b"\\\""),
            '\\' => out.extend_from_slice(b"\\\\"),
            '\n' => out.extend_from_slice(b"\\n"),
            '\r' => out.extend_from_slice(b"\\r"),
            '\t' => out.extend_from_slice(b"\\t"),
            '\u{08}' => out.extend_from_slice(b"\\b"),
            '\u{0c}' => out.extend_from_slice(b"\\f"),
            c if (c as u32) < 0x20 => {
                out.extend_from_slice(format!("\\u{:04x}", c as u32).as_bytes());
            }
            c => {
                let mut buf = [0u8; 4];
                out.extend_from_slice(c.encode_utf8(&mut buf).as_bytes());
            }
        }
    }
    out.push(b'"');
}

/// Canonical bytes matching Python
/// `json.dumps(value, sort_keys=True, separators=(",", ":"),
/// ensure_ascii=False, allow_nan=False).encode()`.
/// `skip_key` drops one top-level object key (the `record_hash`
/// self-reference) exactly like the Python writer's sealed copy.
pub fn canonical_bytes(value: &Value, skip_key: Option<&str>) -> Vec<u8> {
    let mut out = Vec::new();
    write_canonical(&mut out, value, skip_key);
    out
}

fn write_canonical(out: &mut Vec<u8>, value: &Value, skip_key: Option<&str>) {
    match value {
        Value::Null => out.extend_from_slice(b"null"),
        Value::Bool(true) => out.extend_from_slice(b"true"),
        Value::Bool(false) => out.extend_from_slice(b"false"),
        Value::Int(lexeme) => out.extend_from_slice(lexeme.as_bytes()),
        Value::Float(number) => out.extend_from_slice(python_float(*number).as_bytes()),
        Value::Str(text) => write_canonical_string(out, text),
        Value::Array(items) => {
            out.push(b'[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(b',');
                }
                write_canonical(out, item, None);
            }
            out.push(b']');
        }
        Value::Object(entries) => {
            let mut sorted: Vec<&(String, Value)> = entries
                .iter()
                .filter(|(name, _)| Some(name.as_str()) != skip_key)
                .collect();
            sorted.sort_by(|a, b| a.0.cmp(&b.0));
            out.push(b'{');
            for (index, (name, item)) in sorted.iter().enumerate() {
                if index > 0 {
                    out.push(b',');
                }
                write_canonical_string(out, name);
                out.push(b':');
                write_canonical(out, item, None);
            }
            out.push(b'}');
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArchiveVerdict {
    pub records: usize,
    pub head_hash: String,
}

fn is_false_label(value: Option<&Value>) -> bool {
    matches!(value, Some(Value::Bool(false)))
}

/// Verify the whole archive from raw bytes. Fail closed on any
/// deviation; `providers` is the caller's allowlist (the Python
/// bridge passes its `KEYLESS_PROVIDERS` keys so the list cannot
/// drift between the two sides). An empty allowlist verifies nothing.
pub fn verify_archive(
    raw: &[u8],
    providers: &[&str],
) -> Result<ArchiveVerdict, &'static str> {
    if providers.is_empty() {
        return Err("provider_allowlist_empty");
    }
    if raw.len() > MAX_ARCHIVE_BYTES {
        return Err("archive_too_large");
    }
    let text = std::str::from_utf8(raw).map_err(|_| "invalid_utf8")?;
    let mut previous = GENESIS_HASH.to_string();
    let mut records = 0usize;
    for line in text.split('\n') {
        let line = line.strip_suffix('\r').unwrap_or(line);
        if line.is_empty() {
            continue;
        }
        if line.len() > MAX_RECORD_BYTES {
            return Err("record_too_large");
        }
        let record = Parser::new(line).parse_document()?;
        if !matches!(record, Value::Object(_)) {
            return Err("invalid_record");
        }
        if record.get("schema") != Some(&Value::Str(SCHEMA.to_string())) {
            return Err("invalid_record");
        }
        if record.get("prev_hash") != Some(&Value::Str(previous.clone())) {
            return Err("chain_broken");
        }
        if record.get("access") != Some(&Value::Str("keyless".to_string()))
            || FALSE_LABELS
                .iter()
                .any(|label| !is_false_label(record.get(label)))
        {
            return Err("label_violation");
        }
        // Provenance, when present, must not upgrade any label either.
        if let Some(provenance) = record.get("provenance") {
            if !matches!(provenance, Value::Object(_))
                || FALSE_LABELS.iter().any(|label| {
                    provenance.get(label).is_some() && !is_false_label(provenance.get(label))
                })
            {
                return Err("label_violation");
            }
        }
        match record.get("provider") {
            Some(Value::Str(provider)) if providers.contains(&provider.as_str()) => {}
            _ => return Err("provider_not_allowed"),
        }
        if !matches!(record.get("bar"), Some(Value::Object(_))) {
            return Err("invalid_record");
        }
        let sealed = canonical_bytes(&record, Some("record_hash"));
        let digest = Sha256::digest(&sealed);
        let computed = digest
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>();
        if record.get("record_hash") != Some(&Value::Str(computed.clone())) {
            return Err("chain_broken");
        }
        previous = computed;
        records += 1;
    }
    Ok(ArchiveVerdict {
        records,
        head_hash: previous,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const PROVIDERS: [&str; 2] = ["coinbase-public", "kraken-public"];

    fn record_line(previous: &str, close: &str) -> (String, String) {
        let body = format!(
            "{{\"access\":\"keyless\",\"bar\":{{\"close\":{close},\"symbol\":\"BTC-USD\"}},\
             \"licensed\":false,\"live_trading_authorized\":false,\
             \"prev_hash\":\"{previous}\",\"provider\":\"coinbase-public\",\
             \"redistribution_authorized\":false,\"relay_to_peers_authorized\":false,\
             \"schema\":\"{SCHEMA}\",\"vendor_rights_verified\":false}}"
        );
        let parsed = Parser::new(&body).parse_document().unwrap();
        let hash = Sha256::digest(canonical_bytes(&parsed, None))
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>();
        let line = format!(
            "{},\"record_hash\":\"{hash}\"}}",
            body.strip_suffix('}').unwrap()
        );
        (line, hash)
    }

    fn valid_archive() -> String {
        let (first, head) = record_line(GENESIS_HASH, "100.5");
        let (second, _) = record_line(&head, "101.0");
        format!("{first}\n{second}\n")
    }

    #[test]
    fn valid_chain_verifies() {
        let verdict = verify_archive(valid_archive().as_bytes(), &PROVIDERS).unwrap();
        assert_eq!(verdict.records, 2);
        assert_ne!(verdict.head_hash, GENESIS_HASH);
    }

    #[test]
    fn empty_archive_is_genesis() {
        let verdict = verify_archive(b"", &PROVIDERS).unwrap();
        assert_eq!(verdict.records, 0);
        assert_eq!(verdict.head_hash, GENESIS_HASH);
    }

    #[test]
    fn tampered_close_breaks_chain() {
        let archive = valid_archive().replace("\"close\":100.5", "\"close\":999.5");
        assert_eq!(
            verify_archive(archive.as_bytes(), &PROVIDERS),
            Err("chain_broken")
        );
    }

    #[test]
    fn duplicate_keys_rejected_even_when_hash_would_match() {
        // Python json.loads keeps the last "close"; the sealed hash
        // over the parsed dict would still verify there. Here the
        // ambiguity itself is rejected, including escape disguise.
        let archive = valid_archive().replacen(
            "\"close\":100.5",
            "\"close\":1.0,\"close\":100.5",
            1,
        );
        assert_eq!(
            verify_archive(archive.as_bytes(), &PROVIDERS),
            Err("duplicate_key")
        );
        let disguised = valid_archive().replacen(
            "\"close\":100.5",
            "\"close\":100.5,\"\\u0063lose\":1.0",
            1,
        );
        assert_eq!(
            verify_archive(disguised.as_bytes(), &PROVIDERS),
            Err("duplicate_key")
        );
    }

    #[test]
    fn label_upgrade_and_unknown_provider_rejected() {
        let licensed = valid_archive().replacen("\"licensed\":false", "\"licensed\":true", 1);
        assert_eq!(
            verify_archive(licensed.as_bytes(), &PROVIDERS),
            Err("label_violation")
        );
        let provider =
            valid_archive().replacen("coinbase-public", "evil-public", 1);
        assert_eq!(
            verify_archive(provider.as_bytes(), &PROVIDERS),
            Err("provider_not_allowed")
        );
        assert_eq!(verify_archive(b"", &[]), Err("provider_allowlist_empty"));
    }

    #[test]
    fn hostile_encodings_rejected() {
        for (line, reason) in [
            ("{\"a\":NaN}", "invalid_json"),
            ("{\"a\":Infinity}", "invalid_json"),
            ("{\"a\":1e999}", "non_finite_number"),
            ("{\"a\":\"x\u{01}y\"}", "control_char_in_string"),
            ("{\"a\":\"\\ud800\"}", "lone_surrogate"),
            ("{\"a\":\"\\udc00\"}", "lone_surrogate"),
            ("{\"a\":1} garbage", "trailing_data"),
            ("{\"a\":01}", "invalid_json"),
            ("{\"a\":+1}", "invalid_json"),
            ("{\"a\":.5}", "invalid_json"),
        ] {
            assert_eq!(
                Parser::new(line).parse_document(),
                Err(reason),
                "line: {line:?}"
            );
        }
        let deep = "[".repeat(MAX_DEPTH + 5) + &"]".repeat(MAX_DEPTH + 5);
        assert_eq!(
            Parser::new(&deep).parse_document(),
            Err("nesting_too_deep")
        );
    }

    #[test]
    fn oversized_record_and_boundary_ambiguity_rejected() {
        let big = format!("{{\"pad\":\"{}\"}}", "x".repeat(MAX_RECORD_BYTES));
        assert_eq!(
            verify_archive(big.as_bytes(), &PROVIDERS),
            Err("record_too_large")
        );
        // A form-feed is a line boundary for Python bytes.splitlines
        // but not here: the record must not split into two halves.
        let archive = valid_archive().replacen('\n', "\u{0c}", 1);
        assert!(verify_archive(archive.as_bytes(), &PROVIDERS).is_err());
        // CRLF and a missing final newline are unambiguous: accepted.
        let crlf = valid_archive().replace('\n', "\r\n");
        assert!(verify_archive(crlf.as_bytes(), &PROVIDERS).is_ok());
        let no_final = valid_archive().trim_end().to_string();
        assert!(verify_archive(no_final.as_bytes(), &PROVIDERS).is_ok());
    }

    #[test]
    fn python_float_canonicalization() {
        for (value, expected) in [
            (100.0, "100.0"),
            (100.5, "100.5"),
            (1.0, "1.0"),
            (-0.0, "-0.0"),
            (0.0001, "0.0001"),
            (1e-5, "1e-05"),
            (1e15, "1000000000000000.0"),
            (1e16, "1e+16"),
            (1.5e16, "1.5e+16"),
            (123456789.123456789, "123456789.12345679"),
            (5e-324, "5e-324"),
        ] {
            assert_eq!(python_float(value), expected, "value: {value}");
        }
    }

    #[test]
    fn canonical_bytes_match_python_writer_shape() {
        // Keys sorted, no spaces, non-ASCII raw, escapes minimal.
        let value = Parser::new("{\"b\":\"é\\n\",\"a\":[1,-0,1.50]}")
            .parse_document()
            .unwrap();
        assert_eq!(
            canonical_bytes(&value, None),
            "{\"a\":[1,0,1.5],\"b\":\"é\\n\"}".as_bytes()
        );
    }
}
