# P2P transport inventory and threat model

Status: **code inventory**. This is not an independent security review, not
release-gate acceptance, and not a change to T01, T04, or T06. Live trading
stays disabled. The process defaults below are what `services/p2p-node/src/main.rs`
and `services/p2p-node/src/bin/relay.rs` do when the named variable is unset.
A unit test locks the core-node constants.

## What the node actually runs

The core node transport is TCP, upgraded with libp2p v1, authenticated with
Noise, and multiplexed with Yamux. GossipSub messages are signed and validated
in strict mode, with a 2 MiB transmit cap and application-level
`validate_messages`: a frame is held until the node reports it structurally
valid and from an admitted source, so honest nodes do not forward garbage,
replays of malformed traffic, or unauthorized publishers. (GossipSub peer
scoring is not configured.) Kademlia uses the private protocol
`/osiris-eye/kad/1.0.0`, not the public IPFS DHT, and only for peer discovery:
its record/provider stores are zero-capacity, so peers cannot fill the node
with DHT records. Identify advertises `/osiris-eye/p2p/1.0.0`. Addresses
learned from identify/DHT/seed discovery that point at this node's loopback
or link-local realm, or that name a different peer, are not stored or dialed;
private LAN addresses remain usable for the laptop mesh.

Connection limits in the core node are fixed in code: 32 pending incoming,
32 pending outgoing, 128 established incoming, 128 established outgoing,
256 established total, and 4 established per peer unless
`OSIRIS_MAX_CONNECTIONS_PER_PEER` is `1`, `2`, or `3`. Idle core connections
close after 90 seconds. There is no runtime switch that lowers the 256 cap.

## Process defaults are not default-deny

Unset means the following. Malformed `0`/`1` flags fail closed (the process
refuses to start). These defaults keep the laptop mesh described in
`docs/P2P_RESILIENCE.md`. They are not a hardened deployment.

| Setting | Unset value | Exposure if left unset |
|---|---|---|
| `OSIRIS_LISTEN_ADDR` | `/ip4/0.0.0.0/tcp/0` | Listens on every IPv4 interface, ephemeral port. |
| `OSIRIS_MDNS_ENABLED` | on | LAN multicast discovery. Any host on the link can learn the node and, in open mode, be dialed. |
| `OSIRIS_UPNP_ENABLED` | on | Asks the local router to map a public port. A hostile or confused LAN can interfere with that mapping. |
| `OSIRIS_HOLE_PUNCH_ENABLED` | on | DCUtR attempts a direct path for relayed peers. |
| `OSIRIS_AUTONAT_ENABLED` | on | Peers probe whether this node is publicly reachable. Set to `0` to stop the behaviour. Unset stays on. |
| `OSIRIS_AUTO_RELAY` | on | May take circuit reservations from connected peers when no relay address is configured. |
| `OSIRIS_RELAY_SERVER` | off | The core node does not serve relay reservations until this is `1`. |
| `OSIRIS_E2EE_ENABLED` | off | Observations on `osiris/observations/1` are plaintext inside the signed GossipSub frame. |
| `OSIRIS_DELIVERY_RECEIPTS` | off | Receipts require E2EE. The node refuses to start if receipts are on and E2EE is off. |
| `OSIRIS_TRUSTED_PEERS` | unset | Open admission. Any authenticated libp2p peer is allowed. Setting the variable to empty fails closed. |
| `OSIRIS_REVOKED_PEERS` | unset | No local denylist until the operator sets one. A configured list that is empty or malformed fails closed. |
| `OSIRIS_REVOCATION_AUTHORITY_PUBLIC_KEY` | unset | Signed revocation sync is disabled. |
| `OSIRIS_RELAY_ADDRESS` / `OSIRIS_RELAY_ADDRESSES` | unset | No static relay. A configured relay that fails the local allowlist/denylist prevents startup. |
| `OSIRIS_BOOTSTRAP_PEERS` | unset | No static bootstrap peers. |
| `OSIRIS_BOOTSTRAP_SEED_URL` | the repository seed URL | HTTPS fetch, no redirects, 64 KiB cap. `off` or `none` disables it. Invalid seed lines are skipped rather than failing startup. Embedded seeds are empty. |
| `OSIRIS_EXTERNAL_ADDRS` | unset | Nothing is advertised as a public address until UPnP or the operator adds one. |

When `OSIRIS_TRUSTED_PEERS` is unset, Kademlia runs in server mode and will
dial discovered peers. When the allowlist is set, Kademlia stays in client
mode and server bootstrap walks are skipped. Revocation overrides the allowlist.

Interval settings (`parse_interval_secs`: peer-cache age, dial-on-start,
reconnect/DHT/revocation/health intervals) fail closed like the `0`/`1`
flags: an unparsable value refuses startup; a parsable value is clamped to
its safe range. Address/URL settings likewise refuse invalid UTF-8 instead
of silently falling back to a default. Private key files (node identity,
transport key, relay identities) are created mode `0600` and an existing
group/other-readable key file refuses startup (`chmod 600` to remedy).

## Two different relay switches

The core node and the standalone relay binary do not share a variable.

- Core node, embedded relay: `OSIRIS_RELAY_SERVER=1` (default off). Limits are
  compiled in: 64 reservations, 2 per peer, 8 circuits, 2 per peer, 30 minute
  reservation, 60 second circuit, 1 MiB per circuit. libp2p-relay 0.22 (locked) compares
  `current > configured` before insertion, so the raw per-peer value stored is
  one below the operator-facing number. The unit test
  `exact_operator_limits_account_for_libp2p_pre_insertion_comparison` locks the
  translation used by the standalone binary. The embedded config uses the same
  translation (`EMBEDDED_RELAY_*_PER_PEER` is 2, so the raw value is 1).
- Standalone `src/bin/relay.rs`: stays down unless
  `OSIRIS_RELAY_SERVER_ENABLED=true` (the string `true`, not `1`). Defaults:
  listen `/ip4/0.0.0.0/tcp/4001`, 64 reservations, 2 per peer, 8 circuits,
  2 per peer, 30 minute reservation, 60 second circuit, 1 MiB. Idle timeout
  120 seconds. The same per-peer translation applies, and a per-peer limit of
  0 fails closed. Connection limits (32 pending incoming, 256 established,
  8 per peer) bound socket/handshake floods, and identify-observed external
  addresses are accepted only as plain IP/TCP endpoints, capped at four
  distinct addresses.

A relay sees connection metadata, timing, and circuit endpoints. It does not
get a path around Noise. With E2EE off it can read observation plaintext that
GossipSub carries. With E2EE on it still sees sizes, timing, and peer ids.

## Operator profile that is default-deny

This profile is **not** applied automatically. It is the setting list for an
operator who wants the node to avoid LAN discovery, router mapping, hole
punching, reachability probes, automatic relay use, and plaintext observations.
It also disables the self-healing mesh in `docs/P2P_RESILIENCE.md`.

```
OSIRIS_E2EE_ENABLED=1
OSIRIS_TRUSTED_PEERS=<comma-separated PeerIds>
OSIRIS_MDNS_ENABLED=0
OSIRIS_UPNP_ENABLED=0
OSIRIS_HOLE_PUNCH_ENABLED=0
OSIRIS_AUTONAT_ENABLED=0
OSIRIS_AUTO_RELAY=0
OSIRIS_RELAY_SERVER=0
OSIRIS_BOOTSTRAP_SEED_URL=off
OSIRIS_LISTEN_ADDR=/ip4/127.0.0.1/tcp/0
```

Add `OSIRIS_BOOTSTRAP_PEERS` or `OSIRIS_RELAY_ADDRESS` only for peers that are
also in `OSIRIS_TRUSTED_PEERS`. Do not set `OSIRIS_RELAY_SERVER_ENABLED` on the
core node; that variable is only the standalone relay's opt-in. Do not publish
a public relay from this profile.

## Boundaries this inventory does not close

- No independent cryptographic review. T06 / #323 / #380 stay blocked until a
  named reviewer, an agreed scope, and a signed report exist.
- Noise, Yamux, and libp2p's own relay limits are upstream behaviour. This
  document records how the node configures them. It does not audit those crates.
- Single-process tests of flag parsing do not show how a hostile network
  answers AutoNAT, UPnP, or DCUtR. Multi-host evidence remains the work of
  #366 and gate T04.
- Plaintext mode remains available because research observations were shipped
  that way. Turning E2EE on by default would change every existing node.
