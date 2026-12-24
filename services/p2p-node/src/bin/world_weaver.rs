//! WorldWeaver binary: print deterministic SYNTHETIC market events as JSON
//! lines for paper-only pipeline testing. This is simulated data, never
//! real market data. Env: OSIRIS_WORLD_WEAVER_SCENARIO=trend|shock|
//! liquidity_drought, OSIRIS_WORLD_WEAVER_COUNT (default 20, max 100000),
//! OSIRIS_WORLD_WEAVER_SEED, OSIRIS_WORLD_WEAVER_SYMBOL.
use osiris_p2p_node::env_config::optional_env;
use osiris_p2p_node::world_weaver::{run_world_weaver, Scenario, WorldWeaver};
use std::time::Duration;
use tokio::sync::mpsc;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let scenario = Scenario::parse(
        optional_env("OSIRIS_WORLD_WEAVER_SCENARIO")?
            .as_deref()
            .unwrap_or("shock"),
    )?;
    let count: u64 = optional_env("OSIRIS_WORLD_WEAVER_COUNT")?
        .map(|v| v.parse())
        .transpose()?
        .unwrap_or(20);
    if count == 0 || count > 100_000 {
        return Err("OSIRIS_WORLD_WEAVER_COUNT must be 1..=100000".into());
    }
    let seed: u64 = optional_env("OSIRIS_WORLD_WEAVER_SEED")?
        .map(|v| v.parse())
        .transpose()?
        .unwrap_or(42);
    let symbol = optional_env("OSIRIS_WORLD_WEAVER_SYMBOL")?
        .unwrap_or_else(|| "BTCUSDT".into());
    if symbol.trim().is_empty() {
        return Err("OSIRIS_WORLD_WEAVER_SYMBOL was set but empty".into());
    }
    eprintln!(
        "world_weaver scenario={} synthetic=true paper_only=true live_trading_authorized=false",
        scenario.label()
    );
    let (tx, mut rx) = mpsc::channel(64);
    let producer = tokio::spawn(run_world_weaver(
        WorldWeaver::new(scenario, symbol, 100.0, seed),
        tx,
        Duration::ZERO,
        Some(count),
    ));
    while let Some(event) = rx.recv().await {
        println!("{}", serde_json::to_string(&event)?);
    }
    let sent = producer.await?;
    if sent != count {
        return Err(format!(
            "world_weaver emitted {sent} of {count} events (invalid symbol/config?)"
        )
        .into());
    }
    Ok(())
}
