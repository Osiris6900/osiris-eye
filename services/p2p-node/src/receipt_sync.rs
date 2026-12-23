//! Wire codec for receipt anti-entropy (partition recovery / multi-node
//! sync), the transport half of `convergence::ReceiptSyncGuard`.
//!
//! The guard's digest pages and reconcile plan existed as library
//! primitives, but nothing ever exchanged them: after a partition
//! healed, nodes had no way to learn which verified receipts the other
//! side committed, so catch-up never happened. This module defines the
//! bounded gossip frames that carry that exchange:
//!
//! * `sync_request`: "send me your receipt digest page at `offset`".
//! * `digest_page`: one sorted page of `(recipient, message_id,
//!   envelope_sha256)` digests, addressed to one requester.
//!
//! Safety bounds, all enforced on decode (untrusted peer input):
//! frame size cap, exact schema, unknown fields rejected, entry count
//! capped well under the guard's page bound, ids/digests validated with
//! the same rules the guard applies, and offsets bounded by the guard
//! capacity so a hostile `next_offset` cannot make a requester page
//! forever. Sender binding (`requester_peer_id` / `responder_peer_id`
//! equals the gossipsub-authenticated source) is checked by the caller
//! in `main.rs`, exactly as for revocation sync; a digest page is
//! planning input only -- requested receipts still pass signature
//! verification and `ConvergenceGate::admit_verified_receipt` before
//! anything commits. Paper-only, `live_trading_authorized=false`;
//! exchanging digests is same-host/overlay wiring, not independent-host
//! acceptance evidence (`independent_hosts_verified=false`).

use serde::{Deserialize, Serialize};

pub const RECEIPT_SYNC_TOPIC: &str = "osiris/receipt-sync/1";
pub const RECEIPT_SYNC_SCHEMA: &str = "osiris.receipt_sync.v1";
/// Hard frame cap, checked before JSON parsing allocates. A full page
/// of 128 entries with maximum-length ids stays well under this.
pub const MAX_RECEIPT_SYNC_BYTES: usize = 256 * 1024;
/// Entries per digest page on the wire (guard accepts up to
/// `convergence::MAX_SYNC_PAGE`; the wire page is smaller so one frame
/// stays bounded and responders page deterministically).
pub const RECEIPT_SYNC_PAGE_SIZE: usize = 128;
/// Largest legal page offset: the guard holds at most 100_000 digests
/// (see `ConvergenceGate::new`), so offsets beyond that can only be a
/// paging loop or a hostile frame.
pub const MAX_RECEIPT_SYNC_OFFSET: usize = 100_000;

fn valid_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 256
        && value.bytes().all(|byte| (0x21..=0x7e).contains(&byte))
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn valid_request_id(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReceiptDigestEntry {
    pub recipient_peer_id: String,
    pub message_id: String,
    pub envelope_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum ReceiptSyncMessage {
    SyncRequest {
        schema: String,
        request_id: String,
        requester_peer_id: String,
        offset: usize,
    },
    DigestPage {
        schema: String,
        request_id: String,
        requester_peer_id: String,
        responder_peer_id: String,
        offset: usize,
        entries: Vec<ReceiptDigestEntry>,
        next_offset: Option<usize>,
    },
}

impl ReceiptSyncMessage {
    pub fn sync_request(request_id: String, requester_peer_id: String, offset: usize) -> Self {
        Self::SyncRequest {
            schema: RECEIPT_SYNC_SCHEMA.to_owned(),
            request_id,
            requester_peer_id,
            offset,
        }
    }

    /// Build one digest page from the guard's sorted digest tuples.
    /// `next_offset` is set only when the page is full, so paging
    /// terminates on the first short page.
    pub fn digest_page(
        request_id: String,
        requester_peer_id: String,
        responder_peer_id: String,
        offset: usize,
        digests: Vec<(String, String, String)>,
    ) -> Self {
        let next_offset = if digests.len() >= RECEIPT_SYNC_PAGE_SIZE {
            Some(offset.saturating_add(digests.len()))
        } else {
            None
        };
        Self::DigestPage {
            schema: RECEIPT_SYNC_SCHEMA.to_owned(),
            request_id,
            requester_peer_id,
            responder_peer_id,
            offset,
            entries: digests
                .into_iter()
                .map(|(recipient_peer_id, message_id, envelope_sha256)| ReceiptDigestEntry {
                    recipient_peer_id,
                    message_id,
                    envelope_sha256,
                })
                .collect(),
            next_offset,
        }
    }

    pub fn validate(&self) -> Result<(), &'static str> {
        match self {
            Self::SyncRequest { schema, request_id, requester_peer_id, offset } => {
                if schema != RECEIPT_SYNC_SCHEMA {
                    return Err("unsupported_receipt_sync_schema");
                }
                if !valid_request_id(request_id) {
                    return Err("invalid_receipt_sync_request_id");
                }
                if !valid_id(requester_peer_id) {
                    return Err("invalid_receipt_sync_requester");
                }
                if *offset > MAX_RECEIPT_SYNC_OFFSET {
                    return Err("receipt_sync_offset_too_large");
                }
                Ok(())
            }
            Self::DigestPage {
                schema,
                request_id,
                requester_peer_id,
                responder_peer_id,
                offset,
                entries,
                next_offset,
            } => {
                if schema != RECEIPT_SYNC_SCHEMA {
                    return Err("unsupported_receipt_sync_schema");
                }
                if !valid_request_id(request_id) {
                    return Err("invalid_receipt_sync_request_id");
                }
                if !valid_id(requester_peer_id) || !valid_id(responder_peer_id) {
                    return Err("invalid_receipt_sync_peer");
                }
                if *offset > MAX_RECEIPT_SYNC_OFFSET {
                    return Err("receipt_sync_offset_too_large");
                }
                if entries.len() > RECEIPT_SYNC_PAGE_SIZE {
                    return Err("receipt_sync_page_too_large");
                }
                for entry in entries {
                    if !valid_id(&entry.recipient_peer_id) || !valid_id(&entry.message_id) {
                        return Err("invalid_receipt_key");
                    }
                    if !valid_digest(&entry.envelope_sha256) {
                        return Err("invalid_envelope_digest");
                    }
                }
                // Paging must strictly advance by exactly this page and
                // stay inside the guard capacity; anything else is a
                // loop a hostile responder could keep a requester in.
                if let Some(next) = next_offset {
                    if entries.is_empty()
                        || *next != offset.saturating_add(entries.len())
                        || *next > MAX_RECEIPT_SYNC_OFFSET
                    {
                        return Err("invalid_receipt_sync_next_offset");
                    }
                }
                Ok(())
            }
        }
    }

    /// Digest tuples in the guard's reconcile input shape.
    pub fn digest_tuples(&self) -> Vec<(String, String, String)> {
        match self {
            Self::DigestPage { entries, .. } => entries
                .iter()
                .map(|entry| {
                    (
                        entry.recipient_peer_id.clone(),
                        entry.message_id.clone(),
                        entry.envelope_sha256.clone(),
                    )
                })
                .collect(),
            Self::SyncRequest { .. } => Vec::new(),
        }
    }
}

/// Decode and fully validate one wire frame. Size is capped before
/// parsing so an oversized frame is rejected without allocating its
/// entry strings.
pub fn decode_receipt_sync_message(data: &[u8]) -> Result<ReceiptSyncMessage, &'static str> {
    if data.len() > MAX_RECEIPT_SYNC_BYTES {
        return Err("receipt_sync_frame_too_large");
    }
    let message: ReceiptSyncMessage =
        serde_json::from_slice(data).map_err(|_| "invalid_receipt_sync_frame")?;
    message.validate()?;
    Ok(message)
}

pub fn encode_receipt_sync_message(
    message: &ReceiptSyncMessage,
) -> Result<Vec<u8>, &'static str> {
    message.validate()?;
    let bytes = serde_json::to_vec(message).map_err(|_| "receipt_sync_encode_failed")?;
    if bytes.len() > MAX_RECEIPT_SYNC_BYTES {
        return Err("receipt_sync_frame_too_large");
    }
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request_id() -> String {
        "a".repeat(64)
    }

    fn digest(byte: char) -> String {
        std::iter::repeat_n(byte, 64).collect()
    }

    #[test]
    fn request_and_page_round_trip_with_paging() {
        let request = ReceiptSyncMessage::sync_request(request_id(), "peer-a".into(), 0);
        let bytes = encode_receipt_sync_message(&request).unwrap();
        assert_eq!(decode_receipt_sync_message(&bytes).unwrap(), request);

        let digests: Vec<_> = (0..RECEIPT_SYNC_PAGE_SIZE)
            .map(|i| ("peer-a".to_owned(), format!("m{i}"), digest('b')))
            .collect();
        let page = ReceiptSyncMessage::digest_page(
            request_id(),
            "peer-a".into(),
            "peer-b".into(),
            0,
            digests,
        );
        let bytes = encode_receipt_sync_message(&page).unwrap();
        let decoded = decode_receipt_sync_message(&bytes).unwrap();
        assert_eq!(decoded, page);
        match &decoded {
            ReceiptSyncMessage::DigestPage { next_offset, .. } => {
                assert_eq!(*next_offset, Some(RECEIPT_SYNC_PAGE_SIZE));
            }
            _ => panic!("expected digest page"),
        }
        assert_eq!(decoded.digest_tuples().len(), RECEIPT_SYNC_PAGE_SIZE);

        // A short page terminates paging.
        let last = ReceiptSyncMessage::digest_page(
            request_id(),
            "peer-a".into(),
            "peer-b".into(),
            RECEIPT_SYNC_PAGE_SIZE,
            vec![("peer-a".into(), "m-last".into(), digest('c'))],
        );
        match &last {
            ReceiptSyncMessage::DigestPage { next_offset, .. } => {
                assert_eq!(*next_offset, None);
            }
            _ => panic!("expected digest page"),
        }
    }

    #[test]
    fn hostile_frames_fail_closed() {
        // Oversized frame rejected before parsing.
        let huge = vec![b'x'; MAX_RECEIPT_SYNC_BYTES + 1];
        assert_eq!(
            decode_receipt_sync_message(&huge),
            Err("receipt_sync_frame_too_large")
        );
        // Wrong schema, bad request id, oversized offset.
        let bad_schema = ReceiptSyncMessage::SyncRequest {
            schema: "osiris.receipt_sync.v2".into(),
            request_id: request_id(),
            requester_peer_id: "peer-a".into(),
            offset: 0,
        };
        assert_eq!(bad_schema.validate(), Err("unsupported_receipt_sync_schema"));
        let bad_offset =
            ReceiptSyncMessage::sync_request(request_id(), "peer-a".into(), MAX_RECEIPT_SYNC_OFFSET + 1);
        assert_eq!(bad_offset.validate(), Err("receipt_sync_offset_too_large"));
        // Unknown fields and garbage are rejected.
        assert_eq!(
            decode_receipt_sync_message(br#"{"kind":"sync_request","schema":"osiris.receipt_sync.v1","request_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","requester_peer_id":"peer-a","offset":0,"live":true}"#),
            Err("invalid_receipt_sync_frame")
        );
        assert_eq!(
            decode_receipt_sync_message(b"not json"),
            Err("invalid_receipt_sync_frame")
        );
        // A next_offset that does not advance by exactly this page
        // (paging loop) is rejected, as is an empty page claiming more.
        let looping = ReceiptSyncMessage::DigestPage {
            schema: RECEIPT_SYNC_SCHEMA.into(),
            request_id: request_id(),
            requester_peer_id: "peer-a".into(),
            responder_peer_id: "peer-b".into(),
            offset: 128,
            entries: vec![ReceiptDigestEntry {
                recipient_peer_id: "peer-a".into(),
                message_id: "m1".into(),
                envelope_sha256: digest('b'),
            }],
            next_offset: Some(128),
        };
        assert_eq!(looping.validate(), Err("invalid_receipt_sync_next_offset"));
        // Bad digest / oversized page.
        let bad_digest = ReceiptSyncMessage::digest_page(
            request_id(),
            "peer-a".into(),
            "peer-b".into(),
            0,
            vec![("peer-a".into(), "m1".into(), "not-hex".into())],
        );
        assert_eq!(bad_digest.validate(), Err("invalid_envelope_digest"));
        let oversized: Vec<_> = (0..=RECEIPT_SYNC_PAGE_SIZE)
            .map(|i| ("peer-a".to_owned(), format!("m{i}"), digest('b')))
            .collect();
        let oversized = ReceiptSyncMessage::digest_page(
            request_id(),
            "peer-a".into(),
            "peer-b".into(),
            0,
            oversized,
        );
        assert_eq!(oversized.validate(), Err("receipt_sync_page_too_large"));
    }
}
