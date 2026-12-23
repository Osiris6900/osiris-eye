//! Sustained partition/heal simulation (virtual time, deterministic).
//!
//! Drives the real convergence + partition primitives through hundreds
//! of partition/heal cycles with relay churn and NAT flapping, checking
//! the invariants that matter for split-brain prevention and sync:
//!
//! * a minority-partitioned leader stops renewing after the grace
//!   window and its commits fail closed once the lease expires;
//! * the majority side keeps committing under a higher epoch;
//! * after each heal, anti-entropy reconcile converges both sides to
//!   the same receipt digest set, with equivocated keys excluded;
//! * relay reservations that stop renewing go stale and are expired;
//! * a stable private NAT verdict with no reservation always asks for
//!   one, and flapping never drops an existing fallback.
//!
//! This is same-host simulation only (`independent_hosts_verified=false`,
//! paper-only, `live_trading_authorized=false`): it proves the policy
//! logic under sustained churn, not independent-host acceptance.

use osiris_p2p_node::convergence::{ConvergenceGate, ReceiptSyncGuard, SyncOutcome};
use osiris_p2p_node::partition::{
    NatRelayAction, NatStatus, NatStatusTracker, RelayReservationTracker,
};

fn fingerprint(byte: char) -> String {
    std::iter::repeat_n(byte, 64).collect()
}

fn voters() -> Vec<String> {
    ["n1", "n2", "n3", "n4", "n5"].iter().map(|s| s.to_string()).collect()
}

#[test]
fn sustained_partition_heal_cycles_preserve_invariants() {
    let all = voters();
    let mut now_ms: u64 = 0;
    let mut committed = 0usize;
    let mut fenced_commits = 0usize;

    for cycle in 0..200u64 {
        // Majority leader n3 at a fresh epoch each cycle; old leader n1
        // still believes it leads at the previous epoch.
        let epoch = cycle + 2;
        let mut majority =
            ConvergenceGate::new("n3".into(), 5, epoch, all.clone(), now_ms).unwrap();
        let mut minority =
            ConvergenceGate::new("n1".into(), 5, epoch - 1, all.clone(), now_ms).unwrap();

        // Connected phase: both renew (minority still sees majority).
        majority.renew_with_reachability(now_ms, &all).unwrap();
        minority.renew_with_reachability(now_ms, &all).unwrap();

        // Partition {n1,n2} | {n3,n4,n5} for 90 virtual seconds,
        // ticking every 5s like the node's receipt tick.
        let minority_view = all[..2].to_vec();
        let majority_view = all[2..].to_vec();
        for tick in 0..18u64 {
            now_ms += 5_000;
            majority.renew_with_reachability(now_ms, &majority_view).unwrap();
            let minority_renew = minority.renew_with_reachability(now_ms, &minority_view);
            if tick >= 3 {
                // Past the 15s grace: minority must not renew.
                assert_eq!(minority_renew, Err("partition_minority_fenced"));
            }
            // Majority commits keep flowing.
            let message = format!("c{cycle}-t{tick}");
            let now_secs = now_ms / 1000;
            assert_eq!(
                majority.admit_verified_receipt(
                    "peer-a",
                    &fingerprint('a'),
                    &message,
                    &fingerprint('b'),
                    now_secs,
                    now_secs,
                ),
                Ok(SyncOutcome::New)
            );
            committed += 1;
            // Minority commits fail closed once its lease has expired
            // (last renewal at partition start + grace, 60s lease).
            if tick >= 15 {
                let result = minority.admit_verified_receipt(
                    "peer-a",
                    &fingerprint('a'),
                    &format!("minority-{message}"),
                    &fingerprint('b'),
                    now_secs,
                    now_secs,
                );
                assert_eq!(result, Err("lease_expired"));
                fenced_commits += 1;
            }
        }

        // Heal: minority sees the majority again and can renew at its
        // epoch locally; anti-entropy then converges receipt state.
        now_ms += 5_000;
        minority.renew_with_reachability(now_ms, &all).unwrap();
        let majority_page = majority.receipt_digest_page(0, 1024);
        let plan = minority.reconcile_receipt_page(&majority_page).unwrap();
        assert!(plan.equivocated.is_empty());
        assert_eq!(plan.request_missing.len(), majority_page.len());
        // Simulate fetching the requested receipts through the admit
        // path (signature verification happens before this in the node).
        let now_secs = now_ms / 1000;
        for (recipient, message_id, digest) in &majority_page {
            assert_eq!(
                minority.admit_verified_receipt(
                    recipient,
                    &fingerprint('a'),
                    message_id,
                    digest,
                    now_secs,
                    now_secs,
                ),
                Ok(SyncOutcome::New)
            );
        }
        assert_eq!(
            minority.receipt_digest_page(0, 1024),
            majority.receipt_digest_page(0, 1024),
            "digest sets must converge after heal (cycle {cycle})"
        );
    }

    assert_eq!(committed, 200 * 18);
    assert!(fenced_commits > 0);
}

#[test]
fn sustained_relay_churn_and_nat_flapping_stay_bounded() {
    let mut reservations = RelayReservationTracker::new(4, 75 * 60 * 1000).unwrap();
    let mut nat = NatStatusTracker::new(2);
    let mut now_ms: u64 = 0;

    // 30 virtual days, hourly steps: relay-a renews faithfully,
    // relay-b dies silently on day 2 and must be expired exactly once,
    // NAT verdict flaps but a held reservation is never dropped by it.
    let mut expired_b = 0usize;
    for hour in 0..(30 * 24) {
        now_ms += 60 * 60 * 1000;
        if hour == 0 {
            reservations.confirm("relay-a", now_ms).unwrap();
            reservations.confirm("relay-b", now_ms).unwrap();
        }
        reservations.confirm("relay-a", now_ms).unwrap();
        if hour < 48 {
            reservations.confirm("relay-b", now_ms).unwrap();
        }
        for stale in reservations.expire_stale(now_ms) {
            if stale == "relay-b" {
                expired_b += 1;
            }
        }
        let status = if hour % 3 == 0 { NatStatus::Public } else { NatStatus::Private };
        let action = nat.observe(status, reservations.active_count(now_ms));
        // We always hold relay-a, so we must never be told to ensure a
        // reservation, and never lose the fallback to flapping.
        assert_ne!(action, NatRelayAction::EnsureRelayReservation);
        assert!(reservations.is_active("relay-a", now_ms));
    }
    assert_eq!(expired_b, 1);

    // Reservation lost entirely + stable private verdict: must ask.
    reservations.forget("relay-a");
    assert_eq!(nat.observe(NatStatus::Private, 0), NatRelayAction::EnsureRelayReservation);
}

#[test]
fn sustained_equivocation_never_converges_into_committed_set() {
    // Two sides record conflicting digests for the same key across many
    // heal cycles; reconcile must poison it every time and digest pages
    // must never offer it.
    for cycle in 0..100u32 {
        let mut left = ReceiptSyncGuard::new(64);
        let mut right = ReceiptSyncGuard::new(64);
        let key = format!("m{cycle}");
        left.record("peer-a", &key, &fingerprint('a')).unwrap();
        right.record("peer-a", &key, &fingerprint('b')).unwrap();
        let plan = left.reconcile_page(&right.digest_page(0, 16)).unwrap();
        assert_eq!(plan.equivocated.len(), 1);
        assert!(left.digest_page(0, 16).is_empty());
        assert_eq!(
            left.record("peer-a", &key, &fingerprint('a')),
            Err("receipt_equivocation")
        );
    }
}
