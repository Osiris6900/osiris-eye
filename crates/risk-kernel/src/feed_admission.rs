//! Authoritative strict validation of untrusted market-feed / peer prints.
//!
//! Python proposes (mapping, instrument-master consistency, sequence
//! cursors); this module is the Rust trust-boundary vote on the raw
//! print itself: strict field shapes, numeric bounds, timestamp
//! ordering/freshness, and provenance honesty. A keyless print can
//! never be admitted as licensed or redistributable: any such claim
//! rejects the print instead of being silently relabelled. A licensed
//! claim is only echoed as an operator claim (`license_verified` stays
//! false -- this crate cannot verify a vendor contract), and
//! redistribution/relay/live flags are always false. Paper-only.

/// Largest accepted price/size magnitude (mirrors native-feed TickView).
pub const MAX_PRINT_MAGNITUDE: f64 = 1e15;
/// Event timestamps may be at most this far ahead of `now_us`.
pub const MAX_FUTURE_SKEW_US: u64 = 60_000_000;
/// Caller-supplied freshness bound must lie in (0, 1 day].
pub const MAX_AGE_LIMIT_US: u64 = 86_400_000_000;
const MAX_PROVIDER_LEN: usize = 64;
const MAX_INSTRUMENT_LEN: usize = 128;
const MAX_ENTITLEMENT_LEN: usize = 200;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Provenance {
    Keyless,
    LicensedClaim,
}

#[derive(Debug, Clone)]
pub struct FeedPrint<'a> {
    pub provider: &'a str,
    pub instrument: &'a str,
    pub price: f64,
    /// `None` when the source print carries no size; a present size is
    /// bounded exactly like price. Absence is never read as zero size.
    pub size: Option<f64>,
    pub event_us: u64,
    pub available_us: u64,
    pub sequence: u64,
    pub provenance: Provenance,
    pub licensed_claim: bool,
    pub redistribution_claim: bool,
    pub entitlement_ref: Option<&'a str>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FeedAdmission {
    pub admitted: bool,
    pub reasons: Vec<&'static str>,
    /// True only for an admitted licensed *claim*; never for keyless.
    pub licensed: bool,
    pub license_verified: bool,
    pub redistribution_authorized: bool,
    pub relay_to_peers_authorized: bool,
    pub live_trading_authorized: bool,
}

fn strict_field(value: &str, max_len: usize) -> bool {
    !value.is_empty()
        && value.len() <= max_len
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'-'))
}

fn bounded_positive(value: f64) -> bool {
    value.is_finite() && value > 0.0 && value <= MAX_PRINT_MAGNITUDE
}

/// Validate one untrusted print at `now_us` with freshness bound
/// `max_age_us`. Every failure is a rejection with stable reason
/// strings; there is no partial admission.
pub fn admit_feed_print(print: &FeedPrint<'_>, now_us: u64, max_age_us: u64) -> FeedAdmission {
    let mut reasons: Vec<&'static str> = Vec::new();
    if max_age_us == 0 || max_age_us > MAX_AGE_LIMIT_US {
        reasons.push("feed_max_age_bound_invalid");
    }
    if now_us == 0 {
        reasons.push("feed_now_invalid");
    }
    if !strict_field(print.provider, MAX_PROVIDER_LEN) {
        reasons.push("feed_provider_invalid");
    }
    if !strict_field(print.instrument, MAX_INSTRUMENT_LEN) {
        reasons.push("feed_instrument_invalid");
    }
    if !bounded_positive(print.price) {
        reasons.push("feed_price_invalid");
    }
    if let Some(size) = print.size {
        if !bounded_positive(size) {
            reasons.push("feed_size_invalid");
        }
    }
    if print.sequence == 0 {
        reasons.push("feed_sequence_invalid");
    }
    // Timestamp ordering and freshness. Checked arithmetic throughout:
    // a hostile u64::MAX timestamp must reject, never wrap into fresh.
    if print.event_us == 0 || print.available_us == 0 {
        reasons.push("feed_timestamp_invalid");
    } else {
        if print.available_us < print.event_us {
            reasons.push("feed_available_before_event");
        }
        if print.event_us > now_us.saturating_add(MAX_FUTURE_SKEW_US) {
            reasons.push("feed_event_future_dated");
        }
        if print.available_us > now_us.saturating_add(MAX_FUTURE_SKEW_US) {
            reasons.push("feed_available_future_dated");
        }
        if now_us > print.available_us && now_us - print.available_us > max_age_us {
            reasons.push("feed_print_stale");
        }
        if print.available_us >= print.event_us
            && print.available_us - print.event_us > max_age_us
        {
            reasons.push("feed_availability_lag_excessive");
        }
    }
    // Provenance honesty: keyless is never licensed/redistributable,
    // and claiming otherwise rejects the print outright.
    match print.provenance {
        Provenance::Keyless => {
            if print.licensed_claim {
                reasons.push("keyless_licensed_claim_rejected");
            }
            if print.redistribution_claim {
                reasons.push("keyless_redistribution_claim_rejected");
            }
            if print.entitlement_ref.is_some() {
                reasons.push("keyless_entitlement_claim_rejected");
            }
        }
        Provenance::LicensedClaim => {
            // Redistribution is never authorized here (flag stays false),
            // so claiming it rejects instead of being silently relabelled,
            // exactly as on the keyless path.
            if print.redistribution_claim {
                reasons.push("feed_redistribution_claim_rejected");
            }
            if !print.licensed_claim {
                reasons.push("feed_licensed_claim_missing");
            }
            match print.entitlement_ref {
                Some(reference) if strict_field(reference, MAX_ENTITLEMENT_LEN) => {}
                _ => reasons.push("feed_entitlement_ref_invalid"),
            }
        }
    }
    let admitted = reasons.is_empty();
    FeedAdmission {
        admitted,
        reasons,
        licensed: admitted && print.provenance == Provenance::LicensedClaim,
        license_verified: false,
        redistribution_authorized: false,
        relay_to_peers_authorized: false,
        live_trading_authorized: false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: u64 = 1_800_000_000_000_000;
    const MAX_AGE: u64 = 10_000_000;

    fn keyless() -> FeedPrint<'static> {
        FeedPrint {
            provider: "coinbase-public",
            instrument: "crypto:PAPER:BTC-USD",
            price: 100.0,
            size: Some(1.5),
            event_us: NOW - 1_000_000,
            available_us: NOW - 500_000,
            sequence: 7,
            provenance: Provenance::Keyless,
            licensed_claim: false,
            redistribution_claim: false,
            entitlement_ref: None,
        }
    }

    #[test]
    fn keyless_print_admitted_unlicensed() {
        let verdict = admit_feed_print(&keyless(), NOW, MAX_AGE);
        assert!(verdict.admitted, "{:?}", verdict.reasons);
        assert!(!verdict.licensed);
        assert!(!verdict.license_verified);
        assert!(!verdict.redistribution_authorized);
        assert!(!verdict.relay_to_peers_authorized);
        assert!(!verdict.live_trading_authorized);
    }

    #[test]
    fn keyless_licensed_or_redistribution_claim_rejects() {
        for mutate in [
            |p: &mut FeedPrint<'_>| p.licensed_claim = true,
            |p: &mut FeedPrint<'_>| p.redistribution_claim = true,
            |p: &mut FeedPrint<'_>| p.entitlement_ref = Some("vendor-contract-1"),
        ] {
            let mut print = keyless();
            mutate(&mut print);
            let verdict = admit_feed_print(&print, NOW, MAX_AGE);
            assert!(!verdict.admitted);
            assert!(!verdict.licensed);
        }
    }

    #[test]
    fn licensed_claim_needs_entitlement_and_stays_unverified() {
        let mut print = keyless();
        print.provenance = Provenance::LicensedClaim;
        print.licensed_claim = true;
        assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted);
        print.entitlement_ref = Some("entitlement:vendor-2026");
        let verdict = admit_feed_print(&print, NOW, MAX_AGE);
        assert!(verdict.admitted, "{:?}", verdict.reasons);
        assert!(verdict.licensed);
        // Operator claim only: never verified, never redistributable.
        assert!(!verdict.license_verified);
        assert!(!verdict.redistribution_authorized);
        // A redistribution claim is never silently relabelled, even
        // with a licensed claim + entitlement reference.
        print.redistribution_claim = true;
        let verdict = admit_feed_print(&print, NOW, MAX_AGE);
        assert!(!verdict.admitted);
        assert!(verdict.reasons.contains(&"feed_redistribution_claim_rejected"));
        assert!(!verdict.licensed);
    }

    #[test]
    fn strict_fields_and_numeric_bounds() {
        for bad in ["", "has space", "semi;colon", "new\nline", "tab\there"] {
            let mut print = keyless();
            print.provider = bad;
            assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted, "{bad:?}");
        }
        for price in [0.0, -1.0, f64::NAN, f64::INFINITY, 1e16] {
            let mut print = keyless();
            print.price = price;
            assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted, "{price}");
        }
        let mut print = keyless();
        print.size = Some(0.0);
        assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted);
        print.size = None;
        assert!(admit_feed_print(&print, NOW, MAX_AGE).admitted);
        print.sequence = 0;
        assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted);
    }

    #[test]
    fn freshness_ordering_and_hostile_timestamps() {
        let mut print = keyless();
        print.available_us = NOW - MAX_AGE - 1;
        print.event_us = print.available_us;
        assert!(admit_feed_print(&print, NOW, MAX_AGE)
            .reasons
            .contains(&"feed_print_stale"));

        let mut print = keyless();
        print.available_us = print.event_us - 1;
        assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted);

        let mut print = keyless();
        print.event_us = u64::MAX;
        print.available_us = u64::MAX;
        assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted);

        let mut print = keyless();
        print.event_us = NOW + MAX_FUTURE_SKEW_US + 1;
        print.available_us = print.event_us;
        assert!(!admit_feed_print(&print, NOW, MAX_AGE).admitted);

        assert!(!admit_feed_print(&keyless(), NOW, 0).admitted);
        assert!(!admit_feed_print(&keyless(), NOW, MAX_AGE_LIMIT_US + 1).admitted);
        assert!(!admit_feed_print(&keyless(), 0, MAX_AGE).admitted);
    }
}
