//! WorldWeaver: deterministic reality simulation for paper-only testing.
//!
//! Generates synthetic market scenarios (trend, shock, liquidity drought)
//! so the Oracle/WebWeaver/Arbiter pipeline can be exercised without a live
//! feed. Every emitted event is labelled `synthetic = true`,
//! `venue = "synthetic"`, `paper_only = true`; it is NOT market data and
//! must never be presented or traded on as real.

use crate::spec_events::{MarketEvent, Source};
use std::time::Duration;
use tokio::sync::mpsc;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scenario {
    /// Steady drift with noise.
    Trend,
    /// Sudden drop part-way through, then partial recovery.
    Shock,
    /// Thin quantities and wide price jumps.
    LiquidityDrought,
}

impl Scenario {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw {
            "trend" => Ok(Self::Trend),
            "shock" => Ok(Self::Shock),
            "liquidity_drought" => Ok(Self::LiquidityDrought),
            other => Err(format!("unknown scenario: {other}")),
        }
    }
    pub fn label(self) -> &'static str {
        match self {
            Self::Trend => "trend",
            Self::Shock => "shock",
            Self::LiquidityDrought => "liquidity_drought",
        }
    }
}

/// Deterministic simulator (xorshift64*); same seed => same series.
pub struct WorldWeaver {
    scenario: Scenario,
    symbol: String,
    price: f64,
    step: u64,
    state: u64,
}

impl WorldWeaver {
    pub fn new(scenario: Scenario, symbol: impl Into<String>, start_price: f64, seed: u64) -> Self {
        Self {
            scenario,
            symbol: symbol.into(),
            price: if start_price.is_finite() && start_price > 0.0 { start_price } else { 100.0 },
            step: 0,
            // xorshift must not start at zero.
            state: if seed == 0 { 0x9E37_79B9_7F4A_7C15 } else { seed },
        }
    }

    fn next_unit(&mut self) -> f64 {
        let mut x = self.state;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.state = x;
        let v = x.wrapping_mul(0x2545_F491_4F6C_DD1D);
        (v >> 11) as f64 / (1u64 << 53) as f64 // [0, 1)
    }

    /// Next synthetic event, or `Err` (fail closed, never panic) when the
    /// configured symbol or the simulated price violates the paper-only
    /// invariants -- e.g. an empty/oversized symbol from operator config
    /// or a start price so large the drift overflows to infinity.
    pub fn next_event(&mut self) -> Result<MarketEvent, String> {
        let noise = self.next_unit() - 0.5; // [-0.5, 0.5)
        let (drift_pct, quantity) = match self.scenario {
            Scenario::Trend => (0.02 + noise * 0.10, 1.0 + self.next_unit() * 9.0),
            Scenario::Shock => {
                let drift = if self.step == 30 {
                    -6.0 // one-step crash
                } else if (31..40).contains(&self.step) {
                    0.30 // partial recovery
                } else {
                    noise * 0.10
                };
                (drift, 5.0 + self.next_unit() * 45.0)
            }
            Scenario::LiquidityDrought => (noise * 1.20, self.next_unit() * 0.05),
        };
        self.price = (self.price * (1.0 + drift_pct / 100.0)).max(1e-9);
        self.step = self.step.saturating_add(1);
        MarketEvent::new(
            Source::WorldWeaver,
            "synthetic",
            self.symbol.clone(),
            self.price,
            quantity,
            self.step, // synthetic step counter, not wall-clock time
            true,
        )
    }

    pub fn scenario(&self) -> Scenario {
        self.scenario
    }
}

/// Spawn-friendly loop: emit `count` synthetic events (or run until the
/// receiver closes when `count` is None), paced by `interval`.
/// Returns how many events were sent. Bounded channel backpressure applies.
pub async fn run_world_weaver(
    mut weaver: WorldWeaver,
    tx: mpsc::Sender<MarketEvent>,
    interval: Duration,
    count: Option<u64>,
) -> u64 {
    let mut sent = 0_u64;
    loop {
        if count.is_some_and(|limit| sent >= limit) {
            break;
        }
        // Fail closed: an invalid synthetic event stops the producer
        // instead of panicking or emitting a non-conforming tick.
        let Ok(event) = weaver.next_event() else { break };
        if tx.send(event).await.is_err() {
            break;
        }
        sent += 1;
        if !interval.is_zero() {
            tokio::time::sleep(interval).await;
        }
    }
    sent
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deterministic_and_labelled_synthetic_paper_only() {
        let mut a = WorldWeaver::new(Scenario::Shock, "BTCUSDT", 100.0, 42);
        let mut b = WorldWeaver::new(Scenario::Shock, "BTCUSDT", 100.0, 42);
        for _ in 0..50 {
            let (ea, eb) = (a.next_event().unwrap(), b.next_event().unwrap());
            assert_eq!(ea, eb);
            assert!(ea.synthetic && ea.paper_only && !ea.live_trading_authorized);
            assert_eq!(ea.venue, "synthetic");
            ea.validate().unwrap();
        }
    }

    #[test]
    fn shock_scenario_actually_drops() {
        let mut w = WorldWeaver::new(Scenario::Shock, "BTCUSDT", 100.0, 7);
        let prices: Vec<f64> = (0..35).map(|_| w.next_event().unwrap().price).collect();
        assert!(prices[30] < prices[29] * 0.95, "shock step must drop >5%");
    }

    #[tokio::test]
    async fn run_emits_bounded_count() {
        let (tx, mut rx) = mpsc::channel(8);
        let sent = run_world_weaver(
            WorldWeaver::new(Scenario::Trend, "ETHUSDT", 10.0, 1),
            tx,
            Duration::ZERO,
            Some(5),
        )
        .await;
        assert_eq!(sent, 5);
        let mut n = 0;
        while rx.recv().await.is_some() {
            n += 1;
        }
        assert_eq!(n, 5);
    }

    #[test]
    fn invalid_symbol_fails_closed_instead_of_panicking() {
        // Symbol comes from operator config (OSIRIS_WORLD_WEAVER_SYMBOL);
        // empty/oversized values previously hit expect() and panicked.
        for symbol in ["", "X".repeat(33).as_str()] {
            let mut w = WorldWeaver::new(Scenario::Trend, symbol, 100.0, 1);
            assert_eq!(w.next_event().unwrap_err(), "invalid_symbol_or_venue");
        }
    }

    #[test]
    fn overflowing_price_fails_closed_instead_of_panicking() {
        let mut w = WorldWeaver::new(Scenario::Trend, "BTCUSDT", f64::MAX, 1);
        for _ in 0..10 {
            match w.next_event() {
                Ok(event) => assert!(event.price.is_finite() && event.price > 0.0),
                Err(reason) => assert_eq!(reason, "invalid_price"),
            }
        }
    }

    #[tokio::test]
    async fn run_emits_nothing_on_invalid_config() {
        let (tx, mut rx) = mpsc::channel(8);
        let sent = run_world_weaver(
            WorldWeaver::new(Scenario::Trend, "", 100.0, 1),
            tx,
            Duration::ZERO,
            Some(5),
        )
        .await;
        assert_eq!(sent, 0);
        assert!(rx.recv().await.is_none());
    }
}
