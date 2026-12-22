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
        if self.symbol.is_empty() || self.symbol.len() > 32 || self.venue.is_empty() {
            return Err("invalid_symbol_or_venue".into());
        }
        if !self.price.is_finite() || self.price <= 0.0 {
            return Err("invalid_price".into());
        }
        if !self.quantity.is_finite() || self.quantity < 0.0 {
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
        if self.symbol.is_empty() || self.message.is_empty() || self.message.len() > 512 {
            return Err("invalid_alert".into());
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
        if !self.magnitude_pct.is_finite() || self.symbol.is_empty() {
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
        let a = Alert::new(Severity::Warning, "BTCUSDT", "x", vec![], false);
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
}
