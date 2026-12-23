//! Wire-level receipt anti-entropy: two convergence gates exchange
//! digest pages through the real `receipt_sync` codec (the same frames
//! `main.rs` publishes on `osiris/receipt-sync/1`), simulating a
//! partition heal. Missing receipts are reported for re-request,
//! equivocated keys are poisoned on the receiving side, and paging
//! terminates. Same-host simulation only
//! (`independent_hosts_verified=false`, paper-only,
//! `live_trading_authorized=false`).

use osiris_p2p_node::convergence::{ConvergenceGate, SyncOutcome};
use osiris_p2p_node::receipt_sync::{
    decode_receipt_sync_message, encode_receipt_sync_message, ReceiptSyncMessage,
    RECEIPT_SYNC_PAGE_SIZE,
};

fn fingerprint(byte: char) -> String {
    std::iter::repeat_n(byte, 64).collect()
}

fn gate(leader: &str) -> ConvergenceGate {
    ConvergenceGate::new(leader.into(), 1, 1, vec![leader.into()], 1_000_000).unwrap()
}

fn admit(gate: &mut ConvergenceGate, message: &str, digest: char) {
    assert_eq!(
        gate.admit_verified_receipt(
            "peer-a",
            &fingerprint('a'),
            message,
            &fingerprint(digest),
            1000,
            1000,
        ),
        Ok(SyncOutcome::New)
    );
}

/// One request/response round over the wire codec, as in main.rs:
/// requester asks at `offset`, responder answers with its digest page,
/// requester reconciles. Returns (missing, equivocated, next_offset).
fn sync_round(
    requester: &mut ConvergenceGate,
    responder: &ConvergenceGate,
    offset: usize,
) -> (Vec<(String, String)>, Vec<(String, String)>, Option<usize>) {
    let request = ReceiptSyncMessage::sync_request("a".repeat(64), "node-a".into(), offset);
    let request = decode_receipt_sync_message(&encode_receipt_sync_message(&request).unwrap())
        .unwrap();
    let ReceiptSyncMessage::SyncRequest { request_id, requester_peer_id, offset, .. } = request
    else {
        panic!("expected sync request");
    };
    let digests = responder.receipt_digest_page(offset, RECEIPT_SYNC_PAGE_SIZE);
    let page = ReceiptSyncMessage::digest_page(
        request_id,
        requester_peer_id,
        "node-b".into(),
        offset,
        digests,
    );
    let page =
        decode_receipt_sync_message(&encode_receipt_sync_message(&page).unwrap()).unwrap();
    let next_offset = match &page {
        ReceiptSyncMessage::DigestPage { next_offset, .. } => *next_offset,
        _ => panic!("expected digest page"),
    };
    let plan = requester.reconcile_receipt_page(&page.digest_tuples()).unwrap();
    (plan.request_missing, plan.equivocated, next_offset)
}

#[test]
fn partition_heal_sync_reports_missing_and_poisons_forks() {
    // Both sides committed m1 before the partition; during it, each
    // side committed receipts the other never saw, and "fork" was
    // committed with different digests on each side.
    let mut node_a = gate("node-a");
    let mut node_b = gate("node-b");
    admit(&mut node_a, "m1", 'b');
    admit(&mut node_b, "m1", 'b');
    admit(&mut node_a, "only-a", 'c');
    admit(&mut node_b, "only-b", 'd');
    admit(&mut node_a, "fork", 'e');
    admit(&mut node_b, "fork", 'f');

    // Heal: A pulls B's digest page over the wire.
    let (missing, equivocated, next) = sync_round(&mut node_a, &node_b, 0);
    assert_eq!(next, None);
    assert_eq!(missing, vec![("peer-a".to_owned(), "only-b".to_owned())]);
    assert_eq!(equivocated, vec![("peer-a".to_owned(), "fork".to_owned())]);
    // Neither fork copy can commit on A after reconcile, and the
    // poisoned key is no longer offered in A's digest pages.
    assert_eq!(
        node_a.admit_verified_receipt(
            "peer-a",
            &fingerprint('a'),
            "fork",
            &fingerprint('e'),
            1000,
            1000,
        ),
        Err("receipt_equivocation")
    );
    assert!(node_a
        .receipt_digest_page(0, RECEIPT_SYNC_PAGE_SIZE)
        .iter()
        .all(|(_, message, _)| message != "fork"));
}

#[test]
fn sync_paging_walks_a_large_digest_set_and_terminates() {
    let mut node_a = gate("node-a");
    let mut node_b = gate("node-b");
    let total = RECEIPT_SYNC_PAGE_SIZE * 2 + 7;
    for i in 0..total {
        admit(&mut node_b, &format!("m{i:04}"), 'b');
    }
    let mut offset = 0usize;
    let mut missing_total = 0usize;
    let mut rounds = 0usize;
    loop {
        let (missing, equivocated, next) = sync_round(&mut node_a, &node_b, offset);
        assert!(equivocated.is_empty());
        missing_total += missing.len();
        rounds += 1;
        assert!(rounds <= 10, "paging must terminate");
        match next {
            Some(next) => {
                assert!(next > offset, "paging must strictly advance");
                offset = next;
            }
            None => break,
        }
    }
    assert_eq!(missing_total, total);
    assert_eq!(rounds, 3);
}
