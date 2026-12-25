//! Spec pipeline wiring: Ghost -> Oracle + WebWeaver -> DivineArbiter ->
//! ShadowNetwork broadcast, over bounded `tokio::sync::mpsc` channels
//! (alerts fan out on a `tokio::sync::broadcast` channel).
//!
//! PAPER-ONLY: events/alerts carry `paper_only=true`,
//! `live_trading_authorized=false` (see `spec_events`); invalid or
//! live-claiming events are dropped at ingress. The ShadowNetwork stage is
//! an in-process broadcast of advisory alerts — it does not place orders
//! and does not by itself publish to the libp2p gossip mesh. The standalone
//! `ghost_sniffer`/`oracle_engine`/`web_weaver`/`divine_arbiter`/
//! `shadow_network` binaries keep working unchanged; this module is the
//! integrated data flow they previously lacked.

use crate::spec_events::{Alert, MarketEvent, Severity, Signal, Source};
use futures::StreamExt;
use serde_json::Value;
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};
use tokio::sync::{broadcast, mpsc};
use crate::ws_config::bounded_ws_config;
use tokio_tungstenite::{connect_async_with_config, tungstenite::Message};

pub const CHANNEL_CAPACITY: usize = 1024;
pub const SHADOW_CAPACITY: usize = 256;
/// Hard cap on per-symbol/per-venue detector state. Symbols are bounded
/// labels, but the *number* of distinct symbols was not: a feed (or a
/// future ingress) minting fresh symbols grew these maps without bound.
/// At capacity, new keys are dropped (existing keys keep updating), so
/// memory stays bounded and established symbols keep working.
pub const MAX_TRACKED_KEYS: usize = 256;

#[derive(Clone, Copy, Debug)]
pub struct PipelineConfig {
    /// Cross-venue discrepancy (%) at which Oracle emits a signal.
    pub oracle_threshold_pct: f64,
    /// Quantity considered a "wall" by WebWeaver.
    pub weaver_large_qty: f64,
    /// Single-signal magnitude (%) at which Arbiter warns.
    pub arbiter_warn_pct: f64,
    /// Minimum time between alerts for the same symbol.
    pub alert_cooldown: Duration,
}

impl Default for PipelineConfig {
    fn default() -> Self {
        Self {
            oracle_threshold_pct: 0.05,
            weaver_large_qty: 50.0,
            arbiter_warn_pct: 0.5,
            alert_cooldown: Duration::from_secs(30),
        }
    }
}

// ---------------------------------------------------------------- Ghost --

/// Parse a public Binance trade message (raw or combined-stream envelope)
/// into a shared `MarketEvent`. No orders, no private gateways.
/// Hard cap on one websocket text frame, checked before JSON parsing
/// so a hostile/broken feed cannot force unbounded allocation (the
/// tungstenite default admits ~64 MiB messages). Magnitude is already
/// capped at 1e15 by `MarketEvent::new`.
pub const MAX_FRAME_BYTES: usize = 64 * 1024;

pub fn parse_ghost_trade(raw: &str, venue: &str) -> Option<MarketEvent> {
    if raw.len() > MAX_FRAME_BYTES {
        return None;
    }
    let envelope: Value = serde_json::from_str(raw).ok()?;
    let trade = envelope.get("data").unwrap_or(&envelope);
    if trade.get("e")?.as_str()? != "trade" {
        return None;
    }
    let symbol = trade.get("s")?.as_str()?;
    let price = trade.get("p")?.as_str()?.parse::<f64>().ok()?;
    // No fabricated defaults: a trade missing/invalid quantity or
    // event time is malformed, not a zero-quantity trade at epoch.
    // Defaulting q=0 also manufactures a WebWeaver "wall vanished"
    // signal against the previous real quantity.
    let quantity = trade.get("q")?.as_str()?.parse::<f64>().ok()?;
    let event_ms = trade.get("T")?.as_u64()?;
    if event_ms == 0 {
        return None;
    }
    MarketEvent::new(Source::Ghost, venue, symbol, price, quantity, event_ms, false).ok()
}

/// Live Ghost feed (public Binance trade streams) into the pipeline.
/// Only started when explicitly enabled (see `main.rs` env gate).
pub async fn run_ghost_feed(tx: mpsc::Sender<MarketEvent>) {
    const STREAMS: &[&str] = &["btcusdt", "ethusdt", "solusdt", "bnbusdt"];
    let streams = STREAMS.iter().map(|s| format!("{s}@trade")).collect::<Vec<_>>().join("/");
    let endpoint = format!("wss://stream.binance.com:9443/stream?streams={streams}");
    let mut retry = 1_u64;
    loop {
        match tokio::time::timeout(Duration::from_secs(15), connect_async_with_config(&endpoint, Some(bounded_ws_config()), false)).await {
            Ok(Ok((socket, _))) => {
                retry = 1;
                let (_, mut incoming) = socket.split();
                loop {
                    match tokio::time::timeout(Duration::from_secs(30), incoming.next()).await {
                        Ok(Some(Ok(Message::Text(text)))) => {
                            if let Some(event) = parse_ghost_trade(&text, "binance-global") {
                                if tx.send(event).await.is_err() {
                                    return;
                                }
                            }
                        }
                        Ok(Some(Ok(Message::Close(_)))) | Ok(None) | Ok(Some(Err(_))) | Err(_) => {
                            break
                        }
                        Ok(Some(Ok(_))) => {}
                    }
                }
            }
            Ok(Err(error)) => eprintln!("spec_pipeline ghost feed unavailable: {error}"),
            Err(_) => eprintln!("spec_pipeline ghost feed connection timeout"),
        }
        if tx.is_closed() {
            return;
        }
        tokio::time::sleep(Duration::from_secs(retry)).await;
        retry = (retry * 2).min(60);
    }
}

// --------------------------------------------------------------- Oracle --

/// Cross-venue price-discrepancy detector over pipeline events.
/// A discrepancy is not executable arbitrage.
/// Cross-venue comparison window: a stored tick older/newer than this
/// versus the incoming event is stale evidence, not a discrepancy.
/// Synthetic step counters and epoch-ms both use this delta bound.
pub const MAX_EVENT_SKEW_MS: u64 = 60_000;

#[derive(Default)]
pub struct Oracle {
    // (symbol, venue) -> (price, event_ms, synthetic)
    last: HashMap<(String, String), (f64, u64, bool)>,
}

impl Oracle {
    pub fn observe(&mut self, event: &MarketEvent, threshold_pct: f64) -> Option<Signal> {
        // Fail closed on a non-positive/non-finite threshold: 0 or a
        // negative value would signal on identical prices (gap 0 >= -x),
        // turning detector config error into alert spam.
        if !threshold_pct.is_finite() || threshold_pct <= 0.0 {
            return None;
        }
        // Direct callers bypass ingress fan-out validation; a
        // live-claiming/mislabelled/malformed event must never signal
        // or poison tracked state.
        if event.validate().is_err() {
            return None;
        }
        let mut signal = None;
        for ((symbol, venue), (price, event_ms, synthetic)) in &self.last {
            // Same synthetic class only: comparing a synthetic tick
            // against a real one (or vice versa) could emit a signal
            // labelled real that is partly simulation. Stale stored
            // ticks are not evidence of a current discrepancy.
            if symbol == &event.symbol && venue != &event.venue
                && *synthetic == event.synthetic
                && event.event_ms.abs_diff(*event_ms) <= MAX_EVENT_SKEW_MS {
                let gap_pct = (event.price - price) / price * 100.0;
                if gap_pct.abs() >= threshold_pct {
                    signal = Some(Signal {
                        source: Source::Oracle,
                        symbol: event.symbol.clone(),
                        magnitude_pct: gap_pct,
                        detail: format!(
                            "cross-venue discrepancy {gap_pct:.4}% {} vs {venue} (not net arbitrage)",
                            event.venue
                        ),
                        synthetic: event.synthetic,
                        event_ms: event.event_ms,
                    });
                }
            }
        }
        let key = (event.symbol.clone(), event.venue.clone());
        // An out-of-order/replayed older tick must not overwrite the
        // newer tracked price for its venue.
        let stale_replay = self.last.get(&key)
            .is_some_and(|(_, stored_ms, _)| event.event_ms < *stored_ms);
        if !stale_replay
            && (self.last.len() < MAX_TRACKED_KEYS || self.last.contains_key(&key)) {
            self.last.insert(key, (event.price, event.event_ms, event.synthetic));
        }
        signal
    }
}

// ------------------------------------------------------------ WebWeaver --

/// Liquidity-anomaly detector: a large quantity that abruptly vanishes.
/// This is an observation, not proof of spoofing.
#[derive(Default)]
pub struct WebWeaver {
    // (symbol, synthetic) -> (quantity, event_ms); synthetic and real
    // quantities are separate series, never one wall/vanish pair.
    last_qty: HashMap<(String, bool), (f64, u64)>,
}

impl WebWeaver {
    pub fn observe(&mut self, event: &MarketEvent, large_qty: f64) -> Option<Signal> {
        // Fail closed, before mutating state: large_qty <= 0 makes every
        // previous quantity a "wall" (previous >= -x always holds).
        if !large_qty.is_finite() || large_qty <= 0.0 {
            return None;
        }
        if event.validate().is_err() {
            return None;
        }
        let key = (event.symbol.clone(), event.synthetic);
        if self.last_qty.len() >= MAX_TRACKED_KEYS && !self.last_qty.contains_key(&key) {
            return None;
        }
        // Out-of-order/replayed older tick: neither signal nor
        // overwrite the newer tracked quantity.
        if self.last_qty.get(&key)
            .is_some_and(|(_, stored_ms)| event.event_ms < *stored_ms) {
            return None;
        }
        let previous = self.last_qty.insert(key, (event.quantity, event.event_ms));
        let (previous, previous_ms) = previous?;
        // A wall seen long ago vanishing now is stale evidence, not a
        // current liquidity anomaly.
        if event.event_ms.abs_diff(previous_ms) > MAX_EVENT_SKEW_MS {
            return None;
        }
        if previous >= large_qty && event.quantity < previous * 0.1 {
            let drop_pct = (previous - event.quantity) / previous * 100.0;
            return Some(Signal {
                source: Source::WebWeaver,
                symbol: event.symbol.clone(),
                magnitude_pct: drop_pct,
                detail: format!(
                    "large quantity {previous:.2} -> {:.2} (liquidity change, not spoofing proof)",
                    event.quantity
                ),
                synthetic: event.synthetic,
                event_ms: event.event_ms,
            });
        }
        None
    }
}

// --------------------------------------------------------- DivineArbiter --

/// Combines Oracle/WebWeaver signals into paper-only alerts. Two stages
/// agreeing on a symbol escalate to Critical; a single strong signal warns.
/// Per-symbol cooldown prevents alert spam. Never emits order instructions.
pub struct DivineArbiter {
    config: PipelineConfig,
    recent: HashMap<String, Vec<(Source, Instant)>>,
    last_alert: HashMap<String, Instant>,
}

impl DivineArbiter {
    pub fn new(config: PipelineConfig) -> Self {
        Self { config, recent: HashMap::new(), last_alert: HashMap::new() }
    }

    pub fn observe(&mut self, signal: Signal, now: Instant) -> Option<Alert> {
        signal.validate().ok()?;
        if self.recent.len() >= MAX_TRACKED_KEYS && !self.recent.contains_key(&signal.symbol) {
            // Prune fully-expired symbols first; only drop the new symbol
            // if the cap is genuinely full of live state.
            let window = Duration::from_secs(60);
            self.recent.retain(|_, entries| {
                entries.iter().any(|(_, at)| now.saturating_duration_since(*at) <= window)
            });
            self.last_alert.retain(|symbol, _| self.recent.contains_key(symbol));
            if self.recent.len() >= MAX_TRACKED_KEYS {
                return None;
            }
        }
        let window = Duration::from_secs(60);
        let entry = self.recent.entry(signal.symbol.clone()).or_default();
        entry.retain(|(_, at)| now.saturating_duration_since(*at) <= window);
        if !entry.iter().any(|(source, _)| *source == signal.source) {
            entry.push((signal.source, now));
        }
        let contributors: Vec<String> = entry
            .iter()
            .map(|(source, _)| match source {
                Source::Oracle => "oracle".to_string(),
                Source::WebWeaver => "web_weaver".to_string(),
                other => format!("{other:?}").to_lowercase(),
            })
            .collect();
        let agreeing = contributors.len() >= 2;
        // WebWeaver magnitude is a quantity-drop %, not a price move; only
        // price-scale signals use the warn threshold on their own.
        // A non-positive/non-finite warn threshold must not make every
        // Oracle signal "strong" on its own; two-source agreement above
        // is unaffected.
        let strong = signal.source == Source::Oracle
            && self.config.arbiter_warn_pct.is_finite()
            && self.config.arbiter_warn_pct > 0.0
            && signal.magnitude_pct.abs() >= self.config.arbiter_warn_pct;
        if !agreeing && !strong {
            return None;
        }
        if let Some(last) = self.last_alert.get(&signal.symbol) {
            if now.saturating_duration_since(*last) < self.config.alert_cooldown {
                return None;
            }
        }
        self.last_alert.insert(signal.symbol.clone(), now);
        let severity = if agreeing { Severity::Critical } else { Severity::Warning };
        Some(Alert::new(
            severity,
            signal.symbol.clone(),
            format!(
                "{}paper-only alert: {}",
                if signal.synthetic { "SYNTHETIC " } else { "" },
                signal.detail
            ),
            contributors,
            signal.synthetic,
        ))
    }
}

// ---------------------------------------------------------- ShadowNetwork --

/// ShadowNetwork broadcast channel for Arbiter alerts. Subscribers are
/// advisory consumers (logging, dashboard, gossip bridge); a lagging
/// subscriber drops old alerts rather than blocking the pipeline.
pub fn shadow_channel() -> (broadcast::Sender<Alert>, broadcast::Receiver<Alert>) {
    broadcast::channel(SHADOW_CAPACITY)
}

pub fn publish_alert(tx: &broadcast::Sender<Alert>, alert: Alert) -> Result<usize, String> {
    alert.validate()?;
    // No subscribers is fine: the alert is still counted as published=0.
    Ok(tx.send(alert).unwrap_or(0))
}

// -------------------------------------------------------------- Pipeline --

pub struct PipelineHandle {
    pub shadow_tx: broadcast::Sender<Alert>,
    tasks: Vec<tokio::task::JoinHandle<()>>,
}

impl PipelineHandle {
    pub fn subscribe(&self) -> broadcast::Receiver<Alert> {
        self.shadow_tx.subscribe()
    }
    pub fn abort(&self) {
        for task in &self.tasks {
            task.abort();
        }
    }
}

/// Wire the full data flow and spawn each stage with `tokio::spawn`:
/// ingress (Ghost/WorldWeaver events) -> fan-out -> Oracle + WebWeaver ->
/// DivineArbiter -> ShadowNetwork broadcast.
pub fn spawn_pipeline(
    mut ingress: mpsc::Receiver<MarketEvent>,
    config: PipelineConfig,
) -> PipelineHandle {
    let (oracle_tx, mut oracle_rx) = mpsc::channel::<MarketEvent>(CHANNEL_CAPACITY);
    let (weaver_tx, mut weaver_rx) = mpsc::channel::<MarketEvent>(CHANNEL_CAPACITY);
    let (signal_tx, mut signal_rx) = mpsc::channel::<Signal>(CHANNEL_CAPACITY);
    let (shadow_tx, _shadow_rx) = shadow_channel();

    let fan_out = tokio::spawn(async move {
        while let Some(event) = ingress.recv().await {
            if event.validate().is_err() {
                continue; // fail closed: drop live-claiming/malformed events
            }
            // try_send: a stalled stage drops events instead of wedging ingress.
            let _ = oracle_tx.try_send(event.clone());
            let _ = weaver_tx.try_send(event);
        }
    });

    let oracle_signals = signal_tx.clone();
    let oracle_task = tokio::spawn(async move {
        let mut oracle = Oracle::default();
        while let Some(event) = oracle_rx.recv().await {
            if let Some(signal) = oracle.observe(&event, config.oracle_threshold_pct) {
                if oracle_signals.send(signal).await.is_err() {
                    break;
                }
            }
        }
    });

    let weaver_task = tokio::spawn(async move {
        let mut weaver = WebWeaver::default();
        while let Some(event) = weaver_rx.recv().await {
            if let Some(signal) = weaver.observe(&event, config.weaver_large_qty) {
                if signal_tx.send(signal).await.is_err() {
                    break;
                }
            }
        }
    });

    let arbiter_shadow = shadow_tx.clone();
    let arbiter_task = tokio::spawn(async move {
        let mut arbiter = DivineArbiter::new(config);
        while let Some(signal) = signal_rx.recv().await {
            if let Some(alert) = arbiter.observe(signal, Instant::now()) {
                let _ = publish_alert(&arbiter_shadow, alert);
            }
        }
    });

    PipelineHandle { shadow_tx, tasks: vec![fan_out, oracle_task, weaver_task, arbiter_task] }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::world_weaver::{run_world_weaver, Scenario, WorldWeaver};

    fn event(venue: &str, price: f64, qty: f64) -> MarketEvent {
        MarketEvent::new(Source::Ghost, venue, "BTCUSDT", price, qty, 1, false).unwrap()
    }

    #[test]
    fn ghost_parse_accepts_trade_rejects_other() {
        let raw = r#"{"stream":"btcusdt@trade","data":{"e":"trade","s":"BTCUSDT","p":"101.5","q":"2","T":1234}}"#;
        let e = parse_ghost_trade(raw, "binance-global").unwrap();
        assert_eq!((e.price, e.quantity, e.event_ms), (101.5, 2.0, 1234));
        assert!(e.paper_only && !e.synthetic);
        assert!(parse_ghost_trade(r#"{"data":{"e":"depthUpdate"}}"#, "v").is_none());
        assert!(parse_ghost_trade("{}", "v").is_none());
        // Oversized frame dropped before JSON parse allocation;
        // magnitude already capped via MarketEvent (1e15), pinned here.
        let big = format!(
            r#"{{"e":"trade","s":"BTCUSDT","p":"101.5","q":"2","T":1234,"pad":"{}"}}"#,
            "x".repeat(70_000)
        );
        assert!(parse_ghost_trade(&big, "binance-global").is_none());
        assert!(parse_ghost_trade(
            r#"{"e":"trade","s":"BTCUSDT","p":"1e308","q":"2","T":1234}"#,
            "binance-global"
        )
        .is_none());
        // Missing/invalid q or T must drop the frame, never fabricate
        // quantity=0 (a fake WebWeaver wall-vanish) or event_ms=0.
        for raw in [
            r#"{"e":"trade","s":"BTCUSDT","p":"101.5","T":1234}"#,
            r#"{"e":"trade","s":"BTCUSDT","p":"101.5","q":"bogus","T":1234}"#,
            r#"{"e":"trade","s":"BTCUSDT","p":"101.5","q":"-1","T":1234}"#,
            r#"{"e":"trade","s":"BTCUSDT","p":"101.5","q":"2"}"#,
            r#"{"e":"trade","s":"BTCUSDT","p":"101.5","q":"2","T":0}"#,
            r#"{"e":"trade","s":"BTCUSDT","p":"101.5","q":"2","T":"1234"}"#,
        ] {
            assert!(parse_ghost_trade(raw, "binance-global").is_none(), "accepted {raw}");
        }
    }

    #[test]
    fn oracle_and_weaver_signals() {
        let mut oracle = Oracle::default();
        assert!(oracle.observe(&event("binance-us", 100.0, 1.0), 0.05).is_none());
        let s = oracle.observe(&event("binance-global", 101.0, 1.0), 0.05).unwrap();
        assert_eq!(s.source, Source::Oracle);
        assert!((s.magnitude_pct - 1.0).abs() < 1e-9);

        let mut weaver = WebWeaver::default();
        assert!(weaver.observe(&event("binance-global", 100.0, 100.0), 50.0).is_none());
        let s = weaver.observe(&event("binance-global", 100.0, 1.0), 50.0).unwrap();
        assert_eq!(s.source, Source::WebWeaver);
    }

    #[test]
    fn invalid_detector_thresholds_fail_closed() {
        // Identical cross-venue prices must never signal, whatever a
        // misconfigured threshold says (0 / negative / NaN / inf).
        for threshold in [0.0, -1.0, f64::NAN, f64::INFINITY] {
            let mut oracle = Oracle::default();
            assert!(oracle.observe(&event("binance-us", 100.0, 1.0), threshold).is_none());
            assert!(
                oracle.observe(&event("binance-global", 100.0, 1.0), threshold).is_none(),
                "threshold {threshold} signalled on identical prices"
            );
            // A tiny previous quantity is not a wall under bad config,
            // and bad config must not poison the tracked quantity.
            let mut weaver = WebWeaver::default();
            assert!(weaver.observe(&event("binance-global", 100.0, 100.0), threshold).is_none());
            assert!(weaver.last_qty.is_empty());
            assert!(weaver.observe(&event("binance-global", 100.0, 1.0), threshold).is_none());
        }
        // A non-positive warn threshold cannot make a lone weak Oracle
        // signal alert; a sane threshold still can.
        let weak = Signal {
            source: Source::Oracle,
            symbol: "BTCUSDT".into(),
            magnitude_pct: 0.01,
            detail: "gap".into(),
            synthetic: false,
            event_ms: 1,
        };
        for warn in [0.0, -1.0, f64::NAN] {
            let config = PipelineConfig { arbiter_warn_pct: warn, ..Default::default() };
            let mut arbiter = DivineArbiter::new(config);
            assert!(arbiter.observe(weak.clone(), Instant::now()).is_none(), "warn {warn}");
        }
        // Out-of-order `now` must not panic (saturating durations).
        let config = PipelineConfig { alert_cooldown: Duration::ZERO, ..Default::default() };
        let mut arbiter = DivineArbiter::new(config);
        let now = Instant::now();
        let strong = Signal { magnitude_pct: 5.0, ..weak };
        assert!(arbiter.observe(strong.clone(), now + Duration::from_secs(10)).is_some());
        let _ = arbiter.observe(strong, now);
    }

    #[test]
    fn arbiter_escalates_on_agreement_and_cools_down() {
        let config = PipelineConfig { alert_cooldown: Duration::from_secs(30), ..Default::default() };
        let mut arbiter = DivineArbiter::new(config);
        let now = Instant::now();
        let weaver_signal = Signal {
            source: Source::WebWeaver,
            symbol: "BTCUSDT".into(),
            magnitude_pct: 99.0,
            detail: "wall vanished".into(),
            synthetic: false,
            event_ms: 1,
        };
        // WebWeaver alone does not alert (quantity %, not price move).
        assert!(arbiter.observe(weaver_signal, now).is_none());
        let oracle_signal = Signal {
            source: Source::Oracle,
            symbol: "BTCUSDT".into(),
            magnitude_pct: 0.2,
            detail: "gap".into(),
            synthetic: false,
            event_ms: 2,
        };
        let alert = arbiter.observe(oracle_signal.clone(), now).unwrap();
        assert_eq!(alert.severity, Severity::Critical);
        assert_eq!(alert.contributors.len(), 2);
        assert!(alert.paper_only && !alert.live_trading_authorized);
        // Cooldown suppresses an immediate repeat.
        assert!(arbiter.observe(oracle_signal, now).is_none());
    }

    #[tokio::test]
    async fn pipeline_end_to_end_broadcasts_paper_only_alert() {
        let config = PipelineConfig { alert_cooldown: Duration::ZERO, ..Default::default() };
        let (tx, rx) = mpsc::channel(16);
        let pipeline = spawn_pipeline(rx, config);
        let mut shadow = pipeline.subscribe();
        tx.send(event("binance-us", 100.0, 1.0)).await.unwrap();
        tx.send(event("binance-global", 102.0, 100.0)).await.unwrap();
        tx.send(event("binance-global", 102.0, 1.0)).await.unwrap();
        let alert = tokio::time::timeout(Duration::from_secs(5), shadow.recv())
            .await
            .expect("alert within timeout")
            .expect("shadow channel open");
        assert_eq!(alert.symbol, "BTCUSDT");
        assert!(alert.paper_only && !alert.live_trading_authorized && !alert.synthetic);
        pipeline.abort();
    }

    #[tokio::test]
    async fn world_weaver_synthetic_flow_stays_labelled() {
        let config = PipelineConfig { alert_cooldown: Duration::ZERO, ..Default::default() };
        let (tx, rx) = mpsc::channel(64);
        let pipeline = spawn_pipeline(rx, config);
        let mut shadow = pipeline.subscribe();
        // Synthetic shock on one venue + a second synthetic-priced venue is
        // not needed: feed WorldWeaver directly and assert no alert ever
        // loses the synthetic label if one fires; at minimum events flow.
        let sent = run_world_weaver(
            WorldWeaver::new(Scenario::Shock, "BTCUSDT", 100.0, 3),
            tx,
            Duration::ZERO,
            Some(40),
        )
        .await;
        assert_eq!(sent, 40);
        if let Ok(Ok(alert)) =
            tokio::time::timeout(Duration::from_millis(300), shadow.recv()).await
        {
            assert!(alert.synthetic && alert.paper_only);
            assert!(alert.message.contains("SYNTHETIC"));
        }
        pipeline.abort();
    }

    #[test]
    fn stale_mixed_or_replayed_ticks_never_signal() {
        let at = |venue: &str, price: f64, qty: f64, ms: u64| {
            MarketEvent::new(Source::Ghost, venue, "BTCUSDT", price, qty, ms, false).unwrap()
        };
        // Stale stored tick vs fresh tick: no discrepancy signal.
        let mut oracle = Oracle::default();
        assert!(oracle.observe(&at("binance-us", 100.0, 1.0, 1_000), 0.05).is_none());
        assert!(oracle.observe(&at("binance-global", 110.0, 1.0, 1_000 + MAX_EVENT_SKEW_MS + 1), 0.05).is_none());
        // Replayed older tick must not overwrite the newer price:
        // fresh global 110 vs us 100 signals, then replay us@older 110
        // and a fresh global 110 must still compare against us=100.
        let mut oracle = Oracle::default();
        oracle.observe(&at("binance-us", 100.0, 1.0, 10_000), 0.05);
        assert!(oracle.observe(&at("binance-global", 110.0, 1.0, 10_000), 0.05).is_some());
        oracle.observe(&at("binance-us", 110.0, 1.0, 9_000), 0.05);
        assert!(oracle.observe(&at("binance-global", 110.0, 1.0, 10_001), 0.05).is_some());
        // Synthetic vs real never cross-compare (signal would be
        // labelled real yet partly simulation).
        let synthetic = MarketEvent::new(
            Source::WorldWeaver, "synthetic", "BTCUSDT", 100.0, 1.0, 10_000, true,
        ).unwrap();
        let mut oracle = Oracle::default();
        oracle.observe(&synthetic, 0.05);
        assert!(oracle.observe(&at("binance-global", 110.0, 1.0, 10_000), 0.05).is_none());
        // Invalid/live-claiming event via direct call: no signal, no state.
        let mut bad = at("binance-us", 100.0, 1.0, 10_000);
        bad.live_trading_authorized = true;
        let mut oracle = Oracle::default();
        assert!(oracle.observe(&bad, 0.05).is_none() && oracle.last.is_empty());
        let mut weaver = WebWeaver::default();
        assert!(weaver.observe(&bad, 50.0).is_none() && weaver.last_qty.is_empty());
        // WebWeaver: stale wall, replayed tick, synthetic/real mix.
        let mut weaver = WebWeaver::default();
        weaver.observe(&at("binance-global", 100.0, 100.0, 1_000), 50.0);
        assert!(weaver.observe(&at("binance-global", 100.0, 1.0, 1_000 + MAX_EVENT_SKEW_MS + 1), 50.0).is_none());
        let mut weaver = WebWeaver::default();
        weaver.observe(&at("binance-global", 100.0, 100.0, 10_000), 50.0);
        assert!(weaver.observe(&at("binance-global", 100.0, 1.0, 9_000), 50.0).is_none());
        assert!(weaver.observe(&at("binance-global", 100.0, 1.0, 10_001), 50.0).is_some());
        let synthetic_wall = MarketEvent::new(
            Source::WorldWeaver, "synthetic", "BTCUSDT", 100.0, 100.0, 10_000, true,
        ).unwrap();
        let mut weaver = WebWeaver::default();
        weaver.observe(&synthetic_wall, 50.0);
        assert!(weaver.observe(&at("binance-global", 100.0, 1.0, 10_001), 50.0).is_none());
    }

    #[test]
    fn detector_state_is_bounded_by_symbol_count() {
        let mut oracle = Oracle::default();
        let mut weaver = WebWeaver::default();
        for i in 0..(MAX_TRACKED_KEYS + 50) {
            let e = MarketEvent::new(
                Source::Ghost, "binance-global", format!("SYM{i}"), 100.0, 1.0, 1, false,
            ).unwrap();
            oracle.observe(&e, 0.05);
            weaver.observe(&e, 50.0);
        }
        assert!(oracle.last.len() <= MAX_TRACKED_KEYS);
        assert!(weaver.last_qty.len() <= MAX_TRACKED_KEYS);

        let mut arbiter = DivineArbiter::new(PipelineConfig::default());
        let now = Instant::now();
        for i in 0..(MAX_TRACKED_KEYS + 50) {
            arbiter.observe(Signal {
                source: Source::WebWeaver,
                symbol: format!("SYM{i}"),
                magnitude_pct: 99.0,
                detail: "wall vanished".into(),
                synthetic: false,
                event_ms: 1,
            }, now);
        }
        assert!(arbiter.recent.len() <= MAX_TRACKED_KEYS);
        assert!(arbiter.last_alert.len() <= MAX_TRACKED_KEYS);
    }

}
