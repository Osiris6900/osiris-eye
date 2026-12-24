//! Fail closed on malformed identity sessions.
//!
//! This module was previously dead code: it was not declared in `lib.rs`
//! and depended on `serde`, which the crate does not declare, so it never
//! compiled while claiming fail-closed session validation. It is now
//! wired in, std-only.
//!
//! IMPORTANT LIMIT: `signature` is only checked for presence/shape here.
//! This crate has no key material or signature algorithm, so a passing
//! result is NOT authentication. Callers must verify the signature with
//! the peer's key before trusting `peer_id`/`roles`; treating
//! `validate().valid` alone as proof of identity would be fail-open.
use std::collections::HashMap;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone)]
pub struct IdentitySession {
    pub session_id: String,
    pub peer_id: String,
    pub roles: Vec<String>,
    pub granted_at: u64,
    pub expires_at: Option<u64>,
    pub signature: String,
}

#[derive(Debug, Clone)]
pub struct SessionValidationResult {
    pub valid: bool,
    pub reason: Option<String>,
    pub action: String,
}

pub struct IdentitySessionValidator {
    pub active: HashMap<String, IdentitySession>,
    pub max_dur: u64,
}

const MAX_SESSIONS: usize = 10_000;
const MAX_ID_LEN: usize = 128;
const MAX_ROLES: usize = 32;
const MAX_ROLE_LEN: usize = 64;
const MAX_SIGNATURE_LEN: usize = 512;
/// Small allowance for peer clock skew on `granted_at`.
const MAX_FUTURE_SKEW_SECS: u64 = 300;
/// Ceiling on caller-configured session lifetime: an unbounded
/// `max_dur` (e.g. u64::MAX from the stdin protocol) made the
/// max-duration check un-fireable and sessions effectively immortal.
const MAX_SESSION_DURATION_SECS: u64 = 30 * 24 * 60 * 60;

fn now_secs() -> Option<u64> {
    SystemTime::now().duration_since(UNIX_EPOCH).ok().map(|d| d.as_secs())
}

impl IdentitySessionValidator {
    pub fn new(max_dur: u64) -> Self {
        Self { active: HashMap::new(), max_dur }
    }

    pub fn validate(&self, s: &IdentitySession) -> SessionValidationResult {
        self.validate_at(s, now_secs())
    }

    /// Shape/freshness check at a caller-supplied time (epoch seconds),
    /// so the `risk-primitives-verify` binary is deterministic and does
    /// not trust its own host clock for the verdict. `None` (broken
    /// clock) fails closed. Still NOT authentication: see module docs.
    pub fn validate_at(&self, s: &IdentitySession, now: Option<u64>) -> SessionValidationResult {
        let bad = |r: &str| SessionValidationResult {
            valid: false,
            reason: Some(r.into()),
            action: "fail_closed".into(),
        };
        if self.max_dur == 0 || self.max_dur > MAX_SESSION_DURATION_SECS {
            return bad("max duration not configured");
        }
        if s.session_id.is_empty() || s.session_id.len() > MAX_ID_LEN {
            return bad("invalid session_id");
        }
        if s.peer_id.is_empty() || s.peer_id.len() > MAX_ID_LEN {
            return bad("invalid peer_id");
        }
        if s.roles.is_empty()
            || s.roles.len() > MAX_ROLES
            || s.roles.iter().any(|r| r.trim().is_empty() || r.len() > MAX_ROLE_LEN)
        {
            return bad("invalid roles");
        }
        if s.signature.is_empty() || s.signature.len() > MAX_SIGNATURE_LEN {
            return bad("missing signature");
        }
        // A broken host clock (before epoch) fails closed, never panics.
        let Some(now) = now else { return bad("invalid system clock") };
        // Future-dated grants are untrusted. The previous code computed
        // `now - granted_at` in u64, which panicked in debug builds and
        // wrapped in release builds.
        if s.granted_at > now.saturating_add(MAX_FUTURE_SKEW_SECS) {
            return bad("granted in future");
        }
        // Max duration applies whether or not expires_at is set; an
        // explicit far-future expiry previously bypassed it entirely.
        let effective_expiry = match s.expires_at {
            Some(e) => {
                if e <= s.granted_at {
                    return bad("expiry not after grant");
                }
                if e - s.granted_at > self.max_dur {
                    return bad("max duration");
                }
                e
            }
            None => s.granted_at.saturating_add(self.max_dur),
        };
        if now > effective_expiry {
            return bad("expired");
        }
        SessionValidationResult { valid: true, reason: None, action: "allow".into() }
    }

    pub fn reject_ungranted(&self, s: &IdentitySession, req: &[String]) -> SessionValidationResult {
        self.reject_ungranted_at(s, req, now_secs())
    }

    /// [`Self::reject_ungranted`] at a caller-supplied time; see
    /// [`Self::validate_at`]. Role checks never stand alone.
    pub fn reject_ungranted_at(
        &self,
        s: &IdentitySession,
        req: &[String],
        now: Option<u64>,
    ) -> SessionValidationResult {
        // Role checks never stand alone: an expired/malformed session
        // must not pass because it happens to list the required roles.
        let base = self.validate_at(s, now);
        if !base.valid {
            return base;
        }
        for r in req {
            if !s.roles.contains(r) {
                return SessionValidationResult {
                    valid: false,
                    reason: Some(format!("role {r} not granted")),
                    action: "fail_closed".into(),
                };
            }
        }
        SessionValidationResult { valid: true, reason: None, action: "allow".into() }
    }

    pub fn register(&mut self, s: IdentitySession) -> bool {
        if !self.validate(&s).valid {
            return false;
        }
        // No silent overwrite: re-registering an existing session_id
        // would let a later (possibly attacker-supplied) session hijack
        // the earlier one's identity.
        if self.active.contains_key(&s.session_id) {
            return false;
        }
        if self.active.len() >= MAX_SESSIONS {
            return false;
        }
        self.active.insert(s.session_id.clone(), s);
        true
    }
}

#[cfg(test)]
mod t {
    use super::*;

    fn session(granted_at: u64, expires_at: Option<u64>) -> IdentitySession {
        IdentitySession {
            session_id: "s1".into(),
            peer_id: "peer-a".into(),
            roles: vec!["reader".into()],
            granted_at,
            expires_at,
            signature: "sig".into(),
        }
    }

    #[test]
    fn malformed() {
        let v = IdentitySessionValidator::new(3600);
        let mut s = session(0, None);
        s.session_id = "".into();
        assert!(!v.validate(&s).valid);
    }

    #[test]
    fn explicit_expiry_cannot_bypass_max_duration() {
        let v = IdentitySessionValidator::new(3600);
        // Granted long ago, expiry far in the future: previously valid.
        let s = session(1_000, Some(1_000 + 86_400));
        assert!(!v.validate_at(&s, Some(2_000)).valid);
        let ok = session(1_000, Some(1_000 + 3_600));
        assert!(v.validate_at(&ok, Some(2_000)).valid);
        assert!(!v.validate_at(&ok, Some(1_000 + 3_601)).valid);
    }

    #[test]
    fn future_grant_and_broken_clock_fail_closed_without_panic() {
        let v = IdentitySessionValidator::new(3600);
        assert!(!v.validate_at(&session(u64::MAX, None), Some(2_000)).valid);
        assert!(!v.validate_at(&session(1_000, None), None).valid);
        assert!(!IdentitySessionValidator::new(0).validate_at(&session(1_000, None), Some(1_000)).valid);
    }

    #[test]
    fn unbounded_max_duration_cannot_make_session_immortal() {
        // u64::MAX max_dur (stdin protocol) made the duration check
        // un-fireable; far-future expiry must still fail closed.
        let v = IdentitySessionValidator::new(u64::MAX);
        assert!(!v.validate_at(&session(1_000, Some(u64::MAX - 1)), Some(2_000)).valid);
        let v = IdentitySessionValidator::new(MAX_SESSION_DURATION_SECS + 1);
        assert!(!v.validate_at(&session(1_000, None), Some(2_000)).valid);
        let v = IdentitySessionValidator::new(MAX_SESSION_DURATION_SECS);
        assert!(v.validate_at(&session(1_000, None), Some(2_000)).valid);
    }

    #[test]
    fn expired_session_cannot_pass_role_check() {
        let v = IdentitySessionValidator::new(3600);
        let s = session(0, Some(10));
        assert!(!v.reject_ungranted(&s, &["reader".to_string()]).valid);
    }

    #[test]
    fn register_rejects_duplicate_session_id() {
        let mut v = IdentitySessionValidator::new(3600);
        let now = now_secs().unwrap();
        assert!(v.register(session(now, None)));
        let mut hijack = session(now, None);
        hijack.peer_id = "attacker".into();
        hijack.roles = vec!["admin".into()];
        assert!(!v.register(hijack));
        assert_eq!(v.active["s1"].peer_id, "peer-a");
    }
}
