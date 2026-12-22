//! P0 key custody + per-actor Ed25519 attestation (paper-only).
//!
//! Trust-boundary move: private keys and TOTP seeds are read only by
//! this Rust code, from owner-only (`0600`) files with bounded reads;
//! Python passes a *path* (never secret bytes) to the digest-pinned
//! `key-custody` binary and receives only a verdict. On paths wired
//! through `osiris_api.key_custody_rust_bridge`, Python performs no
//! private-key / TOTP-seed read at all.
//!
//! Ed25519 here *augments* the shared-HMAC attestation in
//! [`crate::attestation`]: each actor signs with its own key, the
//! verifier is a different actor holding only public keys from an
//! [`ActorRegistry`] with revocation, and role grants are per-actor
//! (a signature valid for one role cannot be replayed as another).
//! The HMAC path is unchanged and stays fail-closed during migration;
//! neither path authorizes live trading
//! (`live_trading_authorized=false` always).
//!
//! Honest limit: this is internal implementation only. Independent
//! cryptographic review (gate T06) is still pending and is NOT claimed
//! by this module. Ed25519 uses `ed25519-dalek` (already used by
//! `services/p2p-node`); SHA-1/HMAC-SHA-1 for RFC 6238 TOTP are
//! implemented in-crate and pinned by RFC 4226/6238 known-answer
//! tests, mirroring the zero-dependency HMAC-SHA-256 precedent in
//! [`crate::attestation`].

use std::collections::HashMap;
use std::io::Read;
use std::path::Path;

use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};

use crate::attestation::{Role, SingleUseRegistry, CLOCK_SKEW_US};

/// Hard cap on any secret file this module will read.
pub const MAX_SECRET_FILE_BYTES: u64 = 4096;
/// TOTP period, matching Python `identity.py` (`now // 30`).
pub const TOTP_PERIOD_SECS: i64 = 30;
/// Accepted counters are current-1..=current+1, matching Python.
pub const TOTP_WINDOW: i64 = 1;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CustodyError {
    Io,
    SymlinkRejected,
    NotRegularFile,
    PermissionsTooOpen,
    TooLarge,
    Empty,
    Malformed,
    AlreadyExists,
}

impl CustodyError {
    pub fn code(self) -> &'static str {
        match self {
            CustodyError::Io => "custody_io_error",
            CustodyError::SymlinkRejected => "custody_symlink_rejected",
            CustodyError::NotRegularFile => "custody_not_regular_file",
            CustodyError::PermissionsTooOpen => "custody_permissions_too_open",
            CustodyError::TooLarge => "custody_file_too_large",
            CustodyError::Empty => "custody_file_empty",
            CustodyError::Malformed => "custody_malformed",
            CustodyError::AlreadyExists => "custody_already_exists",
        }
    }
}

/// Secret bytes that are overwritten on drop. Never `Debug`-printed
/// with contents.
pub struct SecretBytes(Vec<u8>);

impl SecretBytes {
    pub fn as_slice(&self) -> &[u8] {
        &self.0
    }
    /// Trimmed UTF-8 view for text secrets (TOTP seed / hex key).
    pub fn as_trimmed_str(&self) -> Option<&str> {
        std::str::from_utf8(&self.0).ok().map(|s| s.trim())
    }
}

impl Drop for SecretBytes {
    fn drop(&mut self) {
        for byte in self.0.iter_mut() {
            // Volatile so the overwrite is not optimized away.
            unsafe { std::ptr::write_volatile(byte, 0) };
        }
        std::sync::atomic::compiler_fence(std::sync::atomic::Ordering::SeqCst);
    }
}

impl std::fmt::Debug for SecretBytes {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "SecretBytes(<redacted:{} bytes>)", self.0.len())
    }
}

#[cfg(unix)]
fn check_owner_only(metadata: &std::fs::Metadata) -> Result<(), CustodyError> {
    use std::os::unix::fs::MetadataExt;
    if metadata.mode() & 0o077 != 0 {
        return Err(CustodyError::PermissionsTooOpen);
    }
    Ok(())
}

#[cfg(not(unix))]
fn check_owner_only(_metadata: &std::fs::Metadata) -> Result<(), CustodyError> {
    // No POSIX mode bits: fail closed rather than pretend 0600 holds.
    Err(CustodyError::PermissionsTooOpen)
}

/// Read a secret file: rejects symlinks, non-regular files, any
/// group/other permission bit, empty files, and anything over
/// [`MAX_SECRET_FILE_BYTES`] (bounded read, never unbounded).
pub fn read_secret_file(path: &Path) -> Result<SecretBytes, CustodyError> {
    let link_meta = std::fs::symlink_metadata(path).map_err(|_| CustodyError::Io)?;
    if link_meta.file_type().is_symlink() {
        return Err(CustodyError::SymlinkRejected);
    }
    if !link_meta.is_file() {
        return Err(CustodyError::NotRegularFile);
    }
    check_owner_only(&link_meta)?;
    if link_meta.len() == 0 {
        return Err(CustodyError::Empty);
    }
    if link_meta.len() > MAX_SECRET_FILE_BYTES {
        return Err(CustodyError::TooLarge);
    }
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    #[cfg(target_os = "linux")]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(0o400000); // O_NOFOLLOW: close the TOCTOU gap
    }
    let mut file = options.open(path).map_err(|_| CustodyError::Io)?;
    // Re-check the opened inode, not just the path we stat'ed.
    let opened = file.metadata().map_err(|_| CustodyError::Io)?;
    if !opened.is_file() {
        return Err(CustodyError::NotRegularFile);
    }
    check_owner_only(&opened)?;
    let mut buf = Vec::new();
    file.by_ref()
        .take(MAX_SECRET_FILE_BYTES + 1)
        .read_to_end(&mut buf)
        .map_err(|_| CustodyError::Io)?;
    if buf.is_empty() {
        return Err(CustodyError::Empty);
    }
    if buf.len() as u64 > MAX_SECRET_FILE_BYTES {
        return Err(CustodyError::TooLarge);
    }
    Ok(SecretBytes(buf))
}

/// Create a new secret file with mode `0600`; refuses to overwrite.
pub fn write_secret_file(path: &Path, contents: &[u8]) -> Result<(), CustodyError> {
    if contents.is_empty() {
        return Err(CustodyError::Empty);
    }
    if contents.len() as u64 > MAX_SECRET_FILE_BYTES {
        return Err(CustodyError::TooLarge);
    }
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    #[cfg(not(unix))]
    {
        return Err(CustodyError::PermissionsTooOpen);
    }
    let mut file = options.open(path).map_err(|e| {
        if e.kind() == std::io::ErrorKind::AlreadyExists {
            CustodyError::AlreadyExists
        } else {
            CustodyError::Io
        }
    })?;
    use std::io::Write;
    file.write_all(contents).map_err(|_| CustodyError::Io)?;
    file.sync_all().map_err(|_| CustodyError::Io)?;
    Ok(())
}

/// Constant-time equality for equal-length inputs; length mismatch is
/// not secret-dependent here (codes/signatures are fixed-width).
pub fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for i in 0..a.len() {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

fn has_separator_or_control(value: &str) -> bool {
    value
        .chars()
        .any(|c| c == '|' || c == '\t' || (c as u32) < 32 || (c as u32) == 127)
}

fn valid_field(value: &str, max_chars: usize) -> bool {
    let len = value.chars().count();
    (1..=max_chars).contains(&len) && !has_separator_or_control(value)
}

fn is_hex(value: &str, chars: usize) -> bool {
    value.len() == chars
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn from_hex(value: &str) -> Option<Vec<u8>> {
    if value.len() % 2 != 0
        || !value
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return None;
    }
    let nibble = |b: u8| -> u8 {
        match b {
            b'0'..=b'9' => b - b'0',
            _ => b - b'a' + 10,
        }
    };
    let bytes = value.as_bytes();
    let mut out = Vec::with_capacity(value.len() / 2);
    for pair in bytes.chunks_exact(2) {
        out.push((nibble(pair[0]) << 4) | nibble(pair[1]));
    }
    Some(out)
}

// ---------------------------------------------------------------- TOTP

/// RFC 4648 base32 decode (uppercase, optional padding), strict:
/// any invalid character or impossible length fails closed.
pub fn base32_decode(value: &str) -> Option<Vec<u8>> {
    let cleaned: String = value
        .trim()
        .trim_end_matches('=')
        .chars()
        .map(|c| c.to_ascii_uppercase())
        .collect();
    if cleaned.is_empty() || matches!(cleaned.len() % 8, 1 | 3 | 6) {
        return None;
    }
    let mut bits: u32 = 0;
    let mut bit_count: u32 = 0;
    let mut out = Vec::new();
    for c in cleaned.chars() {
        let v = match c {
            'A'..='Z' => c as u32 - 'A' as u32,
            '2'..='7' => c as u32 - '2' as u32 + 26,
            _ => return None,
        };
        bits = (bits << 5) | v;
        bit_count += 5;
        if bit_count >= 8 {
            bit_count -= 8;
            out.push((bits >> bit_count) as u8);
        }
    }
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

/// SHA-1 (FIPS 180-1), needed only for RFC 6238 HMAC-SHA-1.
pub fn sha1(input: &[u8]) -> [u8; 20] {
    let mut h: [u32; 5] = [0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476, 0xc3d2e1f0];
    let bit_len = (input.len() as u64).wrapping_mul(8);
    let mut msg = Vec::with_capacity(input.len() + 72);
    msg.extend_from_slice(input);
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 80];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..80 {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        }
        let (mut a, mut b, mut c, mut d, mut e) = (h[0], h[1], h[2], h[3], h[4]);
        for (i, &wi) in w.iter().enumerate() {
            let (f, k) = match i {
                0..=19 => ((b & c) | ((!b) & d), 0x5a827999u32),
                20..=39 => (b ^ c ^ d, 0x6ed9eba1),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8f1bbcdc),
                _ => (b ^ c ^ d, 0xca62c1d6),
            };
            let tmp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(wi);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = tmp;
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
    }
    let mut out = [0u8; 20];
    for (i, word) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

fn hmac_sha1(key: &[u8], message: &[u8]) -> [u8; 20] {
    let mut key_block = [0u8; 64];
    if key.len() > 64 {
        key_block[..20].copy_from_slice(&sha1(key));
    } else {
        key_block[..key.len()].copy_from_slice(key);
    }
    let mut inner = Vec::with_capacity(64 + message.len());
    inner.extend(key_block.iter().map(|b| b ^ 0x36));
    inner.extend_from_slice(message);
    let inner_hash = sha1(&inner);
    let mut outer = Vec::with_capacity(64 + 20);
    outer.extend(key_block.iter().map(|b| b ^ 0x5c));
    outer.extend_from_slice(&inner_hash);
    sha1(&outer)
}

/// RFC 4226/6238 6-digit code for one counter; `None` on a malformed
/// seed or negative counter (fail closed, mirroring Python).
pub fn totp_code(seed_base32: &str, counter: i64) -> Option<String> {
    if counter < 0 {
        return None;
    }
    let key = base32_decode(seed_base32)?;
    if key.len() < 10 {
        return None; // implausibly short seed: fail closed
    }
    let raw = hmac_sha1(&key, &(counter as u64).to_be_bytes());
    let offset = (raw[19] & 0x0f) as usize;
    let value = u32::from_be_bytes([
        raw[offset] & 0x7f,
        raw[offset + 1],
        raw[offset + 2],
        raw[offset + 3],
    ]);
    Some(format!("{:06}", value % 1_000_000))
}

/// Verify a TOTP code against counters current-1..=current+1 with
/// constant-time comparison of *every* candidate (no early exit) and
/// replay rejection: only a counter strictly greater than
/// `last_counter` can match. Returns the matched counter to persist.
pub fn verify_totp(
    seed_base32: &str,
    code: &str,
    now_secs: i64,
    last_counter: i64,
) -> Option<i64> {
    if now_secs < 0 || code.len() != 6 || !code.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let current = now_secs / TOTP_PERIOD_SECS;
    let mut matched: Option<i64> = None;
    for delta in -TOTP_WINDOW..=TOTP_WINDOW {
        let counter = current + delta;
        // Compute and compare unconditionally so timing does not leak
        // which window position (if any) matched.
        let candidate = totp_code(seed_base32, counter).unwrap_or_else(|| "------".to_string());
        let equal = constant_time_eq(candidate.as_bytes(), code.as_bytes());
        if equal && counter >= 0 && counter > last_counter && matched.is_none() {
            matched = Some(counter);
        }
    }
    matched
}

// ------------------------------------------------- Ed25519 attestation

/// One registered actor: public key only, granted roles, revocation.
#[derive(Debug, Clone)]
pub struct ActorRecord {
    pub actor: String,
    pub public_key: [u8; 32],
    pub roles: Vec<Role>,
    pub revoked: bool,
}

/// Per-actor public-key registry. The verifier holds this; signers
/// hold only their own private key in Rust custody. No shared secret.
#[derive(Debug, Default)]
pub struct ActorRegistry {
    actors: HashMap<String, ActorRecord>,
}

impl ActorRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Register an actor. Duplicate registration, malformed actor
    /// names, empty role grants, and invalid public keys fail closed
    /// (rotation is revoke-then-register under a new actor id or an
    /// explicit operator procedure, never a silent overwrite).
    pub fn register(
        &mut self,
        actor: &str,
        public_key_hex: &str,
        roles: &[Role],
    ) -> Result<(), CustodyError> {
        if !valid_field(actor, 128) || roles.is_empty() || self.actors.contains_key(actor) {
            return Err(CustodyError::Malformed);
        }
        let raw = from_hex(public_key_hex).ok_or(CustodyError::Malformed)?;
        let public_key: [u8; 32] = raw.try_into().map_err(|_| CustodyError::Malformed)?;
        // Reject non-canonical / small-order public keys up front.
        VerifyingKey::from_bytes(&public_key).map_err(|_| CustodyError::Malformed)?;
        let mut granted: Vec<Role> = Vec::new();
        for role in roles {
            if !granted.contains(role) {
                granted.push(*role);
            }
        }
        self.actors.insert(
            actor.to_string(),
            ActorRecord {
                actor: actor.to_string(),
                public_key,
                roles: granted,
                revoked: false,
            },
        );
        Ok(())
    }

    pub fn revoke(&mut self, actor: &str) -> bool {
        match self.actors.get_mut(actor) {
            Some(record) => {
                record.revoked = true;
                true
            }
            None => false,
        }
    }

    pub fn get(&self, actor: &str) -> Option<&ActorRecord> {
        self.actors.get(actor)
    }
}

/// One per-actor Ed25519 attestation as presented to the verifier.
#[derive(Debug, Clone, Copy)]
pub struct Ed25519Attestation<'a> {
    pub role: Role,
    pub actor: &'a str,
    pub subject: &'a str,
    pub artifact_sha256: &'a str,
    pub issued_us: i64,
    pub expires_us: i64,
    pub nonce: &'a str,
    pub signature_hex: &'a str,
}

/// Canonical signed form. Distinct domain separator from the HMAC v2
/// form so an HMAC attestation can never be reinterpreted as Ed25519
/// evidence (or vice versa); separator/control-bearing fields are
/// rejected before signing or verifying.
pub fn canonical_ed25519_message(att: &Ed25519Attestation) -> Option<String> {
    if !valid_field(att.actor, 128)
        || !valid_field(att.subject, 256)
        || !valid_field(att.nonce, 64)
        || !is_hex(att.artifact_sha256, 64)
    {
        return None;
    }
    Some(format!(
        "osiris.integration-gate.v3-ed25519|{}|{}|{}|{}|{}|{}|{}",
        att.role.as_str(),
        att.actor,
        att.subject,
        att.artifact_sha256,
        att.issued_us,
        att.expires_us,
        att.nonce
    ))
}

/// Sign raw bytes with a 32-byte seed; returns (public key, signature).
pub fn sign_message(seed: &[u8; 32], message: &[u8]) -> ([u8; 32], [u8; 64]) {
    let key = SigningKey::from_bytes(seed);
    let signature = key.sign(message);
    (key.verifying_key().to_bytes(), signature.to_bytes())
}

/// Sign one attestation. The seed must come from Rust custody
/// ([`read_secret_file`]); it is never accepted from Python.
pub fn sign_ed25519_attestation(
    seed: &[u8; 32],
    att: &Ed25519Attestation,
) -> Option<(String, String)> {
    let message = canonical_ed25519_message(att)?;
    let (public_key, signature) = sign_message(seed, message.as_bytes());
    Some((to_hex(&public_key), to_hex(&signature)))
}

/// Parse a 32-byte Ed25519 seed from custody-file contents: either
/// exactly 32 raw bytes or 64 lowercase hex chars (optional newline).
pub fn parse_seed(secret: &SecretBytes) -> Option<[u8; 32]> {
    if let Some(text) = secret.as_trimmed_str() {
        if is_hex(text, 64) {
            let raw = from_hex(text)?;
            return raw.try_into().ok();
        }
    }
    let raw = secret.as_slice();
    if raw.len() == 32 {
        let mut seed = [0u8; 32];
        seed.copy_from_slice(raw);
        return Some(seed);
    }
    None
}

/// Verify one Ed25519 attestation against the registry. Returns every
/// failure reason (empty = valid), mirroring HMAC reason naming.
/// `verifier_actor` must differ from the signer: an actor can never
/// verify its own evidence. The signature is claimed in `replay`
/// only after every other check passes, so replays fail closed and
/// a blocked attempt does not burn evidence.
pub fn verify_ed25519_attestation(
    registry: &ActorRegistry,
    att: &Ed25519Attestation,
    expected_role: Role,
    expected_subject: &str,
    verifier_actor: &str,
    now_us: i64,
    replay: &SingleUseRegistry,
) -> Vec<String> {
    let role = expected_role.as_str();
    let message = match canonical_ed25519_message(att) {
        Some(message) if is_hex(att.signature_hex, 128) => message,
        _ => return vec![format!("{role}_evidence_malformed")],
    };
    let mut reasons: Vec<String> = Vec::new();
    if att.actor == verifier_actor {
        reasons.push(format!("{role}_verifier_is_signer"));
    }
    if att.role != expected_role {
        reasons.push(format!("{role}_evidence_role_mismatch"));
    }
    if att.subject != expected_subject {
        reasons.push(format!("{role}_evidence_subject_mismatch"));
    }
    let record = registry.get(att.actor);
    match record {
        None => reasons.push(format!("{role}_actor_untrusted")),
        Some(record) => {
            if record.revoked {
                reasons.push(format!("{role}_actor_revoked"));
            }
            if !record.roles.contains(&expected_role) {
                // Role confusion: this actor's key is not granted the
                // role being claimed, however valid the signature is.
                reasons.push(format!("{role}_actor_role_not_granted"));
            }
        }
    }
    let lifetime_us = att.expires_us.saturating_sub(att.issued_us);
    if lifetime_us <= 0 || lifetime_us > expected_role.max_lifetime_us() {
        reasons.push(format!("{role}_evidence_lifetime_invalid"));
    }
    if att.issued_us.saturating_sub(now_us) > CLOCK_SKEW_US {
        reasons.push(format!("{role}_evidence_issued_in_future"));
    }
    if att.expires_us <= now_us {
        reasons.push(format!("{role}_evidence_expired"));
    }
    if let Some(record) = record {
        let signature_ok = (|| -> Option<bool> {
            let sig_raw = from_hex(att.signature_hex)?;
            let sig_bytes: [u8; 64] = sig_raw.try_into().ok()?;
            let signature = Signature::from_bytes(&sig_bytes);
            let key = VerifyingKey::from_bytes(&record.public_key).ok()?;
            Some(key.verify_strict(message.as_bytes(), &signature).is_ok())
        })()
        .unwrap_or(false);
        if !signature_ok {
            reasons.push(format!("{role}_evidence_signature_invalid"));
        }
    }
    if reasons.is_empty() && !replay.claim(att.signature_hex, att.expires_us, now_us) {
        reasons.push(format!("{role}_evidence_replayed"));
    }
    reasons
}

#[cfg(test)]
mod tests {
    use super::*;

    const GOLDEN_PUBLIC_KEY: &str = "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c";
    const GOLDEN_SIGNATURE: &str = "00214411783d80b176619a7ab5b31901a507b5bb28307469193a480452ff937b33fde971bab7d1ef921892342557994593591f653fd6648ca06b1cb56a38ae02";
    // RFC 6238 Appendix B seed: ASCII "12345678901234567890".
    const RFC_SEED_B32: &str = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ";

    #[test]
    fn sha1_known_answers() {
        assert_eq!(
            to_hex(&sha1(b"abc")),
            "a9993e364706816aba3e25717850c26c9cd0d89d"
        );
        assert_eq!(
            to_hex(&sha1(b"")),
            "da39a3ee5e6b4b0d3255bfef95601890afd80709"
        );
    }

    #[test]
    fn totp_rfc6238_vectors() {
        // (unix time, 8-digit RFC code); we assert the 6-digit tail.
        for (time, expected8) in [
            (59i64, "94287082"),
            (1111111109, "07081804"),
            (1111111111, "14050471"),
            (1234567890, "89005924"),
            (2000000000, "69279037"),
        ] {
            let counter = time / 30;
            assert_eq!(
                totp_code(RFC_SEED_B32, counter).as_deref(),
                Some(&expected8[2..]),
                "time {time}"
            );
        }
    }

    #[test]
    fn totp_verify_window_replay_and_fail_closed() {
        let code = totp_code(RFC_SEED_B32, 100).expect("code");
        // Exact counter, and ±1 window positions.
        assert_eq!(verify_totp(RFC_SEED_B32, &code, 100 * 30 + 5, 99), Some(100));
        assert_eq!(verify_totp(RFC_SEED_B32, &code, 99 * 30, 99), Some(100));
        assert_eq!(verify_totp(RFC_SEED_B32, &code, 101 * 30, 99), Some(100));
        // Outside window, replay (last_counter already at match), and
        // malformed inputs all fail closed.
        assert_eq!(verify_totp(RFC_SEED_B32, &code, 103 * 30, 99), None);
        assert_eq!(verify_totp(RFC_SEED_B32, &code, 100 * 30, 100), None);
        assert_eq!(verify_totp(RFC_SEED_B32, &code, 100 * 30, 101), None);
        assert_eq!(verify_totp(RFC_SEED_B32, "12345", 100 * 30, -1), None);
        assert_eq!(verify_totp(RFC_SEED_B32, "abcdef", 100 * 30, -1), None);
        assert_eq!(verify_totp("!!!", &code, 100 * 30, -1), None);
        assert_eq!(verify_totp(RFC_SEED_B32, &code, -1, -1), None);
        assert_eq!(totp_code(RFC_SEED_B32, -1), None);
        assert_eq!(totp_code("GEZDGNBV", 1), None); // too-short seed
    }

    #[test]
    fn ed25519_rfc8032_golden_vector() {
        // RFC 8032 TEST 1: empty message, published seed/key/signature.
        let seed: [u8; 32] = [
            0x9d, 0x61, 0xb1, 0x9d, 0xef, 0xfd, 0x5a, 0x60, 0xba, 0x84, 0x4a, 0xf4, 0x92, 0xec,
            0x2c, 0xc4, 0x44, 0x49, 0xc5, 0x69, 0x7b, 0x32, 0x69, 0x19, 0x70, 0x3b, 0xac, 0x03,
            0x1c, 0xae, 0x7f, 0x60,
        ];
        let (public_key, signature) = sign_message(&seed, b"");
        assert_eq!(
            to_hex(&public_key),
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        );
        assert_eq!(
            to_hex(&signature),
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155\
             5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        );
    }

    fn registry_with(actor: &str, seed: &[u8; 32], roles: &[Role]) -> ActorRegistry {
        let (public_key, _) = sign_message(seed, b"registry-probe");
        let mut registry = ActorRegistry::new();
        registry
            .register(actor, &to_hex(&public_key), roles)
            .expect("register");
        registry
    }

    fn sample_att<'a>(signature_hex: &'a str) -> Ed25519Attestation<'a> {
        Ed25519Attestation {
            role: Role::RiskApproval,
            actor: "risk-actor-1",
            subject: "paper-intent-42",
            artifact_sha256: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            issued_us: 1_000_000_000,
            expires_us: 1_000_000_000 + 3_600_000_000,
            nonce: "nonce-0001",
            signature_hex,
        }
    }

    #[test]
    fn ed25519_attestation_roundtrip_and_golden() {
        let seed = [7u8; 32];
        let unsigned = sample_att("");
        let (public_key_hex, signature_hex) =
            sign_ed25519_attestation(&seed, &unsigned).expect("sign");
        // Golden vector: deterministic Ed25519 pins canonical encoding.
        assert_eq!(public_key_hex, GOLDEN_PUBLIC_KEY);
        assert_eq!(signature_hex, GOLDEN_SIGNATURE);
        let registry = registry_with("risk-actor-1", &seed, &[Role::RiskApproval]);
        let att = sample_att(&signature_hex);
        let replay = SingleUseRegistry::new();
        let reasons = verify_ed25519_attestation(
            &registry,
            &att,
            Role::RiskApproval,
            "paper-intent-42",
            "gate-verifier",
            1_000_100_000,
            &replay,
        );
        assert!(reasons.is_empty(), "{reasons:?}");
        // Replay of the identical evidence fails closed.
        let reasons = verify_ed25519_attestation(
            &registry,
            &att,
            Role::RiskApproval,
            "paper-intent-42",
            "gate-verifier",
            1_000_100_000,
            &replay,
        );
        assert_eq!(reasons, vec!["risk_approval_evidence_replayed"]);
    }

    #[test]
    fn ed25519_tamper_role_confusion_revocation_self_verify() {
        let seed = [7u8; 32];
        let (_, signature_hex) = sign_ed25519_attestation(&seed, &sample_att("")).expect("sign");
        let now = 1_000_100_000;

        // Tampered subject / artifact / expiry breaks the signature.
        let registry = registry_with("risk-actor-1", &seed, &[Role::RiskApproval]);
        for mutate in [
            |a: &mut Ed25519Attestation| a.subject = "paper-intent-43",
            |a: &mut Ed25519Attestation| {
                a.artifact_sha256 =
                    "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            },
            |a: &mut Ed25519Attestation| a.nonce = "nonce-0002",
        ] {
            let mut att = sample_att(&signature_hex);
            mutate(&mut att);
            let subject = att.subject;
            let reasons = verify_ed25519_attestation(
                &registry,
                &att,
                Role::RiskApproval,
                subject,
                "gate-verifier",
                now,
                &SingleUseRegistry::new(),
            );
            assert!(
                reasons.contains(&"risk_approval_evidence_signature_invalid".to_string()),
                "{reasons:?}"
            );
        }

        // Role confusion: actor granted only observation cannot attest
        // risk approval, even with a cryptographically valid signature.
        let registry = registry_with("risk-actor-1", &seed, &[Role::Observation]);
        let reasons = verify_ed25519_attestation(
            &registry,
            &sample_att(&signature_hex),
            Role::RiskApproval,
            "paper-intent-42",
            "gate-verifier",
            now,
            &SingleUseRegistry::new(),
        );
        assert!(reasons.contains(&"risk_approval_actor_role_not_granted".to_string()));

        // Revoked actor fails even with a valid signature.
        let mut registry = registry_with("risk-actor-1", &seed, &[Role::RiskApproval]);
        assert!(registry.revoke("risk-actor-1"));
        let reasons = verify_ed25519_attestation(
            &registry,
            &sample_att(&signature_hex),
            Role::RiskApproval,
            "paper-intent-42",
            "gate-verifier",
            now,
            &SingleUseRegistry::new(),
        );
        assert!(reasons.contains(&"risk_approval_actor_revoked".to_string()));

        // Verifier == signer is refused; unknown actor is untrusted;
        // expired evidence is refused.
        let registry = registry_with("risk-actor-1", &seed, &[Role::RiskApproval]);
        let reasons = verify_ed25519_attestation(
            &registry,
            &sample_att(&signature_hex),
            Role::RiskApproval,
            "paper-intent-42",
            "risk-actor-1",
            now,
            &SingleUseRegistry::new(),
        );
        assert!(reasons.contains(&"risk_approval_verifier_is_signer".to_string()));
        let reasons = verify_ed25519_attestation(
            &ActorRegistry::new(),
            &sample_att(&signature_hex),
            Role::RiskApproval,
            "paper-intent-42",
            "gate-verifier",
            now,
            &SingleUseRegistry::new(),
        );
        assert!(reasons.contains(&"risk_approval_actor_untrusted".to_string()));
        let reasons = verify_ed25519_attestation(
            &registry,
            &sample_att(&signature_hex),
            Role::RiskApproval,
            "paper-intent-42",
            "gate-verifier",
            sample_att(&signature_hex).expires_us,
            &SingleUseRegistry::new(),
        );
        assert!(reasons.contains(&"risk_approval_evidence_expired".to_string()));
    }

    #[test]
    fn canonical_encoding_rejects_separators_and_controls() {
        for bad in ["a|b", "a\tb", "a\nb", "a\u{7f}b", ""] {
            let mut att = sample_att("");
            att.actor = bad;
            assert!(canonical_ed25519_message(&att).is_none(), "actor {bad:?}");
            let mut att = sample_att("");
            att.subject = bad;
            assert!(canonical_ed25519_message(&att).is_none(), "subject {bad:?}");
            let mut att = sample_att("");
            att.nonce = bad;
            assert!(canonical_ed25519_message(&att).is_none(), "nonce {bad:?}");
        }
        let mut att = sample_att("");
        att.artifact_sha256 = "xyz";
        assert!(canonical_ed25519_message(&att).is_none());
    }

    #[cfg(unix)]
    #[test]
    fn secret_file_custody_permissions_and_bounds() {
        use std::os::unix::fs::PermissionsExt;
        let dir = std::env::temp_dir().join(format!(
            "osiris-custody-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        std::fs::create_dir_all(&dir).expect("mkdir");
        let path = dir.join("actor.key");
        write_secret_file(&path, b"11".repeat(32).as_slice()).expect("write 0600");
        let mode = std::fs::metadata(&path).expect("meta").permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
        assert_eq!(read_secret_file(&path).expect("read").as_slice().len(), 64);
        // No overwrite.
        assert_eq!(
            write_secret_file(&path, b"x").unwrap_err(),
            CustodyError::AlreadyExists
        );
        // Group/other-readable secret is refused.
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644))
            .expect("chmod");
        assert_eq!(
            read_secret_file(&path).unwrap_err(),
            CustodyError::PermissionsTooOpen
        );
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
            .expect("chmod back");
        // Symlink to a valid secret is refused.
        let link = dir.join("link.key");
        std::os::unix::fs::symlink(&path, &link).expect("symlink");
        assert_eq!(
            read_secret_file(&link).unwrap_err(),
            CustodyError::SymlinkRejected
        );
        // Oversized file is refused without unbounded read.
        let big = dir.join("big.key");
        write_secret_file(&big, &[b'a'; 128]).expect("write big seed");
        std::fs::write(&big, vec![b'a'; (MAX_SECRET_FILE_BYTES + 1) as usize])
            .expect("grow");
        std::fs::set_permissions(&big, std::fs::Permissions::from_mode(0o600))
            .expect("chmod big");
        assert_eq!(read_secret_file(&big).unwrap_err(), CustodyError::TooLarge);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
