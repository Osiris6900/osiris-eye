//! Poltergeist header hygiene: sanitise outbound/logged HTTP headers.
//!
//! Hygiene only — this does not spoof identity, rotate fingerprints, or
//! evade detection. It strips credential-bearing headers before logging or
//! forwarding, rejects header-injection (CR/LF/control) attempts, and caps
//! count/size so a hostile peer cannot bloat logs or smuggle extra headers.

pub const MAX_HEADERS: usize = 64;
pub const MAX_NAME_LEN: usize = 128;
pub const MAX_VALUE_LEN: usize = 2048;
pub const REDACTED: &str = "[redacted]";

/// Headers whose values must never be logged or forwarded verbatim.
const SENSITIVE: &[&str] = &[
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "x-session-token",
    "x-csrf-token",
];

fn is_sensitive(name: &str) -> bool {
    SENSITIVE.contains(&name) || name.contains("secret") || name.contains("password")
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= MAX_NAME_LEN
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

fn valid_value(value: &str) -> bool {
    value.len() <= MAX_VALUE_LEN
        && !value.bytes().any(|b| b == b'\r' || b == b'\n' || (b < 0x20 && b != b'\t') || b == 0x7f)
}

/// Normalise (lowercase names, trim values), drop malformed/injection
/// attempts, redact sensitive values, de-duplicate (first wins), cap count.
/// Returns the cleaned list; never panics on hostile input.
pub fn sanitize_headers<'a, I>(headers: I) -> Vec<(String, String)>
where
    I: IntoIterator<Item = (&'a str, &'a str)>,
{
    let mut out: Vec<(String, String)> = Vec::new();
    for (raw_name, raw_value) in headers {
        if out.len() >= MAX_HEADERS {
            break;
        }
        let name = raw_name.trim().to_ascii_lowercase();
        let value = raw_value.trim();
        if !valid_name(&name) || !valid_value(value) {
            continue; // fail closed: drop, don't repair, injection attempts
        }
        if out.iter().any(|(existing, _)| existing == &name) {
            continue;
        }
        let value = if is_sensitive(&name) { REDACTED.to_string() } else { value.to_string() };
        out.push((name, value));
    }
    out
}

/// True if the header set is safe to log/forward as-is (no sensitive
/// values, no injection characters, within caps).
pub fn headers_are_clean<'a, I>(headers: I) -> bool
where
    I: IntoIterator<Item = (&'a str, &'a str)>,
{
    let headers: Vec<_> = headers.into_iter().collect();
    headers.len() <= MAX_HEADERS
        && headers.iter().all(|(name, value)| {
            let name = name.trim().to_ascii_lowercase();
            valid_name(&name) && valid_value(value.trim()) && !is_sensitive(&name)
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_credentials_and_normalises_names() {
        let cleaned = sanitize_headers([
            ("Authorization", "Bearer hunter2"),
            ("X-Api-Key", "abc"),
            ("Content-Type", " application/json "),
            ("Cookie", "session=xyz"),
        ]);
        assert_eq!(
            cleaned,
            vec![
                ("authorization".into(), REDACTED.into()),
                ("x-api-key".into(), REDACTED.into()),
                ("content-type".into(), "application/json".into()),
                ("cookie".into(), REDACTED.into()),
            ]
        );
        assert!(!format!("{cleaned:?}").contains("hunter2"));
    }

    #[test]
    fn drops_injection_and_malformed_headers() {
        let cleaned = sanitize_headers([
            ("x-ok", "fine"),
            ("x-bad", "a\r\nInjected: 1"),
            ("bad name", "v"),
            ("", "v"),
            ("x-ok", "duplicate-dropped"),
        ]);
        assert_eq!(cleaned, vec![("x-ok".into(), "fine".into())]);
        assert!(!headers_are_clean([("authorization", "Bearer x")]));
        assert!(headers_are_clean([("accept", "application/json")]));
    }

    #[test]
    fn caps_header_count_and_value_size() {
        let many: Vec<(String, String)> =
            (0..200).map(|i| (format!("x-h{i}"), "v".into())).collect();
        let cleaned = sanitize_headers(many.iter().map(|(n, v)| (n.as_str(), v.as_str())));
        assert_eq!(cleaned.len(), MAX_HEADERS);
        let huge = "a".repeat(MAX_VALUE_LEN + 1);
        assert!(sanitize_headers([("x-big", huge.as_str())]).is_empty());
    }
}
