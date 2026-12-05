# P2P application-message decode harness

Status: **process-level scaffolding**. This is not an independent cryptographic
audit, a completed fuzz campaign, or release-gate acceptance. T01 stays Partial.
T06 stays Remaining. Live trading stays disabled.

## What the decoder covers

`osiris_p2p_node::wire_decode` is the shared byte entry point for the frames the
core node already accepts on GossipSub:

| Topic | Screen | What a pass means |
|---|---|---|
| `osiris/e2ee/key-bindings/1` | signature, PeerId binding, low-order X25519 rejection | The application handshake frame is well formed. It is not Noise, and it does not admit the peer. |
| `osiris/e2ee/messages/1` | size and canonical field encoding | Not decryption, not a receipt, not observation admission. |
| `osiris/e2ee/receipts/1` | schema, peer IDs, message id, digest, signature encoding | Not `PendingReceipts::verify` and not a ledger write. |
| `osiris/revocations/1` | JSON shape, registry record cap, non-panicking hex verify against a dummy key | The dummy key is not the operator authority. |
| `osiris/observations/1` | schema, bounds, payload digest, timestamp syntax, optional freshness | Not provider truth and not an order. |

The core node calls the same size-capped decoders before the existing verify,
decrypt, and replay paths. Unknown key-binding fields are rejected
(`deny_unknown_fields` was already on that record). Observation frames still
ignore unknown JSON fields; that is current serde behavior and is locked by a
unit test so a later default-deny change is explicit.

libp2p Noise, Yamux, and the multistream handshake are not reimplemented here.

## Limits that fail closed

- Key bindings above 8192 bytes.
- Envelopes, observations, and revocation frames above 2 MiB (the GossipSub
  transmit cap).
- Receipts above 4096 bytes.
- Revocation snapshots, pages, and v2 pages with more than 16384 records.
  A message that large is rejected whole. It is not partially applied.

## What the tests are

`cargo test --locked --manifest-path services/p2p-node/Cargo.toml --lib wire_decode`
runs in one process. It feeds empty, truncated, non-UTF-8, wrong-typed, unknown,
oversized, and mutated frames into the screens and checks that a real signed
key binding and a real encrypted envelope still pass. It does not open a socket
and it does not prove the absence of bugs outside that corpus.

## Fuzz harness

`services/p2p-node/fuzz` holds five `libFuzzer` bins:

- `decode_key_binding_handshake`
- `decode_encrypted_envelope`
- `decode_delivery_receipt`
- `decode_revocation_sync`
- `decode_observation`

They are not part of `cargo test --manifest-path services/p2p-node/Cargo.toml`.
Building them needs a toolchain that can compile `libfuzzer-sys`. A short run
is a smoke test of the harness, not evidence that the decoder is free of bugs.

```sh
cargo install cargo-fuzz --locked
cargo +nightly fuzz run --manifest-path services/p2p-node/fuzz/Cargo.toml decode_key_binding_handshake -- -max_total_time=30
```

Repeat for each bin. Record the toolchain, the git SHA, the target name, the
runtime, and the artifact path if a crash is found. Do not describe a skipped
or timed-out smoke as a clean campaign.

`scripts/run_p2p_wire_fuzz_smoke.py` prints a JSON status. Without
`--execute` it records that no fuzzer ran. `--execute` runs each target for
the requested number of seconds and exits non-zero when the toolchain cannot
run, when a target crashes, or when no target was actually executed.
`--require-execution` fails if the status says the fuzzer did not run.

## Local smoke, not a campaign

On rustc 1.100.1, `cargo check` of the fuzz package succeeded after `CXX=g++`.
The default clang driver on this machine could not compile libFuzzer
(`cassert` missing under `--target=x86_64-unknown-linux-gnu`), and `rust-lld`
could not find `-lstdc++` until `LIBRARY_PATH` included
`/usr/lib/gcc/x86_64-linux-gnu/13`. Cargo 1.83 cannot compile the edition2024
crates this package pulls in.

After that link workaround, each of the five debug bins was run for about
three seconds (`-max_total_time=2`) and exited 0. libFuzzer reported roughly
2.9–3.3 million executions per target and warned that sanitizer hooks were
missing and that no interesting inputs were found (corpus stayed at one).
Those runs are an uninstrumented crash smoke. They are not coverage-guided,
not a completed campaign, and not evidence that the decoders are free of bugs.
