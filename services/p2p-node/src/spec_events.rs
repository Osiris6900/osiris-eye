//! Shared event/alert types for the spec pipeline
//! (Ghost -> Oracle + WebWeaver -> DivineArbiter -> ShadowNetwork).
//!
//! PAPER-ONLY invariant: every event and alert carries
//! `paper_only = true` and `live_trading_authorized = false`. Constructors
//! hard-code these; validation rejects anything claiming otherwise, so a
//! downstream stage can never silently promote a signal to a live order.
//! Synthetic (WorldWeaver) data is labelled `synthetic = true` end to end.

use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Source {
    Ghost,
    Oracle,
    WebWeaver,
    WorldWeaver,
    DivineArbiter,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Severity {
    Info,
    Warning,
    Critical,
}

/// One observed (or simulated) market datum flowing through the pipeline.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MarketEvent {
    pub source: Source,
    /// Venue label, e.g. "binance-global", "binance-us", "synthetic".
    pub venue: String,
    pub symbol: String,
    pub price: f64,
    pub quantity: f64,
    /// Exchange/event time in ms since epoch; 0 when unknown/synthetic step.
    pub event_ms: u64,
    /// True only for WorldWeaver reality-simulation output.
    pub synthetic: bool,
    pub paper_only: bool,
    pub live_trading_authorized: bool,
}

impl MarketEvent {
    pub fn new(
        source: Source,
        venue: impl Into<String>,
        symbol: impl Into<String>,
        price: f64,
        quantity: f64,
        event_ms: u64,
        synthetic: bool,
    ) -> Result<Self, String> {
        let event = Self {
            source,
            venue: venue.into(),
            symbol: symbol.into(),
            price,
            quantity,
            event_ms,
            synthetic,
            paper_only: true,
            live_trading_authorized: false,
        };
        event.validate()?;
        Ok(event)
    }

    pub fn validate(&self) -> Result<(), String> {
        if !self.paper_only || self.live_trading_authorized {
            return Err("paper_only_invariant_violated".into());
        }
        // Bounded, log-safe labels: an unbounded or control-character venue
        // would flow into alert messages and node logs (log injection).
        let label_ok = |label: &str, max: usize| {
            !label.is_empty()
                && label.len() <= max
                && label.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'/' | b'.'))
        };
        if !label_ok(&self.symbol, 32) || !label_ok(&self.venue, 64) {
            return Err("invalid_symbol_or_venue".into());
        }
        // Same 1e15 magnitude bound as paper_signal/feed_admission:
        // an absurd-but-finite price makes cross-venue gap maths
        // overflow to infinity downstream instead of failing here.
        if !self.price.is_finite() || self.price <= 0.0 || self.price > 1e15 {
            return Err("invalid_price".into());
        }
        if !self.quantity.is_finite() || self.quantity < 0.0 || self.quantity > 1e15 {
            return Err("invalid_quantity".into());
        }
        // Synthetic data must come from WorldWeaver and vice versa, so a
        // simulated tick can never masquerade as a real Ghost observation.
        if self.synthetic != (self.source == Source::WorldWeaver) {
            return Err("synthetic_labelling_mismatch".into());
        }
        Ok(())
    }
}

/// A DivineArbiter decision, broadcast on the ShadowNetwork channel.
/// Alerts are advisory/paper only; they contain no order instruction.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Alert {
    pub source: Source,
    pub severity: Severity,
    pub symbol: String,
    pub message: String,
    /// Contributing stage labels, e.g. ["oracle", "web_weaver"].
    pub contributors: Vec<String>,
    pub synthetic: bool,
    pub paper_only: bool,
    pub live_trading_authorized: bool,
}

impl Alert {
    pub fn new(
        severity: Severity,
        symbol: impl Into<String>,
        message: impl Into<String>,
        contributors: Vec<String>,
        synthetic: bool,
    ) -> Self {
        Self {
            source: Source::DivineArbiter,
            severity,
            symbol: symbol.into(),
            message: message.into(),
            contributors,
            synthetic,
            paper_only: true,
            live_trading_authorized: false,
        }
    }

    pub fn validate(&self) -> Result<(), String> {
        if !self.paper_only || self.live_trading_authorized {
            return Err("paper_only_invariant_violated".into());
        }
        if self.source != Source::DivineArbiter {
            return Err("invalid_alert_source".into());
        }
        if self.symbol.is_empty()
            || self.symbol.len() > 32
            || !self.symbol.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'/' | b'.'))
            || self.message.is_empty()
            || self.message.len() > 512
            || self.message.chars().any(char::is_control)
        {
            return Err("invalid_alert".into());
        }
        // Only the two detector stages may contribute, at most once each;
        // an unbounded contributor list is a frame-size/log amplification
        // vector on the advisory gossip topic.
        if self.contributors.is_empty()
            || self.contributors.len() > 2
            || !self.contributors.iter().all(|c| matches!(c.as_str(), "oracle" | "web_weaver"))
            || (self.contributors.len() == 2 && self.contributors[0] == self.contributors[1])
        {
            return Err("invalid_alert_contributors".into());
        }
        // Synthetic alerts must say so in the human-readable message too,
        // so a log reader cannot mistake simulation for a real observation.
        if self.synthetic && !self.message.contains("SYNTHETIC") {
            return Err("synthetic_labelling_mismatch".into());
        }
        Ok(())
    }
}

/// Intermediate signal from Oracle / WebWeaver into DivineArbiter.
#[derive(Clone, Debug, PartialEq)]
pub struct Signal {
    pub source: Source,
    pub symbol: String,
    /// Signed magnitude in percent (discrepancy or move), stage-defined.
    pub magnitude_pct: f64,
    pub detail: String,
    pub synthetic: bool,
    pub event_ms: u64,
}

impl Signal {
    pub fn validate(&self) -> Result<(), String> {
        if !matches!(self.source, Source::Oracle | Source::WebWeaver) {
            return Err("invalid_signal_source".into());
        }
        if !self.magnitude_pct.is_finite()
            || self.symbol.is_empty()
            || self.symbol.len() > 32
            // Same log-safe charset as MarketEvent/Alert: the symbol
            // flows into alert messages and node logs.
            || !self.symbol.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'/' | b'.'))
            || self.detail.is_empty()
            || self.detail.len() > 256
            || self.detail.chars().any(char::is_control)
        {
            return Err("invalid_signal".into());
        }
        if self.synthetic != (self.source == Source::WorldWeaver) && self.synthetic {
            // Oracle/WebWeaver may relay synthetic input, but must keep the
            // label; only they (and WorldWeaver itself) may emit signals.
            if !matches!(self.source, Source::Oracle | Source::WebWeaver) {
                return Err("synthetic_labelling_mismatch".into());
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn constructors_are_paper_only() {
        let e = MarketEvent::new(Source::Ghost, "binance-global", "BTCUSDT", 1.0, 1.0, 1, false)
            .unwrap();
        assert!(e.paper_only && !e.live_trading_authorized && !e.synthetic);
        let a = Alert::new(Severity::Warning, "BTCUSDT", "x", vec!["oracle".into()], false);
        assert!(a.paper_only && !a.live_trading_authorized);
        a.validate().unwrap();
    }

    #[test]
    fn rejects_live_or_mislabelled_events() {
        let mut e = MarketEvent::new(Source::Ghost, "v", "BTCUSDT", 1.0, 1.0, 1, false).unwrap();
        e.live_trading_authorized = true;
        assert!(e.validate().is_err());
        // Synthetic flag on a Ghost event (and vice versa) is rejected.
        assert!(MarketEvent::new(Source::Ghost, "v", "BTCUSDT", 1.0, 1.0, 1, true).is_err());
        assert!(MarketEvent::new(Source::WorldWeaver, "synthetic", "BTCUSDT", 1.0, 1.0, 1, false)
            .is_err());
        assert!(MarketEvent::new(Source::Ghost, "v", "BTCUSDT", f64::NAN, 1.0, 1, false).is_err());
        assert!(MarketEvent::new(Source::Ghost, "v", "BTCUSDT", -1.0, 1.0, 1, false).is_err());
    }

    #[test]
    fn rejects_absurd_magnitudes_and_unknown_wire_fields() {
        assert!(MarketEvent::new(Source::Ghost, "v", "BTCUSDT", 1e16, 1.0, 1, false).is_err());
        assert!(MarketEvent::new(Source::Ghost, "v", "BTCUSDT", 1.0, 1e16, 1, false).is_err());
        assert!(MarketEvent::new(Source::Ghost, "v", "BTCUSDT", 1e15, 1e15, 1, false).is_ok());
        let e = MarketEvent::new(Source::Ghost, "v", "BTCUSDT", 1.0, 1.0, 1, false).unwrap();
        let mut value = serde_json::to_value(&e).unwrap();
        value["order"] = serde_json::json!("buy");
        assert!(serde_json::from_value::<MarketEvent>(value).is_err());
    }

    #[test]
    fn rejects_unbounded_or_log_injecting_labels_and_alerts() {
        assert!(MarketEvent::new(Source::Ghost, "venue\nforged=1", "BTCUSDT", 1.0, 1.0, 1, false).is_err());
        assert!(MarketEvent::new(Source::Ghost, &"v".repeat(65), "BTCUSDT", 1.0, 1.0, 1, false).is_err());
        let mut a = Alert::new(Severity::Warning, "BTCUSDT", "ok", vec!["oracle".into()], false);
        a.message = "ok\nforged=1".into();
        assert!(a.validate().is_err());
        a.message = "ok".into();
        a.contributors = vec!["oracle".into(), "oracle".into()];
        assert!(a.validate().is_err());
        a.contributors = vec!["ghost".into()];
        assert!(a.validate().is_err());
        // Signal symbols get the same log-safe charset as events/alerts.
        let signal = Signal {
            source: Source::Oracle,
            symbol: "BTCUSDT\nforged=1".into(),
            magnitude_pct: 1.0,
            detail: "gap".into(),
            synthetic: false,
            event_ms: 1,
        };
        assert!(signal.validate().is_err());
        // Synthetic alert without the SYNTHETIC label fails closed.
        let s = Alert::new(Severity::Warning, "BTCUSDT", "plain", vec!["oracle".into()], true);
        assert!(s.validate().is_err());
    }
}
