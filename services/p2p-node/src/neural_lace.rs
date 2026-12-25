//! Market sonification via local audio output (opt-in feature).
//! This is a monitoring aid, not a trading or medical neural interface.
//! PAPER-ONLY: it places no orders and has no trading authority.
//!
//! The pure trade-parsing / oscillator logic below is deliberately NOT
//! gated behind the `audio` feature, so its tests run in a plain
//! `cargo test --bin neural_lace` without cpal/ALSA. Only the device
//! output and feed loop require `audio`.
//!
//! Without `audio` the binary fails closed: it explains how to enable
//! the feature and exits non-zero, so scripts/CI cannot mistake a
//! no-audio build for a running sonifier.

use std::f32::consts::TAU;

/// Exit code for the non-`audio` stub. Must stay non-zero (fail-closed).
#[cfg_attr(feature = "audio", allow(dead_code))]
const NON_AUDIO_EXIT_CODE: u8 = 2;

// Kept ungated for tests; unused in a non-audio, non-test build.
#[cfg_attr(not(feature = "audio"), allow(dead_code))]
#[derive(Default, Clone, Copy)]
struct Pulse {
    price: f32,
    qty: f32,
}

/// Frame cap checked before JSON parsing (unbounded-allocation guard;
/// tungstenite default admits ~64 MiB) and the repo-wide 1e15
/// magnitude convention (paper_signal::MAX_MAGNITUDE), as f32.
// Kept ungated for tests; unused in a non-audio, non-test build.
#[cfg_attr(not(feature = "audio"), allow(dead_code))]
const MAX_FRAME_BYTES: usize = 64 * 1024;
#[cfg_attr(not(feature = "audio"), allow(dead_code))]
const MAX_MAGNITUDE: f32 = 1e15;
#[cfg_attr(not(feature = "audio"), allow(dead_code))]
fn trade(text: &str) -> Option<Pulse> {
    if text.len() > MAX_FRAME_BYTES {
        return None;
    }
    let json: serde_json::Value = serde_json::from_str(text).ok()?;
    if json.get("e")?.as_str()? != "trade" {
        return None;
    }
    let price = json.get("p")?.as_str()?.parse::<f32>().ok()?;
    let qty = json.get("q")?.as_str()?.parse::<f32>().ok()?;
    (price.is_finite() && price > 0.0 && price <= MAX_MAGNITUDE && qty.is_finite()
        && qty >= 0.0 && qty <= MAX_MAGNITUDE)
        .then_some(Pulse { price, qty })
}

/// Reject device configs that would panic (`chunks_mut(0)`) or divide
/// by a zero sample rate. Fail closed before opening the stream.
// Kept ungated for tests; unused in a non-audio, non-test build.
#[cfg_attr(not(feature = "audio"), allow(dead_code))]
fn validate_audio_config(channels: usize, sample_rate_hz: u32) -> Result<(), &'static str> {
    if channels == 0 {
        return Err("audio output device reports zero channels");
    }
    if sample_rate_hz == 0 {
        return Err("audio output device reports zero sample rate");
    }
    Ok(())
}

// Kept ungated for tests; unused in a non-audio, non-test build.
#[cfg_attr(not(feature = "audio"), allow(dead_code))]
fn sample(phase: &mut f32, pulse: Pulse, rate: f32) -> f32 {
    // Fail closed to silence on a degenerate rate or pulse instead of
    // propagating NaN/inf into the output buffer.
    if !rate.is_finite() || rate <= 0.0 || !pulse.price.is_finite() || !pulse.qty.is_finite() {
        return 0.0;
    }
    if !phase.is_finite() {
        *phase = 0.0;
    }
    let freq = (200.0 + (pulse.price / 100_000.0).clamp(0.0, 2.0) * 400.0).clamp(200.0, 1000.0);
    *phase = (*phase + TAU * freq / rate).rem_euclid(TAU);
    (*phase).sin() * (pulse.qty / 10.0).clamp(0.0, 0.03)
}

#[cfg(feature = "audio")]
mod audio {
    use super::{sample, trade, validate_audio_config, Pulse};
    use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
    use futures::StreamExt;
    use std::{
        error::Error,
        sync::{Arc, Mutex},
        time::Duration,
    };
    use osiris_p2p_node::ws_config::bounded_ws_config;
    use tokio_tungstenite::{connect_async_with_config, tungstenite::Message};

    fn start_audio(pulse: Arc<Mutex<Pulse>>) -> Result<cpal::Stream, Box<dyn Error>> {
        let device = cpal::default_host()
            .default_output_device()
            .ok_or("no audio output device")?;
        let supported = device.default_output_config()?;
        let channels = supported.channels() as usize;
        let sample_rate_hz = supported.sample_rate().0;
        validate_audio_config(channels, sample_rate_hz)?;
        let rate = sample_rate_hz as f32;
        let mut phase = 0.0_f32;
        let error = |e| eprintln!("audio output error: {e}");
        let stream = match supported.sample_format() {
            cpal::SampleFormat::F32 => device.build_output_stream(
                &supported.config(),
                move |output: &mut [f32], _| {
                    let p = pulse.lock().map(|guard| *guard).unwrap_or_default();
                    for frame in output.chunks_mut(channels) {
                        let value = sample(&mut phase, p, rate);
                        for out in frame {
                            *out = value;
                        }
                    }
                },
                error,
                None,
            )?,
            other => {
                return Err(
                    format!("unsupported audio sample format {other:?}; F32 required").into(),
                )
            }
        };
        stream.play()?;
        Ok(stream)
    }

    pub async fn run() -> Result<(), Box<dyn Error>> {
        let pulse = Arc::new(Mutex::new(Pulse::default()));
        let _audio_stream = start_audio(pulse.clone())?;
        let mut delay = 2_u64;
        println!("Neural Lace: low-volume market sonification; Ctrl+C to stop");
        loop {
            match tokio::time::timeout(
                Duration::from_secs(15),
                connect_async_with_config(
                    "wss://stream.binance.com:9443/ws/btcusdt@trade",
                    Some(bounded_ws_config()),
                    false,
                ),
            )
            .await
            {
                Ok(Ok((socket, _))) => {
                    delay = 2;
                    let (_, mut reader) = socket.split();
                    loop {
                        tokio::select! {
                            _ = tokio::signal::ctrl_c() => return Ok(()),
                            msg = tokio::time::timeout(Duration::from_secs(30), reader.next()) => {
                                match msg {
                                    Ok(Some(Ok(Message::Text(raw)))) => {
                                        if let Some(value) = trade(&raw) {
                                            if let Ok(mut guard) = pulse.lock() { *guard = value; }
                                        }
                                    }
                                    Ok(Some(Ok(Message::Close(_)))) | Ok(None) | Ok(Some(Err(_))) | Err(_) => break,
                                    Ok(Some(Ok(_))) => {}
                                }
                            }
                        }
                    }
                }
                Ok(Err(e)) => eprintln!("market feed error: {e}"),
                Err(_) => eprintln!("market feed connection timed out"),
            }
            if let Ok(mut guard) = pulse.lock() {
                *guard = Pulse::default();
            }
            tokio::select! {
                _ = tokio::signal::ctrl_c() => return Ok(()),
                _ = tokio::time::sleep(Duration::from_secs(delay)) => {}
            }
            delay = (delay * 2).min(60);
        }
    }
}

#[cfg(feature = "audio")]
#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    audio::run().await
}

#[cfg(not(feature = "audio"))]
fn main() -> std::process::ExitCode {
    eprintln!(
        "neural_lace built without the `audio` feature; refusing to run. \
         Enable it: cargo run --features audio --bin neural_lace"
    );
    std::process::ExitCode::from(NON_AUDIO_EXIT_CODE)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn non_audio_exit_code_is_nonzero() {
        // Fail-closed: a build without `audio` must not exit 0.
        assert_ne!(NON_AUDIO_EXIT_CODE, 0);
    }

    #[test]
    fn trade_validation() {
        assert!(trade(r#"{"e":"trade","p":"95000","q":"0.5"}"#).is_some());
        assert!(trade(r#"{"e":"trade","p":"NaN","q":"0.5"}"#).is_none());
        assert!(trade(r#"{"e":"trade","p":"-1","q":"0.5"}"#).is_none());
        assert!(trade(r#"{"e":"trade","p":"95000","q":"-0.5"}"#).is_none());
        assert!(trade(r#"{"e":"aggTrade","p":"95000","q":"0.5"}"#).is_none());
        assert!(trade("not json").is_none());
        // f32 magnitude cap 1e15: 1e16 is finite f32 but out of range.
        assert!(trade(r#"{"e":"trade","p":"1e16","q":"0.5"}"#).is_none());
        assert!(trade(r#"{"e":"trade","p":"95000","q":"1e16"}"#).is_none());
        let big = format!(r#"{{"e":"trade","p":"95000","q":"0.5","pad":"{}"}}"#, "x".repeat(70_000));
        assert!(trade(&big).is_none());
    }

    #[test]
    fn oscillator_is_nonzero_and_bounded() {
        let mut phase = 0.0;
        let p = Pulse {
            price: 95_000.0,
            qty: 5.0,
        };
        let samples: Vec<_> = (0..200).map(|_| sample(&mut phase, p, 48_000.0)).collect();
        assert!(samples.iter().any(|s| s.abs() > 0.001));
        assert!(samples.iter().all(|s| s.abs() <= 0.03));
    }

    #[test]
    fn zero_channels_or_sample_rate_rejected() {
        assert!(validate_audio_config(0, 48_000).is_err());
        assert!(validate_audio_config(2, 0).is_err());
        assert!(validate_audio_config(0, 0).is_err());
        assert!(validate_audio_config(1, 44_100).is_ok());
        assert!(validate_audio_config(2, 48_000).is_ok());
    }

    #[test]
    fn degenerate_rate_is_silence_not_nan() {
        let p = Pulse {
            price: 95_000.0,
            qty: 5.0,
        };
        for rate in [0.0, -48_000.0, f32::NAN, f32::INFINITY] {
            let mut phase = 0.0;
            assert_eq!(sample(&mut phase, p, rate), 0.0);
        }
    }
}
