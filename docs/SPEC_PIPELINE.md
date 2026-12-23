# Spec Pipeline (Ghost → Oracle + WebWeaver → DivineArbiter → ShadowNetwork)

Paper-only integrated data flow in `services/p2p-node`, wiring the formerly
standalone spirit modules together. Standalone binaries
(`ghost_sniffer`, `oracle_engine`, `web_weaver`, `divine_arbiter`,
`shadow_network`, `poltergeist`, `seraphim`, `void_walker`) keep working
unchanged; the pipeline is additional library wiring.

## Data flow

```
Ghost (public Binance trades) ─┐
WorldWeaver (SYNTHETIC sim) ───┴─ mpsc ─ fan-out ─┬─ Oracle (cross-venue gap)
                                                  └─ WebWeaver (liquidity vanish)
                                                        │ mpsc signals
                                                  DivineArbiter (agree ⇒ Critical,
                                                        strong Oracle ⇒ Warning, cooldown)
                                                        │ broadcast alerts
                                                  ShadowNetwork subscribers (advisory)
```

- Shared types: `src/spec_events.rs` (`MarketEvent`, `Signal`, `Alert`).
  Invariant on every event/alert: `paper_only=true`,
  `live_trading_authorized=false`; synthetic data is labelled
  `synthetic=true` and only WorldWeaver may originate it. Invalid or
  live-claiming events are dropped at ingress (fail closed).
- Pipeline: `src/spec_pipeline.rs::spawn_pipeline` spawns each stage with
  `tokio::spawn` over bounded mpsc channels; alerts fan out on a bounded
  broadcast channel (lagging subscribers drop, never block the pipeline).
  ShadowNetwork here is in-process advisory broadcast — it does not place
  orders. Publishing those advisories to the libp2p gossip mesh is a
  separate opt-in (below), off by default.
- WorldWeaver: `src/world_weaver.rs` + `world_weaver` binary.
  Deterministic seeded reality simulation (`trend|shock|liquidity_drought`)
  for paper testing. Output is synthetic, never real market data.
- Poltergeist header hygiene: `src/header_hygiene.rs` — redacts
  credential headers, rejects CR/LF injection, caps count/size before
  logging/forwarding. Hygiene only; no identity spoofing/evasion.
- Seraphim monitor: `src/seraphim_monitor.rs` — RSS health/memory monitor;
  ceiling breach or repeatedly unreadable samples fail closed into a
  graceful shutdown preserving logs/state. No destruction of any kind.
  `OSIRIS_SERAPHIM_MAX_RSS_MB` (default 1024).
- VoidWalker: authorized-only — requires `OSIRIS_VOID_WALKER_AUTHORIZED=1`
  plus an explicit `OSIRIS_NODE_TARGETS` list; no CIDR/subnet expansion.
- HTTP client: `ureq` (already present) is retained; `reqwest` was not
  added — no current need justifies the extra dependency weight.

## Enabling in the node (opt-in, default off)

```sh
OSIRIS_SPEC_PIPELINE=1   # public Ghost feed → pipeline → logged alerts
OSIRIS_WORLD_WEAVER=1    # additionally feed labelled synthetic events
OSIRIS_SHADOW_GOSSIP_ADVISORY=1  # additionally gossip advisories (below)
```

## Shadow advisory gossip (opt-in, bounded, paper-only)

With `OSIRIS_SHADOW_GOSSIP_ADVISORY=1` the node subscribes to
`osiris/shadow-advisories/1` and, when the spec pipeline/world weaver is
also enabled, publishes its alerts there (`src/shadow_advisory.rs`).
Both sides must opt in. Bounds: frame ≤ 2048 bytes, exact schema with
unknown fields rejected, `publisher_peer_id` bound to the
gossipsub-authenticated source, 120 s freshness window (replays expire),
publish rate ≤ 30/minute, bounded receiver dedup cache, and the embedded
alert must validate paper-only (`live_trading_authorized=false`,
synthetic labelling, bounded contributors). Forwarding disposition
rejects anything else, so honest nodes never amplify spoofed or
live-claiming advisories. Receivers only log `shadow_advisory_received`;
an advisory is never turned into an order. Detector state
(Oracle/WebWeaver/DivineArbiter) is likewise capped per symbol count.

Alerts are logged as `spec_pipeline_alert ... paper_only=true
live_trading_authorized=false`. Nothing in this pipeline can submit orders.
