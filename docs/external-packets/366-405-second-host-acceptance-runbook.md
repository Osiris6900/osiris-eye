# Second-host P2P acceptance runbook — #366 / #405

> **PARTIAL — OVERLAY ONLY.** One overlay cross-host run is recorded in §2
> row 1 (workflow run #415). No independent-host evidence is claimed here,
> rows 3–8 remain open, and #366/#405 acceptance is **not** complete.
> Existing material first: `docs/P2P_TWO_MACHINE_TEST_RUNBOOK.md` (basic
> two-machine + SSH cross-host test), `docs/P2P_OUTAGE_LOAD_ACCEPTANCE.md`
> (soak semantics and limits), `docs/P2P_CROSS_HOST_E2EE_ACCEPTANCE.md`,
> `docs/evidence/independent-host-soak.schema.json`. This packet adds the
> topology matrix and evidence-bundle manifest those docs lack.
> PAPER-ONLY; synthetic observations only; never share node private keys.

## 0. Host independence declaration (fill before any run)

| Field | Host A (sink) | Host B (publisher) | Host C (extra/relay, if used) |
| --- | --- | --- | --- |
| Administered by (role, not identity) | | | |
| Provider / network / ASN class | | | |
| NAT type (none / full-cone / symmetric / CGNAT) | | | |
| OS + kernel | | | |
| Rust toolchain (`rustc --version`) | | | |
| Commit SHA (40 hex, same on all) | | | |
| Binary SHA-256 (`sha256sum target/release/osiris-p2p-node`) | | | |

Hosts sharing a kernel, hypervisor account, or LAN do **not** count as
independent for #366; say so explicitly if that is all that is available and
record the run as partial.

## 1. Build (every host, same commit)

```bash
git rev-parse HEAD            # must match the table above
cargo build --release --manifest-path services/p2p-node/Cargo.toml
sha256sum services/p2p-node/target/release/osiris-p2p-node
```

Defaults in `services/p2p-node/src/main.rs` (verified at packet writing):
AutoNAT, UPnP, hole-punch and auto-relay default **on**; relay-server
defaults **off**. Record any override you set — a run with different flags
is a different topology row.

## 2. Topology matrix — one row per run, no row may borrow another's evidence

| # | Topology | How to force it | Pass evidence required | Result (blank) |
| --- | --- | --- | --- | --- |
| 1 | Direct, reachable listener | A listens on reachable TCP; B dials `/ip4/<A>/tcp/4001/p2p/<PeerId>` via `OSIRIS_BOOTSTRAP_PEERS` (two-machine runbook §2–4) | Both logs show connection; B's unique envelope received by A with matching SHA-256 | **PARTIAL (overlay only):** cross-host workflow run [#415](https://github.com/Osiris6900/osiris-eye/actions/runs/50856082059) on main `33f07a2` — Host A + Host B GitHub runners joined over a Tailscale overlay, P2P payload exchange passed. Scope limitation: this proves overlay reachability between two CI runners only. It does **not** prove public-internet NAT traversal, relay, or DCUtR, and GitHub runners on one overlay are not independent hosts for #366. Public direct-listener evidence is still outstanding. |
| 2 | SSH-driven cross-host exchange | `python3 scripts/test_p2p_cross_host_ssh.py --ssh-target user@HOST_B --public-ip <A_REACHABLE_IP> --port 4001 --remote-binary <path-on-B>` | Exit 0; unique instrument ID + digest match in A's log | |
| 3 | NAT + relay | B behind NAT with no inbound; relay host runs `OSIRIS_RELAY_SERVER_ENABLED=true` relay binary (`services/p2p-node/src/bin/relay.rs` refuses to start without it); A/B use `OSIRIS_RELAY_ADDRESSES` / auto-relay | Circuit-relay connection in logs; envelope delivered; relay cannot read payload (E2EE on: `OSIRIS_E2EE_ENABLED=1`) | |
| 4 | Hole-punch (DCUtR) | Both behind NAT, relay reservation first, `OSIRIS_HOLE_PUNCH_ENABLED=1` | Log shows direct connection upgrade, or honest failure recorded | |
| 5 | Open mesh (≥3 hosts) | A, B, C pairwise bootstrap; publish from each in turn | Each envelope received by both others; no duplicates accepted twice | |
| 6 | Sustained load | Soak command in §3 at agreed peers/messages/duration | Evidence JSON + summary; loss/latency within pre-agreed thresholds (write thresholds here before running: __________) | |
| 7 | Outage + recovery under traffic | Soak with `--traffic-during-outage`; also kill/restart B mid-run manually once | Delivery/loss counts during outage, recovery time, replay/duplicate rejection after restart | |
| 8 | Revocation / key rotation across hosts | Follow `docs/P2P_KEY_ROTATION_REVOCATION_RUNBOOK.md` between hosts | Revoked peer rejected on the *other* host; rotated key admitted; old key rejected | |

Rows 3–5 are the #366/#405 substance; rows 1–2 alone are the already-known
partial state and must not be reported as acceptance. Rows 3–5 remain open
pending public-NAT / independent-host evidence; the row-1 overlay run above
must not be borrowed for them.

Validate any evidence bundle against this matrix before recording a row
result — the checker fails closed and refuses overlay/loopback/LAN or
single-node evidence for rows 3–8:

```bash
python3 scripts/check_second_host_matrix_evidence.py \
  ./evidence-second-host-<ts>/evidence.json --require-rows 1
# exit 0 only if every required row is credited by the bundle's own fields
```

Validator hardening (network/integration audit, #405/#366): rows 6-7 are
now checked arithmetically (finite in-range soak/outage numbers that
satisfy every recognised recorded threshold, consistent with the bundle
timestamps) instead of trusting `thresholds_met` alone; one peer id or
host fingerprint cannot be renamed into several hosts; a relay must be a
distinct third peer, not an endpoint; mesh deliveries must name exactly
the declared host peers; revocation must name a distinct rotated peer;
placeholder all-same-character digests, future timestamps, duplicate
JSON keys, and any nested `live_trading_authorized` other than `false`
credit nothing. This supplies no evidence: rows 3-8 still require
genuinely independent hosts and independent bundle review, and
`live_trading_authorized=false` (PAPER-ONLY) throughout.

## 3. Sustained soak command (flags verified against `--help` and `p2p-capacity.yml`)

```bash
python3 scripts/run_p2p_soak.py \
  --binary "$PWD/services/p2p-node/target/release/osiris-p2p-node" \
  --remote-binary "<same-commit binary path on host B>" \
  --ssh-target user@HOST_B --host-b-ip <HOST_B_IP> \
  --port 4001 --peers <N> --messages <M> --duration <SECONDS> \
  --evidence ./evidence/sustained-<date>.json
# add --extra-host host-c=user@HOST_C for a third host,
# --traffic-during-outage for row 7, --ssh-option ... as needed.
python3 scripts/summarize_p2p_soak_evidence.py ./evidence/sustained-<date>.json
```

Local smoke (`--local-agents`) is a collector regression only and is
rejected by the real multi-host checker; never present it as acceptance.
`scripts/p2p_two_host_evidence.sh` is a 6-second single-node health capture
with no bootstrap peer — useful as a liveness snapshot, **not** acceptance
evidence for any row above.

## 4. Evidence bundle manifest (one per run; hash actual bytes)

- [ ] This worksheet copy with §0 filled and row result recorded (pass *and* fail runs)
- [ ] `git rev-parse HEAD` output + binary SHA-256 from every host (must match)
- [ ] Sanitized node logs per host (no keys, no operator identity/address beyond role)
- [ ] Soak evidence JSON + summary JSON, each with `sha256sum`
- [ ] Exact commands run, exit codes, UTC start/end, clock-sync method
- [ ] Firewall/NAT configuration summary per host (scope, not credentials)
- [ ] Record mapped to `docs/evidence/independent-host-soak.schema.json`
      (`measurement_class`, distinct host fingerprints, peer count,
      latency, loss, outage recovery, `live_trading_authorized: false`)
- [ ] Independent reviewer of the bundle (not the operator): name/date __________

Validate any `second_host_evidence.sh` bundle pair before filing it:
`python3 scripts/check_second_host_evidence.py host-a/evidence.json host-b/evidence.json`.
It re-derives the topology class from the bootstrap multiaddr (only
100.64.0.0/10 is overlay; RFC1918/link-local are never cross-host),
rejects classification overclaims and mismatched commit/host/peer-id
pairs, and always reports `matrix_rows_satisfied: []` — consistency is
not acceptance. An overlay (Tailscale/CGNAT) pass, including cross-host
workflow run #415, is overlay reachability only, not a matrix row.

Acceptance stays open until rows 3–7 pass on genuinely independent hosts at
one frozen SHA and the bundle is independently reviewed. T04/T19 are not
moved by this worksheet.
