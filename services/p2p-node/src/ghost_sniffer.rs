//! Public Binance trade-stream observer. No orders, private gateways or stealth claims.
//! Requires network access; timestamps are local receipt timestamps, not latency guarantees.
use futures::StreamExt;
use serde_json::Value;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use osiris_p2p_node::ws_config::bounded_ws_config;
use tokio_tungstenite::{connect_async_with_config, tungstenite::Message};

const STREAMS: &[&str] = &["btcusdt", "ethusdt", "solusdt", "bnbusdt"];
/// Uppercase symbols the subscribed streams may legitimately report.
/// Anything else is not printed: a server-supplied symbol flowed raw
/// into stdout, so control characters were terminal/log injection.
const SYMBOLS: &[&str] = &["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"];

/// Hard cap on one websocket text frame, checked before JSON parsing
/// so a hostile/broken feed cannot force unbounded allocation (the
/// tungstenite default admits ~64 MiB messages). Real trade/depth
/// frames are well under 1 KiB; 64 KiB matches the repo's other
/// bounded-input caps (paper-signal/receipt verify bins).
const MAX_FRAME_BYTES: usize = 64 * 1024;
/// Repo-wide magnitude convention (paper_signal::MAX_MAGNITUDE).
const MAX_MAGNITUDE: f64 = 1e15;
fn trade_fields(message: &str) -> Option<(String, String, u64)> {
    if message.len() > MAX_FRAME_BYTES { return None; }
    let envelope: Value = serde_json::from_str(message).ok()?;
    let trade = envelope.get("data")?;
    if trade.get("e")?.as_str()? != "trade" {
        return None;
    }
    let symbol = trade.get("s")?.as_str()?;
    let price = trade.get("p")?.as_str()?;
    let exchange_ms = trade.get("T")?.as_u64()?;
    let parsed_price = price.parse::<f64>().ok()?;
    if !SYMBOLS.contains(&symbol) || exchange_ms == 0
        || !parsed_price.is_finite() || parsed_price <= 0.0 || parsed_price > MAX_MAGNITUDE {
        return None;
    }
    Some((symbol.to_owned(), price.to_owned(), exchange_ms))
}

#[tokio::main]
async fn main() {
    let streams = STREAMS.iter().map(|symbol| format!("{symbol}@trade")).collect::<Vec<_>>().join("/");
    let endpoint = format!("wss://stream.binance.com:9443/stream?streams={streams}");
    let mut retry = 1_u64;
    loop {
        // Bounded connect/read like every sibling observer: a hung
        // socket previously looked alive forever on stale data.
        match tokio::time::timeout(Duration::from_secs(15), connect_async_with_config(&endpoint, Some(bounded_ws_config()), false)).await {
            Ok(Ok((socket, _))) => {
                eprintln!("Connected to public Binance trade stream");
                retry = 1;
                let (_, mut incoming) = socket.split();
                loop {
                    let result = match tokio::time::timeout(Duration::from_secs(30), incoming.next()).await {
                        Ok(Some(result)) => result,
                        _ => break,
                    };
                    match result {
                        Ok(Message::Text(text)) => {
                            if let Some((symbol, price, exchange_ms)) = trade_fields(&text) {
                                let received_ns = SystemTime::now().duration_since(UNIX_EPOCH)
                                    .map(|duration| duration.as_nanos()).unwrap_or_default();
                                println!("{symbol} price={price} exchange_ms={exchange_ms} received_ns={received_ns}");
                            }
                        }
                        Ok(Message::Close(_)) => break,
                        Ok(_) => {},
                        Err(error) => {
                            eprintln!("Trade stream interrupted: {error}");
                            break;
                        }
                    }
                }
            }
            Ok(Err(error)) => eprintln!("Public trade stream unavailable: {error}"),
            Err(_) => eprintln!("Public trade stream connection timed out"),
        }
        tokio::time::sleep(Duration::from_secs(retry)).await;
        retry = (retry * 2).min(60);
    }
}

#[cfg(test)]
mod tests {
    use super::trade_fields;
    #[test]
    fn accepts_combined_trade() {
        let payload = r#"{"stream":"btcusdt@trade","data":{"e":"trade","s":"BTCUSDT","p":"90000.1","T":1234}}"#;
        assert_eq!(trade_fields(payload), Some(("BTCUSDT".into(), "90000.1".into(), 1234)));
    }
    #[test]
    fn rejects_invalid_and_non_trade() {
        assert!(trade_fields("{}").is_none());
        assert!(trade_fields(r#"{"data":{"e":"depthUpdate","s":"BTCUSDT","p":"1","T":1}}"#).is_none());
        assert!(trade_fields(r#"{"data":{"e":"trade","s":"BTCUSDT","p":"NaN","T":1}}"#).is_none());
        // Unsubscribed / log-injecting symbols and epoch timestamps drop.
        assert!(trade_fields(r#"{"data":{"e":"trade","s":"DOGEUSDT","p":"1","T":1}}"#).is_none());
        assert!(trade_fields("{\"data\":{\"e\":\"trade\",\"s\":\"BTCUSDT\\nforged=1\",\"p\":\"1\",\"T\":1}}").is_none());
        assert!(trade_fields(r#"{"data":{"e":"trade","s":"BTCUSDT","p":"1","T":0}}"#).is_none());
        assert!(trade_fields(r#"{"data":{"e":"trade","s":"BTCUSDT","p":"1e308","T":1}}"#).is_none());
        let big = format!(r#"{{"data":{{"e":"trade","s":"BTCUSDT","p":"1","T":1,"pad":"{}"}}}}"#, "x".repeat(70_000));
        assert!(trade_fields(&big).is_none());
    }
}
