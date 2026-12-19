//! PR #547: Fail closed on malformed identity sessions.
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::time::{SystemTime, UNIX_EPOCH};
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IdentitySession { pub session_id: String, pub peer_id: String, pub roles: Vec<String>, pub granted_at: u64, pub expires_at: Option<u64>, pub signature: String }
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SessionValidationResult { pub valid: bool, pub reason: Option<String>, pub action: String }
pub struct IdentitySessionValidator { pub active: HashMap<String, IdentitySession>, pub max_dur: u64 }
impl IdentitySessionValidator {
    pub fn new(max_dur: u64) -> Self { Self { active: HashMap::new(), max_dur } }
    pub fn validate(&self, s: &IdentitySession) -> SessionValidationResult {
        let bad = |r: &str| SessionValidationResult { valid: false, reason: Some(r.into()), action: "fail_closed".into() };
        if s.session_id.is_empty() { return bad("empty session_id"); }
        if s.peer_id.is_empty() { return bad("empty peer_id"); }
        if s.roles.is_empty() { return bad("no roles"); }
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
        if let Some(e) = s.expires_at { if now > e { return bad("expired"); } }
        else if now - s.granted_at > self.max_dur { return bad("max duration"); }
        if s.signature.is_empty() { return bad("missing signature"); }
        SessionValidationResult { valid: true, reason: None, action: "allow".into() }
    }
    pub fn reject_ungranted(&self, s: &IdentitySession, req: &[String]) -> SessionValidationResult {
        for r in req { if !s.roles.contains(r) { return SessionValidationResult { valid: false, reason: Some(format!("role {r} not granted")), action: "fail_closed".into() }; } }
        SessionValidationResult { valid: true, reason: None, action: "allow".into() }
    }
    pub fn register(&mut self, s: IdentitySession) -> bool { if self.validate(&s).valid { self.active.insert(s.session_id.clone(), s); true } else { false } }
}
#[cfg(test)] mod t { use super::*;
    #[test] fn malformed() { let v = IdentitySessionValidator::new(3600);
        let s = IdentitySession { session_id: "".into(), peer_id: "p".into(), roles: vec!["r".into()], granted_at: 0, expires_at: None, signature: "x".into() };
        assert!(!v.validate(&s).valid); } }
