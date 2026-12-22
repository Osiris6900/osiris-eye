//! Operator paper kill-switch evaluation: the Rust trust-boundary
//! mirror of `services/quant-api/src/osiris_api/paper_kill_switch.py`.
//!
//! One environment variable (`OSIRIS_PAPER_KILL_SWITCH`), two
//! deliberately distinct readings, preserved exactly:
//!
//! - approval reading: engaged unless the operator explicitly
//!   disengages (`disengaged`/`off`/`false`/`0`). Unset, empty, or any
//!   other value stays engaged.
//! - execution reading: engaged only when the operator set a non-empty
//!   value that is not a disengage word (`engaged`, `on`, `true`, `1`,
//!   or any unrecognized value -- garbage fails closed). Unset/empty is
//!   not engaged, so execution keeps its persisted-account-switch
//!   default until the operator opts in by setting the variable.
//!
//! Caller-supplied fields can never disengage either reading, and
//! neither reading can authorize live trading. Both implementations
//! consume the shared vectors in `tests/kill_switch_conformance.csv`;
//! a semantic change must update both implementations and the vectors
//! together. The Python bridge (`osiris_api.rust_kill_switch`) blocks
//! on any disagreement, so a normalization divergence between the two
//! languages fails closed instead of silently picking one side.

/// Values longer than this are treated as garbage (engaged under both
/// readings) instead of being normalized. A disengage word padded
/// beyond this bound therefore disagrees with Python, and the bridge
/// blocks -- fail closed, never a silent pass.
pub const MAX_ENV_VALUE_BYTES: usize = 256;

const DISENGAGED: [&str; 4] = ["disengaged", "off", "false", "0"];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct KillSwitchReading {
    /// Approval reading: engaged unless explicitly disengaged.
    pub approval_engaged: bool,
    /// Execution reading: an explicit non-disengage setting halts fills.
    pub execution_engaged: bool,
}

impl KillSwitchReading {
    /// Fully engaged: the fail-closed reading for garbage input.
    pub const ENGAGED: Self = Self {
        approval_engaged: true,
        execution_engaged: true,
    };
}

/// Python `str.strip()` whitespace: Unicode whitespace plus the
/// ASCII information separators Python also strips.
fn is_python_whitespace(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{1f}')
}

/// Mirror of the Python `_value()` normalization: strip, then lower.
/// The disengage words are ASCII, so only ASCII case folding can ever
/// produce a match; any other character keeps the switch engaged.
fn normalize(value: &str) -> String {
    value
        .trim_matches(is_python_whitespace)
        .chars()
        .flat_map(char::to_lowercase)
        .collect()
}

/// Evaluate both readings for one raw environment value. `None` is an
/// unset variable, which Python reads as the empty string.
pub fn evaluate_env_value(value: Option<&str>) -> KillSwitchReading {
    let normalized = normalize(value.unwrap_or(""));
    let disengaged = DISENGAGED.contains(&normalized.as_str());
    KillSwitchReading {
        approval_engaged: !disengaged,
        execution_engaged: !normalized.is_empty() && !disengaged,
    }
}

/// Byte-level entry point for the evaluator binary: the environment
/// value is untrusted input, so oversized or non-UTF-8 bytes are
/// garbage and engage both readings (Python likewise never matches a
/// disengage word for such values).
pub fn evaluate_env_bytes(present: bool, bytes: &[u8]) -> KillSwitchReading {
    if !present {
        return evaluate_env_value(None);
    }
    if bytes.len() > MAX_ENV_VALUE_BYTES {
        return KillSwitchReading::ENGAGED;
    }
    match std::str::from_utf8(bytes) {
        Ok(value) => evaluate_env_value(Some(value)),
        Err(_) => KillSwitchReading::ENGAGED,
    }
}

/// Effective execution kill switch, composed the same way at every
/// paper fill/approval site: the persisted account switch, an
/// explicitly engaged operator switch, or a caller claim that is not
/// exactly `false` each halt execution on their own. A caller can
/// engage but can never disengage the other two.
pub fn effective_execution_kill(
    persisted_account_kill: bool,
    env_value: Option<&str>,
    caller_kill_claim: Option<bool>,
) -> bool {
    persisted_account_kill
        || evaluate_env_value(env_value).execution_engaged
        || caller_kill_claim != Some(false)
}

/// Byte-level variant of [`effective_execution_kill`] for the binary.
pub fn effective_execution_kill_bytes(
    persisted_account_kill: bool,
    env_present: bool,
    env_bytes: &[u8],
    caller_kill_claim: Option<bool>,
) -> bool {
    persisted_account_kill
        || evaluate_env_bytes(env_present, env_bytes).execution_engaged
        || caller_kill_claim != Some(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn decode_escapes(field: &str) -> String {
        let mut out = String::new();
        let mut chars = field.chars();
        while let Some(ch) = chars.next() {
            if ch == '\\' {
                match chars.next() {
                    Some('t') => out.push('\t'),
                    Some('n') => out.push('\n'),
                    Some('r') => out.push('\r'),
                    Some('s') => out.push(' '),
                    Some('\\') => out.push('\\'),
                    other => panic!("bad escape in conformance vector: {other:?}"),
                }
            } else {
                out.push(ch);
            }
        }
        out
    }

    #[test]
    fn shared_python_rust_kill_switch_vectors() {
        let vectors = include_str!("../../../tests/kill_switch_conformance.csv");
        let mut cases = 0;
        for line in vectors
            .lines()
            .filter(|line| !line.is_empty() && !line.starts_with('#'))
        {
            let fields: Vec<&str> = line.split('|').collect();
            assert_eq!(fields.len(), 4, "bad conformance vector: {line}");
            let value = decode_escapes(fields[1]);
            let reading = match fields[0] {
                "1" => evaluate_env_value(Some(&value)),
                "0" => evaluate_env_value(None),
                other => panic!("bad present flag {other}"),
            };
            assert_eq!(
                reading.approval_engaged,
                fields[2] == "1",
                "approval mismatch: {line}"
            );
            assert_eq!(
                reading.execution_engaged,
                fields[3] == "1",
                "execution mismatch: {line}"
            );
            // Invariant the Python bridge also enforces on verdicts:
            // execution-engaged implies approval-engaged.
            assert!(!reading.execution_engaged || reading.approval_engaged);
            cases += 1;
        }
        assert!(cases >= 25, "conformance fixture unexpectedly incomplete");
    }

    #[test]
    fn garbage_bytes_engage_both_readings() {
        assert_eq!(
            evaluate_env_bytes(true, &[0xff, 0xfe]),
            KillSwitchReading::ENGAGED
        );
        let oversized = vec![b' '; MAX_ENV_VALUE_BYTES + 1];
        assert_eq!(
            evaluate_env_bytes(true, &oversized),
            KillSwitchReading::ENGAGED
        );
        // Exactly at the bound still normalizes (all-whitespace = empty).
        let at_bound = vec![b' '; MAX_ENV_VALUE_BYTES];
        assert_eq!(
            evaluate_env_bytes(true, &at_bound),
            KillSwitchReading {
                approval_engaged: true,
                execution_engaged: false
            }
        );
    }

    #[test]
    fn caller_can_engage_but_never_disengage() {
        // Persisted or operator-engaged halts regardless of caller claim.
        assert!(effective_execution_kill(true, Some("off"), Some(false)));
        assert!(effective_execution_kill(false, Some("engaged"), Some(false)));
        // Caller claim other than exactly false halts on its own.
        assert!(effective_execution_kill(false, None, Some(true)));
        assert!(effective_execution_kill(false, None, None));
        // Only all-clear lets execution proceed.
        assert!(!effective_execution_kill(false, None, Some(false)));
        assert!(!effective_execution_kill(false, Some("off"), Some(false)));
    }
}
