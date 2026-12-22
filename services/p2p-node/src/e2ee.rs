//! Authenticated recipient-key binding primitives for OSIRIS P2P.
//!
//! Recipient-addressed application encryption for the live GossipSub path.
//! A key announcement is not a trust grant: callers must apply local
//! enrollment and revocation policy after cryptographic verification.

use base64::{engine::general_purpose::STANDARD_NO_PAD, Engine as _};
use chacha20poly1305::{aead::{Aead, Payload}, ChaCha20Poly1305, KeyInit, Nonce};
use hkdf::Hkdf;
use libp2p::{identity, PeerId};
use rand_core::{OsRng, RngCore};
use sha2::Sha256;
use serde::{Deserialize, Serialize};
use x25519_dalek::StaticSecret;
use zeroize::Zeroizing;

const KEY_BINDING_SCHEMA: &str = "osiris.p2p.key-binding.v1";
const MAX_KEY_BINDING_LIFETIME_SECS: u64 = 30 * 24 * 60 * 60;
const MAX_CLOCK_SKEW_SECS: u64 = 300;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct KeyBindingRecord {
    pub schema: String,
    pub peer_id: String,
    pub identity_public_key: String,
    pub transport_public_key: String,
    pub key_epoch: u64,
    pub issued_at: u64,
    pub expires_at: u64,
    pub signature: String,
}

#[derive(Serialize)]
struct UnsignedKeyBinding<'a> {
    schema: &'a str,
    peer_id: &'a str,
    identity_public_key: &'a str,
    transport_public_key: &'a str,
    key_epoch: u64,
    issued_at: u64,
    expires_at: u64,
}

/// Private X25519 key material remains local; only the public half is published.
pub struct TransportKeyPair {
    private_key: StaticSecret,
    pub public_key: [u8; 32],
}

impl TransportKeyPair {
    pub fn generate() -> Self {
        let private_key = StaticSecret::random();
        let public_key = x25519_dalek::PublicKey::from(&private_key).to_bytes();
        Self { private_key, public_key }
    }

    pub fn private_key(&self) -> &StaticSecret {
        &self.private_key
    }

    pub fn from_private_bytes(bytes: Zeroizing<[u8; 32]>) -> Self {
        let private_key = StaticSecret::from(*bytes);
        let public_key = x25519_dalek::PublicKey::from(&private_key).to_bytes();
        Self { private_key, public_key }
    }

    /// Copy of the secret for persistence; zeroized on drop. Callers must
    /// not copy it into a plain buffer that outlives the write.
    pub fn private_bytes(&self) -> Zeroizing<[u8; 32]> {
        Zeroizing::new(self.private_key.to_bytes())
    }
}

pub struct VerifiedKeyBinding {
    pub peer_id: PeerId,
    pub transport_public_key: [u8; 32],
    pub key_epoch: u64,
    pub identity_public_key: identity::PublicKey,
}

fn unsigned_bytes(record: &KeyBindingRecord) -> Result<Vec<u8>, &'static str> {
    let unsigned = UnsignedKeyBinding {
        schema: &record.schema,
        peer_id: &record.peer_id,
        identity_public_key: &record.identity_public_key,
        transport_public_key: &record.transport_public_key,
        key_epoch: record.key_epoch,
        issued_at: record.issued_at,
        expires_at: record.expires_at,
    };
    serde_json::to_vec(&unsigned).map_err(|_| "key_binding_serialization_failed")
}

/// Reject X25519 low-order points before accepting or advertising a key binding.
/// A fixed, non-secret scalar suffices for this public-key validation: low-order
/// inputs produce an all-zero result for every correctly clamped X25519 scalar.
fn validate_transport_public_key(public_key: &[u8; 32]) -> Result<(), &'static str> {
    let probe = StaticSecret::from([0x42; 32]);
    let public_key = x25519_dalek::PublicKey::from(*public_key);
    if !probe.diffie_hellman(&public_key).was_contributory() {
        return Err("invalid_low_order_transport_public_key");
    }
    Ok(())
}

/// Sign a node's X25519 public key with its existing libp2p Ed25519 identity.
pub fn create_key_binding(
    identity_key: &identity::Keypair,
    transport_public_key: &[u8; 32],
    key_epoch: u64,
    issued_at: u64,
    expires_at: u64,
) -> Result<KeyBindingRecord, &'static str> {
    if key_epoch == 0 || expires_at <= issued_at
        || expires_at - issued_at > MAX_KEY_BINDING_LIFETIME_SECS
    {
        return Err("invalid_key_binding_epoch_or_lifetime");
    }
    validate_transport_public_key(transport_public_key)?;

    let public_key = identity_key.public();
    let peer_id = PeerId::from_public_key(&public_key).to_string();
    let identity_public_key = STANDARD_NO_PAD.encode(public_key.encode_protobuf());
    let transport_public_key = STANDARD_NO_PAD.encode(transport_public_key);

    let mut record = KeyBindingRecord {
        schema: KEY_BINDING_SCHEMA.to_owned(),
        peer_id,
        identity_public_key,
        transport_public_key,
        key_epoch,
        issued_at,
        expires_at,
        signature: String::new(),
    };
    let signature = identity_key
        .sign(&unsigned_bytes(&record)?)
        .map_err(|_| "key_binding_sign_failed")?;
    record.signature = STANDARD_NO_PAD.encode(signature);
    Ok(record)
}

/// Verify signature, PeerId binding, validity window, and minimum accepted epoch.
/// Local enrollment/revocation policy must still be checked by the caller.
/// Verify the identity signature and PeerId binding without applying wall-clock expiry.
/// Used when loading persisted records so expired records still retain their anti-rollback epoch.
pub fn verify_key_binding_signature(
    record: &KeyBindingRecord,
) -> Result<VerifiedKeyBinding, &'static str> {
    if record.schema != KEY_BINDING_SCHEMA {
        return Err("unsupported_key_binding_schema");
    }
    if record.key_epoch == 0 {
        return Err("key_binding_epoch_rollback");
    }
    if record.peer_id.len() > 128 || record.identity_public_key.len() > 256
        || record.transport_public_key.len() != 43 || record.signature.len() != 86 {
        return Err("key_binding_field_size_invalid");
    }
    if record.expires_at <= record.issued_at
        || record.expires_at - record.issued_at > MAX_KEY_BINDING_LIFETIME_SECS
    {
        return Err("key_binding_expired_or_invalid_time");
    }

    let identity_bytes = STANDARD_NO_PAD
        .decode(&record.identity_public_key)
        .map_err(|_| "invalid_identity_public_key_encoding")?;
    let identity_public_key = identity::PublicKey::try_decode_protobuf(&identity_bytes)
        .map_err(|_| "invalid_identity_public_key")?;
    let peer_id = PeerId::from_public_key(&identity_public_key);
    if peer_id.to_string() != record.peer_id {
        return Err("key_binding_peer_id_mismatch");
    }

    let transport_bytes = STANDARD_NO_PAD
        .decode(&record.transport_public_key)
        .map_err(|_| "invalid_transport_public_key_encoding")?;
    let transport_public_key: [u8; 32] = transport_bytes
        .try_into()
        .map_err(|_| "invalid_transport_public_key_length")?;

    let signature = STANDARD_NO_PAD
        .decode(&record.signature)
        .map_err(|_| "invalid_key_binding_signature_encoding")?;
    if !identity_public_key.verify(&unsigned_bytes(record)?, &signature) {
        return Err("key_binding_signature_invalid");
    }
    validate_transport_public_key(&transport_public_key)?;

    Ok(VerifiedKeyBinding {
        peer_id,
        transport_public_key,
        key_epoch: record.key_epoch,
        identity_public_key,
    })
}

/// Verify signature, PeerId binding, validity window, and minimum accepted epoch.
pub fn verify_key_binding(
    record: &KeyBindingRecord,
    now: u64,
    minimum_epoch: u64,
) -> Result<VerifiedKeyBinding, &'static str> {
    if record.key_epoch < minimum_epoch {
        return Err("key_binding_epoch_rollback");
    }
    if record.issued_at > now.saturating_add(MAX_CLOCK_SKEW_SECS)
        || record.expires_at < now
    {
        return Err("key_binding_expired_or_invalid_time");
    }
    verify_key_binding_signature(record)
}

/// GossipSub and the peer-key store both reject bindings above this size.
/// A legitimate binding is a few hundred bytes.
pub const MAX_KEY_BINDING_BYTES: usize = 8192;

/// JSON decode only. Signature, epoch, and expiry stay in `verify_key_binding`.
pub fn decode_key_binding_bytes(bytes: &[u8]) -> Result<KeyBindingRecord, &'static str> {
    if bytes.is_empty() {
        return Err("key_binding_empty");
    }
    if bytes.len() > MAX_KEY_BINDING_BYTES {
        return Err("key_binding_too_large");
    }
    serde_json::from_slice(bytes).map_err(|_| "key_binding_invalid_json")
}

/// Application handshake screen. Checks the signature and PeerId binding
/// without the wall clock, so a fuzzer does not depend on the current time.
/// This is not the libp2p Noise handshake and it does not admit the peer.
pub fn screen_key_binding_bytes(bytes: &[u8]) -> Result<KeyBindingRecord, &'static str> {
    let record = decode_key_binding_bytes(bytes)?;
    verify_key_binding_signature(&record)?;
    Ok(record)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recipient_envelope_round_trips_and_rejects_wrong_recipient() {
        let sender = identity::Keypair::generate_ed25519();
        let sender_transport = TransportKeyPair::generate();
        let recipient = identity::Keypair::generate_ed25519();
        let recipient_transport = TransportKeyPair::generate();
        let sender_record = create_key_binding(&sender, &sender_transport.public_key, 1, 100, 200).unwrap();
        let sender_binding = verify_key_binding(&sender_record, 150, 1).unwrap();
        let recipient_peer = PeerId::from(recipient.public());
        let envelope = encrypt_for_recipient(&sender, 1, &recipient_peer.to_string(), &recipient_transport.public_key, 1, b"observation", 150, 180).unwrap();
        let plaintext = decrypt_for_recipient(&envelope, &sender_binding, &recipient_peer, 1, recipient_transport.private_key(), 160).unwrap();
        assert_eq!(plaintext, b"observation");
        let wrong_peer = PeerId::random();
        assert_eq!(decrypt_for_recipient(&envelope, &sender_binding, &wrong_peer, 1, recipient_transport.private_key(), 160).err().unwrap(), "envelope_identity_or_time_check_failed");
        let wrong_transport = TransportKeyPair::generate();
        assert_eq!(decrypt_for_recipient(&envelope, &sender_binding, &recipient_peer, 1, wrong_transport.private_key(), 160).err().unwrap(), "envelope_decryption_failed");
    }

    #[test]
    fn rejects_tampered_ciphertext_before_decryption() {
        let sender = identity::Keypair::generate_ed25519();
        let sender_transport = TransportKeyPair::generate();
        let recipient = identity::Keypair::generate_ed25519();
        let recipient_transport = TransportKeyPair::generate();
        let sender_record = create_key_binding(&sender, &sender_transport.public_key, 1, 100, 200).unwrap();
        let sender_binding = verify_key_binding(&sender_record, 150, 1).unwrap();
        let recipient_peer = PeerId::from(recipient.public());
        let mut envelope = encrypt_for_recipient(&sender, 1, &recipient_peer.to_string(), &recipient_transport.public_key, 1, b"observation", 150, 180).unwrap();
        envelope.ciphertext = STANDARD_NO_PAD.encode(b"tampered");
        assert_eq!(decrypt_for_recipient(&envelope, &sender_binding, &recipient_peer, 1, recipient_transport.private_key(), 160).err().unwrap(), "envelope_signature_invalid");
    }

    #[test]
    fn signed_key_binding_round_trips_and_binds_peer_identity() {
        let identity = identity::Keypair::generate_ed25519();
        let transport = TransportKeyPair::generate();
        let record = create_key_binding(&identity, &transport.public_key, 1, 100, 200).unwrap();
        let verified = verify_key_binding(&record, 150, 1).unwrap();
        assert_eq!(verified.peer_id, PeerId::from(identity.public()));
        assert_eq!(verified.transport_public_key, transport.public_key);
        assert_eq!(verified.key_epoch, 1);
    }

    #[test]
    fn rejects_tampered_transport_key() {
        let identity = identity::Keypair::generate_ed25519();
        let transport = TransportKeyPair::generate();
        let mut record = create_key_binding(&identity, &transport.public_key, 1, 100, 200).unwrap();
        record.transport_public_key = STANDARD_NO_PAD.encode([7_u8; 32]);
        assert_eq!(
            verify_key_binding(&record, 150, 1).err().unwrap(),
            "key_binding_signature_invalid"
        );
    }

    #[test]
    fn rejects_epoch_rollback_and_expired_binding() {
        let identity = identity::Keypair::generate_ed25519();
        let transport = TransportKeyPair::generate();
        let record = create_key_binding(&identity, &transport.public_key, 2, 100, 200).unwrap();
        assert_eq!(
            verify_key_binding(&record, 150, 3).err().unwrap(),
            "key_binding_epoch_rollback"
        );
        assert_eq!(
            verify_key_binding(&record, 201, 1).err().unwrap(),
            "key_binding_expired_or_invalid_time"
        );
    }

    #[test]
    fn rejects_peer_id_substitution() {
        let identity = identity::Keypair::generate_ed25519();
        let other = identity::Keypair::generate_ed25519();
        let transport = TransportKeyPair::generate();
        let mut record = create_key_binding(&identity, &transport.public_key, 1, 100, 200).unwrap();
        record.peer_id = PeerId::from(other.public()).to_string();
        assert_eq!(
            verify_key_binding(&record, 150, 1).err().unwrap(),
            "key_binding_peer_id_mismatch"
        );
    }

    #[test]
    fn rejects_non_contributory_transport_key_bindings_even_when_signed() {
        let identity = identity::Keypair::generate_ed25519();
        let transport = TransportKeyPair::generate();
        // Zero and the order-one point both annihilate a clamped X25519 scalar.
        let mut order_one = [0u8; 32];
        order_one[0] = 1;
        for low_order in [[0u8; 32], order_one] {
            assert_eq!(
                create_key_binding(&identity, &low_order, 1, 100, 200).err(),
                Some("invalid_low_order_transport_public_key"),
            );
            let mut record = create_key_binding(&identity, &transport.public_key, 1, 100, 200).unwrap();
            record.transport_public_key = STANDARD_NO_PAD.encode(low_order);
            record.signature = STANDARD_NO_PAD.encode(identity.sign(&unsigned_bytes(&record).unwrap()).unwrap());
            assert_eq!(
                verify_key_binding(&record, 150, 1).err(),
                Some("invalid_low_order_transport_public_key"),
            );
        }
    }

    #[test]
    fn binding_lifetime_checks_do_not_overflow_at_timestamp_limits() {
        let identity = identity::Keypair::generate_ed25519();
        let transport = TransportKeyPair::generate();
        let record = create_key_binding(&identity, &transport.public_key, 1, u64::MAX - 100, u64::MAX).unwrap();
        assert!(verify_key_binding(&record, u64::MAX - 1, 1).is_ok());
        assert_eq!(
            create_key_binding(&identity, &transport.public_key, 1, u64::MAX, 0).err(),
            Some("invalid_key_binding_epoch_or_lifetime"),
        );
    }
}


const ENCRYPTED_ENVELOPE_SCHEMA: &str = "osiris.p2p.encrypted-envelope.v1";
const MAX_ENVELOPE_LIFETIME_SECS: u64 = 24 * 60 * 60;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EncryptedEnvelope {
    pub schema: String,
    pub sender_peer_id: String,
    pub recipient_peer_id: String,
    pub sender_key_epoch: u64,
    pub recipient_key_epoch: u64,
    pub ephemeral_public_key: String,
    pub salt: String,
    pub nonce: String,
    pub message_id: String,
    pub created_at: u64,
    pub expires_at: u64,
    pub ciphertext: String,
    pub signature: String,
}

#[derive(Serialize)]
struct EnvelopeAad<'a> {
    schema: &'a str,
    sender_peer_id: &'a str,
    recipient_peer_id: &'a str,
    sender_key_epoch: u64,
    recipient_key_epoch: u64,
    ephemeral_public_key: &'a str,
    salt: &'a str,
    nonce: &'a str,
    message_id: &'a str,
    created_at: u64,
    expires_at: u64,
}

fn envelope_aad(envelope: &EncryptedEnvelope) -> Result<Vec<u8>, &'static str> {
    serde_json::to_vec(&EnvelopeAad {
        schema: &envelope.schema,
        sender_peer_id: &envelope.sender_peer_id,
        recipient_peer_id: &envelope.recipient_peer_id,
        sender_key_epoch: envelope.sender_key_epoch,
        recipient_key_epoch: envelope.recipient_key_epoch,
        ephemeral_public_key: &envelope.ephemeral_public_key,
        salt: &envelope.salt,
        nonce: &envelope.nonce,
        message_id: &envelope.message_id,
        created_at: envelope.created_at,
        expires_at: envelope.expires_at,
    }).map_err(|_| "envelope_aad_serialization_failed")
}

fn derive_message_key(
    shared_secret: &[u8; 32],
    salt: &[u8],
    sender_peer_id: &str,
    recipient_peer_id: &str,
    sender_epoch: u64,
    recipient_epoch: u64,
    message_id: &str,
) -> Result<Zeroizing<[u8; 32]>, &'static str> {
    // Constant-time all-zero test: fold every byte, never short-circuit on
    // the position of the first nonzero byte of a secret.
    if shared_secret.iter().fold(0u8, |acc, byte| acc | byte) == 0 {
        return Err("invalid_low_order_shared_secret");
    }
    let hkdf = Hkdf::<Sha256>::new(Some(salt), shared_secret);
    let info = format!(
        "OSIRIS-EYE-P2P-E2EE-v1|{sender_peer_id}|{recipient_peer_id}|{sender_epoch}|{recipient_epoch}|{message_id}"
    );
    let mut key = Zeroizing::new([0u8; 32]);
    hkdf.expand(info.as_bytes(), &mut *key).map_err(|_| "hkdf_expand_failed")?;
    Ok(key)
}

/// Encrypt one payload for exactly one recipient. Call once per recipient; do not reuse envelopes.
pub fn encrypt_for_recipient(
    sender_identity: &identity::Keypair,
    sender_key_epoch: u64,
    recipient_peer_id: &str,
    recipient_transport_public_key: &[u8; 32],
    recipient_key_epoch: u64,
    plaintext: &[u8],
    created_at: u64,
    expires_at: u64,
) -> Result<EncryptedEnvelope, &'static str> {
    if plaintext.len() > 1_048_576
        || recipient_peer_id.len() > 128 || recipient_peer_id.parse::<PeerId>().is_err()
        || sender_key_epoch == 0
        || recipient_key_epoch == 0
        || expires_at <= created_at
        || expires_at - created_at > MAX_ENVELOPE_LIFETIME_SECS
    {
        return Err("invalid_envelope_input");
    }

    let sender_peer_id = PeerId::from_public_key(&sender_identity.public()).to_string();
    let ephemeral_secret = StaticSecret::random();
    let ephemeral_public = x25519_dalek::PublicKey::from(&ephemeral_secret);
    let recipient_public = x25519_dalek::PublicKey::from(*recipient_transport_public_key);
    let shared = ephemeral_secret.diffie_hellman(&recipient_public);
    let mut salt = [0u8; 32];
    let mut nonce = [0u8; 12];
    let mut random_id = [0u8; 16];
    OsRng.fill_bytes(&mut salt);
    OsRng.fill_bytes(&mut nonce);
    OsRng.fill_bytes(&mut random_id);

    let mut envelope = EncryptedEnvelope {
        schema: ENCRYPTED_ENVELOPE_SCHEMA.to_owned(),
        sender_peer_id,
        recipient_peer_id: recipient_peer_id.to_owned(),
        sender_key_epoch,
        recipient_key_epoch,
        ephemeral_public_key: STANDARD_NO_PAD.encode(ephemeral_public.to_bytes()),
        salt: STANDARD_NO_PAD.encode(salt),
        nonce: STANDARD_NO_PAD.encode(nonce),
        message_id: STANDARD_NO_PAD.encode(random_id),
        created_at,
        expires_at,
        ciphertext: String::new(),
        signature: String::new(),
    };
    let aad = envelope_aad(&envelope)?;
    let key = derive_message_key(
        shared.as_bytes(), &salt, &envelope.sender_peer_id, recipient_peer_id,
        sender_key_epoch, recipient_key_epoch, &envelope.message_id,
    )?;
    let cipher = ChaCha20Poly1305::new_from_slice(&*key).map_err(|_| "invalid_aead_key")?;
    let ciphertext = cipher.encrypt(Nonce::from_slice(&nonce), Payload { msg: plaintext, aad: &aad })
        .map_err(|_| "envelope_encryption_failed")?;
    envelope.ciphertext = STANDARD_NO_PAD.encode(ciphertext);
    let mut signed = aad;
    signed.extend_from_slice(&STANDARD_NO_PAD.decode(&envelope.ciphertext).map_err(|_| "ciphertext_encoding_failed")?);
    let signature = sender_identity.sign(&signed).map_err(|_| "envelope_sign_failed")?;
    envelope.signature = STANDARD_NO_PAD.encode(signature);
    Ok(envelope)
}

/// Verify sender binding/signature and recipient/epoch before decrypting.
pub fn decrypt_for_recipient(
    envelope: &EncryptedEnvelope,
    sender_binding: &VerifiedKeyBinding,
    recipient_peer_id: &PeerId,
    recipient_key_epoch: u64,
    recipient_private_key: &StaticSecret,
    now: u64,
) -> Result<Vec<u8>, &'static str> {
    if envelope.schema != ENCRYPTED_ENVELOPE_SCHEMA
        || envelope.sender_peer_id != sender_binding.peer_id.to_string()
        || envelope.sender_key_epoch != sender_binding.key_epoch
        || envelope.recipient_peer_id != recipient_peer_id.to_string()
        || envelope.recipient_key_epoch != recipient_key_epoch
        || envelope.created_at > now.saturating_add(MAX_CLOCK_SKEW_SECS)
        || envelope.expires_at < now
        || envelope.expires_at <= envelope.created_at
        || envelope.expires_at - envelope.created_at > MAX_ENVELOPE_LIFETIME_SECS
        || envelope.message_id.is_empty()
        || envelope.message_id.len() > 64
    {
        return Err("envelope_identity_or_time_check_failed");
    }

    if envelope.sender_peer_id.len() > 128 || envelope.recipient_peer_id.len() > 128
        || envelope.ephemeral_public_key.len() != 43
        || envelope.salt.len() != 43
        || envelope.nonce.len() != 16
        || envelope.message_id.len() != 22
        || envelope.signature.len() != 86
        || envelope.ciphertext.len() > 1_398_123 {
        return Err("envelope_field_size_invalid");
    }
    let message_id = STANDARD_NO_PAD.decode(&envelope.message_id)
        .map_err(|_| "invalid_message_id_encoding")?;
    if message_id.len() != 16 { return Err("invalid_message_id_length"); }
    let ephemeral_bytes = STANDARD_NO_PAD.decode(&envelope.ephemeral_public_key)
        .map_err(|_| "invalid_ephemeral_key_encoding")?;
    let ephemeral_bytes: [u8; 32] = ephemeral_bytes.try_into()
        .map_err(|_| "invalid_ephemeral_key_length")?;
    if STANDARD_NO_PAD.encode(ephemeral_bytes) != envelope.ephemeral_public_key {
        return Err("invalid_ephemeral_key_encoding");
    }
    let salt = STANDARD_NO_PAD.decode(&envelope.salt).map_err(|_| "invalid_salt_encoding")?;
    if salt.len() != 32 || STANDARD_NO_PAD.encode(&salt) != envelope.salt {
        return Err("invalid_salt_length");
    }
    let nonce = STANDARD_NO_PAD.decode(&envelope.nonce).map_err(|_| "invalid_nonce_encoding")?;
    let nonce: [u8; 12] = nonce.try_into().map_err(|_| "invalid_nonce_length")?;
    if STANDARD_NO_PAD.encode(nonce) != envelope.nonce {
        return Err("invalid_nonce_encoding");
    }
    let ciphertext = STANDARD_NO_PAD.decode(&envelope.ciphertext)
        .map_err(|_| "invalid_ciphertext_encoding")?;
    if ciphertext.len() > 1_048_592 { return Err("ciphertext_too_large"); }
    // Canonical text form: the signature covers decoded ciphertext, so a
    // pad-bit variant would otherwise change the wire bytes (and the
    // receipt envelope digest) without invalidating the signature.
    if STANDARD_NO_PAD.encode(&ciphertext) != envelope.ciphertext {
        return Err("invalid_ciphertext_encoding");
    }

    let aad = envelope_aad(envelope)?;
    let signature = STANDARD_NO_PAD.decode(&envelope.signature)
        .map_err(|_| "invalid_envelope_signature_encoding")?;
    let mut signed = aad.clone();
    signed.extend_from_slice(&ciphertext);
    if !sender_binding.identity_public_key.verify(&signed, &signature) {
        return Err("envelope_signature_invalid");
    }

    let ephemeral_public = x25519_dalek::PublicKey::from(ephemeral_bytes);
    let shared = recipient_private_key.diffie_hellman(&ephemeral_public);
    let key = derive_message_key(
        shared.as_bytes(), &salt, &envelope.sender_peer_id, &envelope.recipient_peer_id,
        envelope.sender_key_epoch, envelope.recipient_key_epoch, &envelope.message_id,
    )?;
    let cipher = ChaCha20Poly1305::new((&*key).into());
    cipher.decrypt(Nonce::from_slice(&nonce), Payload { msg: &ciphertext, aad: &aad })
        .map_err(|_| "envelope_decryption_failed")
}

/// Matches GossipSub `max_transmit_size` on the core node.
pub const MAX_ENVELOPE_BYTES: usize = 2 * 1024 * 1024;

/// JSON decode only. Recipient, time, signature, and plaintext stay in
/// `decrypt_for_recipient`.
pub fn decode_encrypted_envelope_bytes(bytes: &[u8]) -> Result<EncryptedEnvelope, &'static str> {
    if bytes.is_empty() {
        return Err("envelope_empty");
    }
    if bytes.len() > MAX_ENVELOPE_BYTES {
        return Err("envelope_too_large");
    }
    serde_json::from_slice(bytes).map_err(|_| "envelope_invalid_json")
}

/// Field size and canonical encoding checks that do not need the recipient key.
/// A passing screen is not decryption and is not a delivery receipt.
pub fn screen_encrypted_envelope(envelope: &EncryptedEnvelope) -> Result<(), &'static str> {
    if envelope.schema != ENCRYPTED_ENVELOPE_SCHEMA {
        return Err("envelope_schema_invalid");
    }
    if envelope.sender_key_epoch == 0 || envelope.recipient_key_epoch == 0
        || envelope.expires_at <= envelope.created_at
        || envelope.expires_at - envelope.created_at > MAX_ENVELOPE_LIFETIME_SECS
    {
        return Err("envelope_field_size_invalid");
    }
    if envelope.sender_peer_id.len() > 128 || envelope.recipient_peer_id.len() > 128
        || envelope.sender_peer_id.parse::<PeerId>().is_err()
        || envelope.recipient_peer_id.parse::<PeerId>().is_err()
        || envelope.ephemeral_public_key.len() != 43
        || envelope.salt.len() != 43
        || envelope.nonce.len() != 16
        || envelope.message_id.len() != 22
        || envelope.signature.len() != 86
        || envelope.ciphertext.len() > 1_398_123
    {
        return Err("envelope_field_size_invalid");
    }
    let message_id = STANDARD_NO_PAD.decode(&envelope.message_id)
        .map_err(|_| "invalid_message_id_encoding")?;
    if message_id.len() != 16 || STANDARD_NO_PAD.encode(&message_id) != envelope.message_id {
        return Err("invalid_message_id_length");
    }
    let ephemeral_bytes = STANDARD_NO_PAD.decode(&envelope.ephemeral_public_key)
        .map_err(|_| "invalid_ephemeral_key_encoding")?;
    let ephemeral_bytes: [u8; 32] = ephemeral_bytes.try_into()
        .map_err(|_| "invalid_ephemeral_key_length")?;
    if STANDARD_NO_PAD.encode(ephemeral_bytes) != envelope.ephemeral_public_key {
        return Err("invalid_ephemeral_key_encoding");
    }
    validate_transport_public_key(&ephemeral_bytes)?;
    let salt = STANDARD_NO_PAD.decode(&envelope.salt).map_err(|_| "invalid_salt_encoding")?;
    if salt.len() != 32 || STANDARD_NO_PAD.encode(&salt) != envelope.salt {
        return Err("invalid_salt_length");
    }
    let nonce = STANDARD_NO_PAD.decode(&envelope.nonce).map_err(|_| "invalid_nonce_encoding")?;
    if nonce.len() != 12 || STANDARD_NO_PAD.encode(&nonce) != envelope.nonce {
        return Err("invalid_nonce_length");
    }
    let ciphertext = STANDARD_NO_PAD.decode(&envelope.ciphertext)
        .map_err(|_| "invalid_ciphertext_encoding")?;
    if ciphertext.len() > 1_048_592 { return Err("ciphertext_too_large"); }
    if STANDARD_NO_PAD.encode(&ciphertext) != envelope.ciphertext {
        return Err("invalid_ciphertext_encoding");
    }
    let signature = STANDARD_NO_PAD.decode(&envelope.signature)
        .map_err(|_| "invalid_envelope_signature_encoding")?;
    if signature.len() != 64 || STANDARD_NO_PAD.encode(&signature) != envelope.signature {
        return Err("invalid_envelope_signature_encoding");
    }
    Ok(())
}

pub fn screen_encrypted_envelope_bytes(bytes: &[u8]) -> Result<(), &'static str> {
    screen_encrypted_envelope(&decode_encrypted_envelope_bytes(bytes)?)
}


#[cfg(test)]
mod adversarial_envelope_tests {
    use super::*;

    struct Fixture {
        sender_binding: VerifiedKeyBinding,
        sender_identity: identity::Keypair,
        recipient_peer: PeerId,
        recipient_transport: TransportKeyPair,
    }

    fn fixture() -> Fixture {
        let sender_identity = identity::Keypair::generate_ed25519();
        let sender_transport = TransportKeyPair::generate();
        let recipient_identity = identity::Keypair::generate_ed25519();
        let recipient_transport = TransportKeyPair::generate();
        let sender_record = create_key_binding(
            &sender_identity, &sender_transport.public_key, 1, 100, 300,
        ).unwrap();
        let sender_binding = verify_key_binding(&sender_record, 150, 1).unwrap();
        Fixture {
            sender_binding,
            sender_identity,
            recipient_peer: PeerId::from(recipient_identity.public()),
            recipient_transport,
        }
    }

    fn envelope(f: &Fixture) -> EncryptedEnvelope {
        encrypt_for_recipient(
            &f.sender_identity, 1, &f.recipient_peer.to_string(),
            &f.recipient_transport.public_key, 1, b"adversarial-test-payload",
            150, 180,
        ).unwrap()
    }

    fn decrypt(f: &Fixture, envelope: &EncryptedEnvelope, now: u64) -> Result<Vec<u8>, &'static str> {
        decrypt_for_recipient(
            envelope, &f.sender_binding, &f.recipient_peer, 1,
            f.recipient_transport.private_key(), now,
        )
    }

    fn resign(f: &Fixture, envelope: &mut EncryptedEnvelope) {
        let mut signed = envelope_aad(envelope).unwrap();
        signed.extend_from_slice(&STANDARD_NO_PAD.decode(&envelope.ciphertext).unwrap());
        envelope.signature = STANDARD_NO_PAD.encode(f.sender_identity.sign(&signed).unwrap());
    }

    #[test]
    fn rejects_noncanonical_ciphertext_encoding_variant() {
        // Ciphertext is signed in decoded form, so a pad-bit variant of the
        // base64 text would keep the signature valid while changing the
        // exact wire bytes (and therefore the receipt envelope digest)
        // unless canonical encoding is enforced on decrypt and screen.
        let f = fixture();
        let mut e = encrypt_for_recipient(
            &f.sender_identity, 1, &f.recipient_peer.to_string(),
            &f.recipient_transport.public_key, 1, b"0123456789",
            150, 180,
        ).unwrap();
        assert_eq!(e.ciphertext.len() % 4, 3);
        const ALPHABET: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let mut bytes = e.ciphertext.clone().into_bytes();
        let last = bytes.len() - 1;
        let idx = ALPHABET.iter().position(|c| *c == bytes[last]).unwrap();
        bytes[last] = ALPHABET[idx ^ 1];
        e.ciphertext = String::from_utf8(bytes).unwrap();
        assert!(decrypt(&f, &e, 160).is_err(), "pad-bit ciphertext variant decrypted");
        assert!(screen_encrypted_envelope(&e).is_err(), "pad-bit ciphertext variant screened ok");
    }

    #[test]
    fn signed_low_order_ephemeral_keys_cannot_bypass_shared_secret_check() {
        let f = fixture();
        let mut order_one = [0u8; 32];
        order_one[0] = 1;
        for low_order in [[0u8; 32], order_one] {
            let mut e = envelope(&f);
            e.ephemeral_public_key = STANDARD_NO_PAD.encode(low_order);
            resign(&f, &mut e);
            assert_eq!(decrypt(&f, &e, 160).err(), Some("invalid_low_order_shared_secret"));
            assert_eq!(
                encrypt_for_recipient(
                    &f.sender_identity, 1, &f.recipient_peer.to_string(),
                    &low_order, 1, b"must not encrypt", 150, 180,
                ).err(),
                Some("invalid_low_order_shared_secret"),
            );
        }
    }

    #[test]
    fn rejects_malformed_or_noncanonical_message_ids_even_when_signed() {
        let f = fixture();
        // Both have the required text length, but neither encodes a canonical
        // 16-byte ID: the first is not base64; the second has nonzero pad bits.
        for message_id in ["!!!!!!!!!!!!!!!!!!!!!!", "AAAAAAAAAAAAAAAAAAAAAB"] {
            let mut e = envelope(&f);
            e.message_id = message_id.to_owned();
            resign(&f, &mut e);
            assert_eq!(decrypt(&f, &e, 160).err(), Some("invalid_message_id_encoding"));
        }
    }

    #[test]
    fn rejects_oversized_ciphertext_before_decoding_or_signature_work() {
        let f = fixture();
        let mut e = envelope(&f);
        e.ciphertext = "A".repeat(1_398_124);
        e.signature = "!".repeat(86);
        assert_eq!(decrypt(&f, &e, 160).err(), Some("envelope_field_size_invalid"));
    }

    #[test]
    fn refuses_to_encrypt_for_invalid_peer_identifier() {
        let f = fixture();
        assert_eq!(
            encrypt_for_recipient(
                &f.sender_identity, 1, "not|a|peer", &f.recipient_transport.public_key,
                1, b"payload", 150, 180,
            ).err(),
            Some("invalid_envelope_input"),
        );
    }

    #[test]
    fn envelope_lifetime_checks_do_not_overflow_at_timestamp_limits() {
        let f = fixture();
        let e = encrypt_for_recipient(
            &f.sender_identity, 1, &f.recipient_peer.to_string(),
            &f.recipient_transport.public_key, 1, b"near-timestamp-limit",
            u64::MAX - 100, u64::MAX,
        ).unwrap();
        assert_eq!(decrypt(&f, &e, u64::MAX - 1).unwrap(), b"near-timestamp-limit");
        let mut invalid = e;
        invalid.created_at = u64::MAX;
        invalid.expires_at = 0;
        assert_eq!(decrypt(&f, &invalid, u64::MAX).err(), Some("envelope_identity_or_time_check_failed"));
    }

    #[test]
    fn rejects_envelope_after_expiry() {
        let f = fixture();
        let e = envelope(&f);
        assert_eq!(
            decrypt(&f, &e, 181).err(),
            Some("envelope_identity_or_time_check_failed"),
        );
    }

    #[test]
    fn rejects_envelope_created_beyond_allowed_clock_skew() {
        let f = fixture();
        let e = encrypt_for_recipient(
            &f.sender_identity, 1, &f.recipient_peer.to_string(),
            &f.recipient_transport.public_key, 1, b"future",
            1_000, 1_100,
        ).unwrap();
        assert_eq!(
            decrypt(&f, &e, 150).err(),
            Some("envelope_identity_or_time_check_failed"),
        );
    }

    #[test]
    fn rejects_wrong_recipient_key_epoch() {
        let f = fixture();
        let e = envelope(&f);
        assert_eq!(
            decrypt_for_recipient(
                &e, &f.sender_binding, &f.recipient_peer, 2,
                f.recipient_transport.private_key(), 160,
            ).err(),
            Some("envelope_identity_or_time_check_failed"),
        );
    }

    #[test]
    fn rejects_signed_metadata_tampering() {
        let f = fixture();
        let mut e = envelope(&f);
        e.expires_at = 181;
        assert_eq!(decrypt(&f, &e, 160).err(), Some("envelope_signature_invalid"));
    }

    #[test]
    fn rejects_malformed_ciphertext_encoding() {
        let f = fixture();
        let mut e = envelope(&f);
        e.ciphertext = "!not-base64!".into();
        assert_eq!(decrypt(&f, &e, 160).err(), Some("invalid_ciphertext_encoding"));
    }

    #[test]
    fn impersonated_binding_and_sender_fail_closed() {
        let f = fixture();
        let attacker = identity::Keypair::generate_ed25519();
        let attacker_transport = TransportKeyPair::generate();
        let mut forged_binding = create_key_binding(
            &attacker, &attacker_transport.public_key, 1, 100, 300,
        ).unwrap();
        forged_binding.peer_id = f.sender_binding.peer_id.to_string();
        forged_binding.signature = STANDARD_NO_PAD.encode(
            attacker.sign(&unsigned_bytes(&forged_binding).unwrap()).unwrap(),
        );
        assert_eq!(
            verify_key_binding(&forged_binding, 150, 1).err(),
            Some("key_binding_peer_id_mismatch"),
        );

        let mut impersonated = encrypt_for_recipient(
            &attacker, 1, &f.recipient_peer.to_string(),
            &f.recipient_transport.public_key, 1, b"forged-observation", 150, 180,
        ).unwrap();
        impersonated.sender_peer_id = f.sender_binding.peer_id.to_string();
        impersonated.sender_key_epoch = f.sender_binding.key_epoch;
        let mut signed = envelope_aad(&impersonated).unwrap();
        signed.extend_from_slice(&STANDARD_NO_PAD.decode(&impersonated.ciphertext).unwrap());
        impersonated.signature = STANDARD_NO_PAD.encode(attacker.sign(&signed).unwrap());
        assert_eq!(decrypt(&f, &impersonated, 160).err(), Some("envelope_signature_invalid"));

        let rotated_transport = TransportKeyPair::generate();
        let rotated = create_key_binding(
            &f.sender_identity, &rotated_transport.public_key, 2, 100, 300,
        ).unwrap();
        let rotated_binding = verify_key_binding(&rotated, 150, 1).unwrap();
        let original = envelope(&f);
        assert_eq!(
            decrypt_for_recipient(
                &original, &rotated_binding, &f.recipient_peer, 1,
                f.recipient_transport.private_key(), 160,
            ).err(),
            Some("envelope_identity_or_time_check_failed"),
        );
        assert_eq!(decrypt(&f, &original, 160).unwrap(), b"adversarial-test-payload");
    }

    #[test]
    fn stale_nonce_copied_onto_another_envelope_fails_closed() {
        let f = fixture();
        let original = envelope(&f);
        let mut stale = envelope(&f);
        if stale.nonce == original.nonce {
            stale.nonce = STANDARD_NO_PAD.encode([9u8; 12]);
        } else {
            stale.nonce = original.nonce.clone();
        }
        resign(&f, &mut stale);
        assert_eq!(decrypt(&f, &stale, 160).err(), Some("envelope_decryption_failed"));
        assert_eq!(decrypt(&f, &original, 160).unwrap(), b"adversarial-test-payload");
        assert_eq!(decrypt(&f, &original, 160).unwrap(), b"adversarial-test-payload");
    }

    #[test]
    fn rejects_envelope_lifetime_over_limit_at_creation() {
        let f = fixture();
        assert_eq!(
            encrypt_for_recipient(
                &f.sender_identity, 1, &f.recipient_peer.to_string(),
                &f.recipient_transport.public_key, 1, b"too-long",
                100, 100 + MAX_ENVELOPE_LIFETIME_SECS + 1,
            ).err(),
            Some("invalid_envelope_input"),
        );
    }
}

#[cfg(test)]
mod known_answer_tests {
    use super::*;

    fn hex(bytes: &[u8]) -> String {
        bytes.iter().map(|b| format!("{b:02x}")).collect()
    }

    #[test]
    fn x25519_matches_rfc7748_vector() {
        // RFC 7748 section 6.1: Alice's private/public key pair.
        let alice_private: [u8; 32] = [
            0x77, 0x07, 0x6d, 0x0a, 0x73, 0x18, 0xa5, 0x7d, 0x3c, 0x16, 0xc1, 0x72,
            0x51, 0xb2, 0x66, 0x45, 0xdf, 0x4c, 0x2f, 0x87, 0xeb, 0xc0, 0x99, 0x2a,
            0xb1, 0x77, 0xfb, 0xa5, 0x1d, 0xb9, 0x2c, 0x2a,
        ];
        let pair = TransportKeyPair::from_private_bytes(Zeroizing::new(alice_private));
        assert_eq!(
            hex(&pair.public_key),
            "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a",
        );
        // RFC 7748 section 5.2 first vector: X25519(scalar, u-coordinate).
        let scalar = StaticSecret::from([
            0xa5, 0x46, 0xe3, 0x6b, 0xf0, 0x52, 0x7c, 0x9d, 0x3b, 0x16, 0x15, 0x4b,
            0x82, 0x46, 0x5e, 0xdd, 0x62, 0x14, 0x4c, 0x0a, 0xc1, 0xfc, 0x5a, 0x18,
            0x50, 0x6a, 0x22, 0x44, 0xba, 0x44, 0x9a, 0xc4,
        ]);
        let u = x25519_dalek::PublicKey::from([
            0xe6, 0xdb, 0x68, 0x67, 0x58, 0x30, 0x30, 0xdb, 0x35, 0x94, 0xc1, 0xa4,
            0x24, 0xb1, 0x5f, 0x7c, 0x72, 0x66, 0x24, 0xec, 0x26, 0xb3, 0x35, 0x3b,
            0x10, 0xa9, 0x03, 0xa6, 0xd0, 0xab, 0x1c, 0x4c,
        ]);
        assert_eq!(
            hex(scalar.diffie_hellman(&u).as_bytes()),
            "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552",
        );
    }

    #[test]
    fn derive_message_key_matches_independent_hkdf_vector() {
        // Expected value computed with a hand-rolled RFC 5869 HKDF-SHA256
        // (Python hmac/hashlib), not with the hkdf crate under test:
        // IKM=00..1f, salt=20..3f,
        // info="OSIRIS-EYE-P2P-E2EE-v1|sender-peer|recipient-peer|3|5|message-id-kat".
        let shared: [u8; 32] = core::array::from_fn(|i| i as u8);
        let salt: [u8; 32] = core::array::from_fn(|i| (i + 32) as u8);
        let key = derive_message_key(
            &shared, &salt, "sender-peer", "recipient-peer", 3, 5, "message-id-kat",
        )
        .unwrap();
        assert_eq!(
            hex(&*key),
            "78475cb7b6e5a61fa18da19965c8b8431dcacf3aeac9ff5835de77ca6221d405",
        );
        assert_eq!(
            derive_message_key(&[0u8; 32], &salt, "s", "r", 1, 1, "m").err(),
            Some("invalid_low_order_shared_secret"),
        );
    }
}
