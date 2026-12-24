//! Poltergeist header hygiene: sanitise outbound/logged HTTP headers.
//!
//! Hygiene only — this does not spoof identity, rotate fingerprints, or
//! evade detection. It strips credential-bearing headers before logging or
//! forwarding, rejects header-injection (CR/LF/control) attempts, and caps
//! count/size so a hostile peer cannot bloat logs or smuggle extra headers.

pub const MAX_HEADERS: usize = 64;
/// Hard bound on inputs scanned, so a hostile iterator of invalid or
/// duplicate headers cannot make sanitisation scan without limit.
pub const MAX_SCANNED_HEADERS: usize = 512;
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
    if SENSITIVE.contains(&name)
        || ["api-key", "api_key", "apikey", "access-key", "access_key",
            "private-key", "private_key", "signing-key", "signing_key",
            "encryption-key", "encryption_key", "secret-key", "secret_key"]
            .iter()
            .any(|needle| name.contains(needle))
    {
        return true;
    }
    // Segment match, so `x-access-token` / `refresh-token` / `x-auth` /
    // `session-id` redact while `author` / `tokenizer` do not.
    name.split(['-', '_']).any(|segment| {
        matches!(
            segment,
            "authorization" | "cookie" | "token" | "secret" | "password"
                | "passwd" | "pwd" | "credential" | "credentials" | "auth"
                | "session" | "jwt" | "bearer" | "signature" | "key"
                | "otp" | "private"
        )
    })
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= MAX_NAME_LEN
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

fn valid_value(value: &str) -> bool {
    // No C0/C1/DEL controls (tab included: it forges extra log fields)
    // and no Unicode format/bidi controls that reorder logged text.
    value.len() <= MAX_VALUE_LEN
        && !value
            .chars()
            .any(|ch| ch.is_control() || crate::is_format_char(ch))
}

/// Normalise (lowercase names, trim values), drop malformed/injection
/// attempts, redact sensitive values, de-duplicate (first wins), cap count.
/// Returns the cleaned list; never panics on hostile input.
pub fn sanitize_headers<'a, I>(headers: I) -> Vec<(String, String)>
where
    I: IntoIterator<Item = (&'a str, &'a str)>,
{
    let mut out: Vec<(String, String)> = Vec::new();
    for (raw_name, raw_value) in headers.into_iter().take(MAX_SCANNED_HEADERS) {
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
    // Bounded scan without collecting: a hostile iterator must not be
    // able to force an unbounded allocation before the count cap is
    // checked. "Clean as-is" also means already normalised (lowercase
    // name, trimmed value) and duplicate-free; anything else needs
    // `sanitize_headers` first.
    let mut seen: Vec<String> = Vec::new();
    for (name, value) in headers {
        if seen.len() >= MAX_HEADERS {
            return false;
        }
        let normalised = name.trim().to_ascii_lowercase();
        if name != normalised
            || value != value.trim()
            || !valid_name(&normalised)
            || !valid_value(value)
            || is_sensitive(&normalised)
            || seen.contains(&normalised)
        {
            return false;
        }
        seen.push(normalised);
    }
    true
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

    #[test]
    fn redacts_token_auth_and_key_variants() {
        for name in [
            "X-Access-Token", "refresh-token", "id-token", "X-Auth",
            "apikey", "X-ApiKey", "private-key", "session-id",
            "x-signing-key", "client-credential", "x-jwt", "passwd",
            "x-signing_key", "private_key", "access_key", "secret_key",
            "encryption_key", "x-key", "x-otp", "user-pwd",
        ] {
            let cleaned = sanitize_headers([(name, "s3cr3t-value")]);
            assert_eq!(cleaned.len(), 1, "{name}");
            assert_eq!(cleaned[0].1, REDACTED, "{name} was not redacted");
            assert!(!headers_are_clean([(name.to_ascii_lowercase().as_str(), "s3cr3t-value")]), "{name}");
        }
        // Segment match must not over-redact ordinary headers.
        let cleaned = sanitize_headers([("author", "hayat"), ("tokenizer-version", "2")]);
        assert_eq!(cleaned[0].1, "hayat");
        assert_eq!(cleaned[1].1, "2");
    }

    #[test]
    fn drops_bidi_format_and_tab_values() {
        for value in ["ok\u{202e}evil", "a\u{200b}b", "a\tb", "x\u{feff}y"] {
            assert!(sanitize_headers([("x-note", value)]).is_empty(), "{value:?}");
            assert!(!headers_are_clean([("x-note", value)]), "{value:?}");
        }
    }

    #[test]
    fn clean_check_is_bounded_duplicate_and_normalisation_aware() {
        assert!(!headers_are_clean([("x-a", "1"), ("x-a", "2")]));
        assert!(!headers_are_clean([("X-A", "1")]));
        assert!(!headers_are_clean([("x-a", " 1 ")]));
        // More than the cap: rejected without collecting the iterator.
        let many: Vec<(String, String)> =
            (0..10_000).map(|i| (format!("x-h{i}"), "v".into())).collect();
        assert!(!headers_are_clean(many.iter().map(|(n, v)| (n.as_str(), v.as_str()))));
        // Sanitisation scans at most MAX_SCANNED_HEADERS inputs, so an
        // endless stream of invalid headers terminates.
        let scanned = sanitize_headers(std::iter::repeat(("bad name", "v")));
        assert!(scanned.is_empty());
    }
}
