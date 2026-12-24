//! Paper-broker credential gateway (paper-only, fail-closed).
//!
//! The Alpaca PAPER credential must not live in Python: the raw
//! key/secret are read only by this Rust code from an operator-owned
//! credential file (mode 0600, `key=`/`secret=` lines), and Python
//! receives at most a truncated credential fingerprint. Python also
//! cannot solely approve a paper-broker submission: an operator
//! issues a single-use approval token bound to one order fingerprint
//! and expiry, MACed with a key derived from the credential secret
//! that Python never sees. Consumption verifies the MAC and expiry
//! and appends the token id to a durable consumed-token ledger
//! (fsync before success is reported), so a replayed token is
//! refused even across restarts.
//!
//! There is no live routing here or anywhere downstream of it: the
//! only origin the gateway binary will talk to is the hardcoded
//! Alpaca paper origin, and `live_trading_authorized` stays false.

use std::fs::OpenOptions;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};

/// The one and only broker origin. Not configurable, paper only.
pub const PAPER_BROKER_ORIGIN: &str = "https://paper-api.alpaca.markets";
pub const APPROVAL_SCHEMA: &str = "osiris.paper-broker-approval.v1";
/// Approval tokens are short-lived operator grants, not standing
/// permission: issuance refuses expiries more than a day out.
pub const MAX_TOKEN_LIFETIME_SECONDS: i64 = 86_400;
/// Credential files hold two short lines; anything larger is invalid
/// and must be refused without first allocating it whole.
const MAX_CREDENTIAL_BYTES: u64 = 4096;
/// One consumed-token ledger line is `token_id fingerprint now`
/// (~145 bytes). Lines beyond this are corrupt: the scan fails
/// closed instead of skipping a line that might record consumption.
const MAX_LEDGER_LINE_BYTES: usize = 512;

// ------------------------------------------------------------------
// SHA-256 (FIPS 180-4) + HMAC (RFC 2104), std-only. The risk kernel
// takes no crypto dependency for this; correctness is pinned by the
// published test vectors in the unit tests below.
// ------------------------------------------------------------------

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

pub fn sha256(data: &[u8]) -> [u8; 32] {
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut msg = data.to_vec();
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[4 * i], chunk[4 * i + 1], chunk[4 * i + 2], chunk[4 * i + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h) =
            (state[0], state[1], state[2], state[3], state[4], state[5], state[6], state[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(SHA256_K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);
            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }
    let mut out = [0u8; 32];
    for (i, word) in state.iter().enumerate() {
        out[4 * i..4 * i + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

pub fn hmac_sha256(key: &[u8], message: &[u8]) -> [u8; 32] {
    let mut key_block = [0u8; 64];
    if key.len() > 64 {
        key_block[..32].copy_from_slice(&sha256(key));
    } else {
        key_block[..key.len()].copy_from_slice(key);
    }
    let mut inner = Vec::with_capacity(64 + message.len());
    inner.extend(key_block.iter().map(|b| b ^ 0x36));
    inner.extend_from_slice(message);
    let inner_hash = sha256(&inner);
    let mut outer = Vec::with_capacity(64 + 32);
    outer.extend(key_block.iter().map(|b| b ^ 0x5c));
    outer.extend_from_slice(&inner_hash);
    sha256(&outer)
}

pub fn hex_encode(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn is_lower_hex(text: &str, len: usize) -> bool {
    text.len() == len
        && text.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Constant-time equality for MAC comparison.
fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for i in 0..a.len() {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

// ------------------------------------------------------------------
// Credential file: read only here, never returned to Python.
// ------------------------------------------------------------------

pub struct PaperCredential {
    pub key: String,
    secret: String,
}

impl PaperCredential {
    /// Truncated fingerprint safe to show Python/logs.
    pub fn fingerprint(&self) -> String {
        hex_encode(&sha256(self.key.as_bytes()))[..16].to_string()
    }
}

fn credential_value_ok(value: &str) -> bool {
    // Restricted charset: the value is later placed in a curl config
    // stream by the gateway binary, so quotes/whitespace/control
    // characters are refused outright rather than escaped.
    (8..=256).contains(&value.len())
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
        && !value.to_ascii_lowercase().starts_with("placeholder")
        && !value.to_ascii_lowercase().starts_with("your-")
        && !value.to_ascii_lowercase().starts_with("changeme")
}

/// Load `key=`/`secret=` lines from an operator-owned file. On Unix
/// the file must not be group/world accessible. Any problem is a
/// stable reason string, never a partial credential.
pub fn load_credential(path: &Path) -> Result<PaperCredential, &'static str> {
    // Regular-file check on every platform (a FIFO/device must never
    // be read as a credential), permission check on Unix, then a
    // bounded read: checking the length after read_to_string would
    // allocate an arbitrarily large substituted file first.
    let metadata = std::fs::metadata(path).map_err(|_| "paper_credential_unavailable")?;
    if !metadata.is_file() {
        return Err("paper_credential_permissions_refused");
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o077 != 0 {
            return Err("paper_credential_permissions_refused");
        }
    }
    let mut bytes = Vec::new();
    std::fs::File::open(path)
        .and_then(|file| file.take(MAX_CREDENTIAL_BYTES + 1).read_to_end(&mut bytes))
        .map_err(|_| "paper_credential_unavailable")?;
    if bytes.len() as u64 > MAX_CREDENTIAL_BYTES {
        return Err("paper_credential_invalid");
    }
    let text = String::from_utf8(bytes).map_err(|_| "paper_credential_unavailable")?;
    let mut key: Option<String> = None;
    let mut secret: Option<String> = None;
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((name, value)) = line.split_once('=') else {
            return Err("paper_credential_invalid");
        };
        let slot = match name.trim() {
            "key" => &mut key,
            "secret" => &mut secret,
            _ => return Err("paper_credential_invalid"),
        };
        if slot.is_some() {
            return Err("paper_credential_invalid");
        }
        *slot = Some(value.trim().to_string());
    }
    let (Some(key), Some(secret)) = (key, secret) else {
        return Err("paper_credential_invalid");
    };
    if !credential_value_ok(&key) || !credential_value_ok(&secret) {
        return Err("paper_credential_invalid");
    }
    Ok(PaperCredential { key, secret })
}

impl PaperCredential {
    /// Headers for the paper origin. Used only inside the gateway
    /// binary's curl config stream; never printed or returned.
    pub fn header_lines(&self) -> (String, String) {
        (
            format!("APCA-API-KEY-ID: {}", self.key),
            format!("APCA-API-SECRET-KEY: {}", self.secret),
        )
    }
}

// ------------------------------------------------------------------
// Single-use approval tokens.
// ------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ApprovalToken {
    pub token_id: String,
    pub order_fingerprint: String,
    pub expires_at: i64,
    pub nonce: String,
    pub mac: String,
}

fn token_mac(secret: &str, fingerprint: &str, expires_at: i64, nonce: &str) -> String {
    let key = sha256(format!("osiris.paper-broker-approval-key.v1|{secret}").as_bytes());
    let message = format!("{APPROVAL_SCHEMA}|{fingerprint}|{expires_at}|{nonce}");
    hex_encode(&hmac_sha256(&key, message.as_bytes()))
}

fn token_id(nonce: &str, fingerprint: &str) -> String {
    hex_encode(&sha256(format!("{APPROVAL_SCHEMA}|id|{nonce}|{fingerprint}").as_bytes()))
}

/// Issue a token. Operator-side only: requires the credential file,
/// so Python (which never holds the secret) cannot mint approvals.
pub fn issue_token(
    credential: &PaperCredential,
    order_fingerprint: &str,
    expires_at: i64,
    nonce: &str,
    now: i64,
) -> Result<ApprovalToken, &'static str> {
    if !is_lower_hex(order_fingerprint, 64) || !is_lower_hex(nonce, 32) {
        return Err("approval_token_material_invalid");
    }
    if expires_at <= now || expires_at - now > MAX_TOKEN_LIFETIME_SECONDS {
        return Err("approval_token_expiry_invalid");
    }
    Ok(ApprovalToken {
        token_id: token_id(nonce, order_fingerprint),
        order_fingerprint: order_fingerprint.to_string(),
        expires_at,
        nonce: nonce.to_string(),
        mac: token_mac(&credential.secret, order_fingerprint, expires_at, nonce),
    })
}

fn consumed_ledger_path(state_dir: &Path) -> PathBuf {
    state_dir.join("consumed-approval-tokens.log")
}

/// Verify and consume a token exactly once. The token id is appended
/// to the consumed ledger and fsynced before success; a ledger that
/// cannot be read or written refuses consumption (fail-closed), and
/// a token id already present is a replay.
pub fn consume_token(
    credential: &PaperCredential,
    state_dir: &Path,
    token: &ApprovalToken,
    order_fingerprint: &str,
    now: i64,
) -> Result<(), &'static str> {
    if !is_lower_hex(order_fingerprint, 64)
        || !is_lower_hex(&token.nonce, 32)
        || !is_lower_hex(&token.mac, 64)
        || !is_lower_hex(&token.token_id, 64)
        || token.order_fingerprint != order_fingerprint
    {
        return Err("approval_token_material_invalid");
    }
    if token.token_id != token_id(&token.nonce, order_fingerprint) {
        return Err("approval_token_tampered");
    }
    let expected_mac = token_mac(
        &credential.secret,
        order_fingerprint,
        token.expires_at,
        &token.nonce,
    );
    if !ct_eq(expected_mac.as_bytes(), token.mac.as_bytes()) {
        return Err("approval_token_tampered");
    }
    if now >= token.expires_at {
        return Err("approval_token_expired");
    }
    std::fs::create_dir_all(state_dir).map_err(|_| "approval_token_ledger_unavailable")?;
    let ledger = consumed_ledger_path(state_dir);
    // Serialize consumers with an exclusive lock file so two gateway
    // processes cannot both pass the replay check.
    let lock_path = state_dir.join("consumed-approval-tokens.lock");
    let mut lock_file = None;
    for _ in 0..200 {
        match OpenOptions::new().write(true).create_new(true).open(&lock_path) {
            Ok(file) => {
                lock_file = Some(file);
                break;
            }
            Err(_) => std::thread::sleep(std::time::Duration::from_millis(25)),
        }
    }
    let Some(_lock) = lock_file else {
        return Err("approval_token_ledger_unavailable");
    };
    let result = (|| {
        // Stream the ledger line by line with a per-line bound: it
        // grows with every consumed token, so reading it whole made
        // each consumption allocate the entire history, and one
        // corrupt oversized line could exhaust memory. A line that
        // cannot be scanned fails closed (never skipped: it might
        // be the record proving this token was already consumed).
        let consumed = match std::fs::File::open(&ledger) {
            Ok(file) => ledger_contains_token(file, &token.token_id)?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => false,
            Err(_) => return Err("approval_token_ledger_unavailable"),
        };
        if consumed {
            return Err("approval_token_already_consumed");
        }
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&ledger)
            .map_err(|_| "approval_token_ledger_unavailable")?;
        writeln!(file, "{} {} {}", token.token_id, order_fingerprint, now)
            .map_err(|_| "approval_token_ledger_unavailable")?;
        file.sync_all()
            .map_err(|_| "approval_token_ledger_unavailable")?;
        Ok(())
    })();
    let _ = std::fs::remove_file(&lock_path);
    result
}


/// Bounded streaming scan of the consumed-token ledger. Any line
/// that is oversized or not UTF-8 is an error, not a skip.
fn ledger_contains_token(file: std::fs::File, token_id: &str) -> Result<bool, &'static str> {
    let mut reader = BufReader::new(file);
    loop {
        let mut line = Vec::new();
        let read = (&mut reader)
            .take(MAX_LEDGER_LINE_BYTES as u64 + 1)
            .read_until(b'\n', &mut line)
            .map_err(|_| "approval_token_ledger_unavailable")?;
        if read == 0 {
            return Ok(false);
        }
        if line.len() > MAX_LEDGER_LINE_BYTES && line.last() != Some(&b'\n') {
            return Err("approval_token_ledger_unavailable");
        }
        let text = std::str::from_utf8(&line)
            .map_err(|_| "approval_token_ledger_unavailable")?;
        if text.split_whitespace().next() == Some(token_id) {
            return Ok(true);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_published_vectors() {
        assert_eq!(
            hex_encode(&sha256(b"")),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            hex_encode(&sha256(b"abc")),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            hex_encode(&sha256(&[b'a'; 1_000_000])),
            "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"
        );
    }

    #[test]
    fn hmac_rfc4231_vectors() {
        // Test Case 1
        assert_eq!(
            hex_encode(&hmac_sha256(&[0x0b; 20], b"Hi There")),
            "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
        );
        // Test Case 2
        assert_eq!(
            hex_encode(&hmac_sha256(b"Jefe", b"what do ya want for nothing?")),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
        );
        // Test Case 6 (key longer than block size)
        assert_eq!(
            hex_encode(&hmac_sha256(
                &[0xaa; 131],
                b"Test Using Larger Than Block-Size Key - Hash Key First"
            )),
            "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54"
        );
    }

    fn credential() -> PaperCredential {
        PaperCredential {
            key: "PKTESTKEY123456".to_string(),
            secret: "test-secret-value-123456".to_string(),
        }
    }

    fn temp_state(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "osiris-broker-gateway-test-{}-{name}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("state dir");
        dir
    }

    #[test]
    fn token_single_use_and_tamper_refused() {
        let cred = credential();
        let fingerprint = "a".repeat(64);
        let nonce = "0123456789abcdef0123456789abcdef";
        let token = issue_token(&cred, &fingerprint, 2_000, nonce, 1_000).expect("issue");
        let state = temp_state("single-use");
        assert_eq!(consume_token(&cred, &state, &token, &fingerprint, 1_500), Ok(()));
        // Replay: same token, still unexpired, must refuse.
        assert_eq!(
            consume_token(&cred, &state, &token, &fingerprint, 1_501),
            Err("approval_token_already_consumed")
        );
        // A token bound to another order cannot be redirected.
        let other = "b".repeat(64);
        let token2 = issue_token(&cred, &fingerprint, 2_000, "fedcba9876543210fedcba9876543210", 1_000)
            .expect("issue2");
        assert_eq!(
            consume_token(&cred, &state, &token2, &other, 1_500),
            Err("approval_token_material_invalid")
        );
        // Tampered expiry breaks the MAC.
        let mut tampered = token2.clone();
        tampered.expires_at = 9_999_999;
        assert_eq!(
            consume_token(&cred, &state, &tampered, &fingerprint, 1_500),
            Err("approval_token_tampered")
        );
        // Expired token refuses even if never consumed.
        assert_eq!(
            consume_token(&cred, &state, &token2, &fingerprint, 2_000),
            Err("approval_token_expired")
        );
        let _ = std::fs::remove_dir_all(&state);
    }

    #[test]
    fn issue_refuses_long_lived_or_malformed() {
        let cred = credential();
        let fingerprint = "a".repeat(64);
        let nonce = "0123456789abcdef0123456789abcdef";
        assert_eq!(
            issue_token(&cred, &fingerprint, 1_000 + MAX_TOKEN_LIFETIME_SECONDS + 1, nonce, 1_000),
            Err("approval_token_expiry_invalid")
        );
        assert_eq!(
            issue_token(&cred, "not-hex", 2_000, nonce, 1_000),
            Err("approval_token_material_invalid")
        );
    }

    #[test]
    fn credential_file_permissions_and_shape() {
        let dir = temp_state("credential");
        let path = dir.join("paper-credential.txt");
        std::fs::write(&path, "key=PKTESTKEY123456\nsecret=test-secret-value-123456\n")
            .expect("write");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644))
                .expect("chmod 644");
            assert_eq!(
                load_credential(&path).map(|_| ()),
                Err("paper_credential_permissions_refused")
            );
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
                .expect("chmod 600");
        }
        let cred = load_credential(&path).expect("load");
        assert_eq!(cred.fingerprint().len(), 16);
        assert!(!cred.fingerprint().contains("PKTEST"));
        std::fs::write(&path, "key=placeholder-key\nsecret=test-secret-value-123456\n")
            .expect("write placeholder");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
                .expect("chmod");
        }
        assert_eq!(load_credential(&path).map(|_| ()), Err("paper_credential_invalid"));
        let _ = std::fs::remove_dir_all(&dir);
    }
    #[test]
    fn oversized_credential_and_corrupt_ledger_fail_closed() {
        let dir = temp_state("bounded-reads");
        let path = dir.join("paper-credential.txt");
        // Valid shape padded past the cap with a comment: refused as
        // invalid without needing the whole file in memory.
        let mut body = String::from("key=PKTESTKEY123456\n");
        body.push_str(&format!("#{}", "x".repeat(8192)));
        std::fs::write(&path, body).expect("write oversized");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
                .expect("chmod");
        }
        assert_eq!(
            load_credential(&path).map(|_| ()),
            Err("paper_credential_invalid")
        );
        // A directory is not a credential file on any platform.
        assert_eq!(
            load_credential(&dir).map(|_| ()),
            Err("paper_credential_permissions_refused")
        );

        // Corrupt ledger: one oversized line must fail closed, not
        // be skipped (skipping could re-admit a consumed token).
        let cred = credential();
        let fingerprint = "a".repeat(64);
        let token = issue_token(
            &cred,
            &fingerprint,
            2_000,
            "0123456789abcdef0123456789abcdef",
            1_000,
        )
        .expect("issue");
        std::fs::write(
            consumed_ledger_path(&dir),
            format!("{}\n", "x".repeat(MAX_LEDGER_LINE_BYTES * 4)),
        )
        .expect("write ledger");
        assert_eq!(
            consume_token(&cred, &dir, &token, &fingerprint, 1_500),
            Err("approval_token_ledger_unavailable")
        );
        // Non-UTF-8 ledger bytes also fail closed.
        std::fs::write(consumed_ledger_path(&dir), [0xff, 0xfe, b'\n']).expect("write ledger");
        assert_eq!(
            consume_token(&cred, &dir, &token, &fingerprint, 1_500),
            Err("approval_token_ledger_unavailable")
        );
        // A well-formed ledger recording another token still admits.
        std::fs::write(
            consumed_ledger_path(&dir),
            format!("{} {} 1000\n", "b".repeat(64), fingerprint),
        )
        .expect("write ledger");
        assert_eq!(consume_token(&cred, &dir, &token, &fingerprint, 1_500), Ok(()));
        let _ = std::fs::remove_dir_all(&dir);
    }

}
