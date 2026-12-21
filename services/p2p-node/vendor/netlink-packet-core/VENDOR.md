# Vendored netlink-packet-core 0.8.2

## Why this exists

`paste` 1.0.15 is flagged by RUSTSEC-2024-0436 (unmaintained; the advisory
covers every `paste` release and names no fixed version). In
`services/p2p-node/Cargo.lock` it was pulled in only through:

```text
paste v1.0.15 (proc-macro)
└── netlink-packet-core v0.8.2
    ├── if-watch v3.2.2
    │   ├── libp2p-mdns v0.49.0
    │   │   └── libp2p v0.57.1
    │   └── libp2p-tcp v0.45.0
    │       └── libp2p v0.57.1 (*)
    ├── netlink-packet-route v0.28.0
    ├── netlink-proto v0.12.2
    └── rtnetlink v0.20.0
```

No semver-compatible upgrade removes it (rechecked against crates.io on
2026-12-21):

- `libp2p` 0.57.1 and `if-watch` 3.2.2 are the newest releases.
- `if-watch` 3.2.2 requires `netlink-packet-core ^0.8.1` (Linux only).
- `netlink-packet-core` 0.8.1 and 0.8.2 depend on `paste ^1`; 0.8.0 used
  `pastey ^0.1.0` but does not satisfy `^0.8.1`.
- `netlink-packet-core` 0.9.0 / 1.0.0 drop `paste` by removing the
  `buffer!` macros (a breaking change) and do not satisfy `^0.8.1`.
- `libp2p-tcp` and `libp2p-mdns` depend on `if-watch` unconditionally, so
  dropping the feature would remove TCP transport / mDNS discovery.

## Provenance

- Upstream: <https://github.com/rust-netlink/netlink-packet-core>, crates.io
  `netlink-packet-core` 0.8.2, checksum
  `b897d7bd4f0af82e68d40d0344cf37e97f9c97ddf74a098de3e4da05e96ca395`
  (also recorded in `docs/CRATE_LICENSE_PROVENANCE.json`).
- License: MIT; see `LICENSE-MIT` in this directory. `CHANGELOG` is the
  upstream changelog, unmodified.
- `src/` is the upstream 0.8.2 source with exactly two line changes:
  - `src/lib.rs`: `pub use paste::paste;` → `pub use pastey::paste;`
    (keeps the `netlink_packet_core::paste!` re-export the exported
    `setter!` macro expands through `$crate::paste!`).
  - `src/parsers.rs`: `use paste::paste;` → `use pastey::paste;`
- `Cargo.toml` is the upstream manifest with `paste = "1"` replaced by
  `pastey = "0.2"` (the maintained fork providing the same `paste!` API;
  upstream 0.8.0 used it), `publish = false` added, and the upstream
  `[dev-dependencies] netlink-packet-route = "0.13.0"` plus `examples/`
  dropped so this copy cannot pull extra crates into any lockfile.
- Applied via `[patch.crates-io]` in `services/p2p-node/Cargo.toml` and
  `services/p2p-node/fuzz/Cargo.toml`. The version remains 0.8.2 so the
  patch satisfies `if-watch`'s `^0.8.1` requirement.

## Evidence boundaries

- Because the patched package is a path dependency, it has no crates.io
  source/checksum in `Cargo.lock`; the OSV advisory scan and the registry
  SBOM component list therefore cover `pastey` (registry) but not this
  vendored copy. The SBOM marks path-sourced Cargo packages with
  `osiris:cargo-source = path (not crates.io registry)` so it is not
  silently presented as a registry crate. Its license/provenance evidence
  is this file, `LICENSE-MIT`, and the retained
  `netlink-packet-core@0.8.2` entry in
  `docs/CRATE_LICENSE_PROVENANCE.json`.
- This removes the RUSTSEC-2024-0436 maintenance finding from the lock. It
  is not an independent audit, does not accept T01, and does not authorize
  live trading (`live_trading_authorized` stays `false`, PAPER-ONLY).

## Removal condition

Delete this directory and both `[patch.crates-io]` entries once an
`if-watch` release on the `netlink-packet-core` 0.9+ line (or another
paste-free stack) is consumed by a `libp2p` release this node can adopt,
then regenerate the lockfiles and advisory evidence.
