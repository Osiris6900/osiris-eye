# Operator deployment: one-command provisioning + preflight

Paper-only: `live_trading_authorized=false` always. Provisioning
authorizes no live trading, no broker hostname, no data licence, and
no external acceptance — independent cryptographic review (T06),
second-host evidence, and vendor entitlements stay external and are
never fabricated by this tooling.

## Why

Deployment used to be three hand-stitched procedures: build/pin the
11 Rust verifier bridges (`docs/DEPLOYMENT_RUST_VERIFIER_PINNING.md`),
generate Ed25519 actor + audit-checkpoint keys in Rust-custody format
(`docs/KEY_CUSTODY_ED25519.md`, `docs/AUDIT_EVIDENCE_KEYS.md`), and pin
the public keys — with nothing checking the whole set agrees before
startup. `scripts/operator_deployment_preflight.py` is that one
command.

## Provision (one command)

```sh
python3 scripts/operator_deployment_preflight.py provision \
    --state-dir /var/lib/osiris \
    --paper-broker-credential-file /opt/osiris/paper-credential \
    --paper-broker-state-dir /opt/osiris/gateway-state
```

This, in order, failing closed at the first gap:

1. Cargo-builds (`--release --locked`) every bridge in
   `config/rust_verifier_bridges.json` — or pins already-built
   binaries with `--bin-dir <dir>` — and digest-pins each one with
   `<PREFIX>_REQUIRED=1`. Missing paper-broker extra env aborts
   *before* any key material is created.
2. Generates fresh Ed25519 actor and audit-checkpoint seeds as
   `0600` files under `<state-dir>/keys/` (state dir `0700`).
   Existing keys are **never overwritten**: re-running refuses, and
   `--reuse-existing-keys --force` re-pins the same keys after a
   rebuild instead of rotating them silently.
3. Derives both public keys **only** through the digest-pinned Rust
   `key-custody` binary (actor sign+verify round-trip with
   verifier ≠ signer; audit-checkpoint sign probe). Python never
   reads a seed back; seeds are never printed or logged.
4. Writes `<state-dir>/operator_deployment.env` (mode `0600`: bridge
   pins + `OSIRIS_ACTOR_KEY_FILE` / `OSIRIS_ACTOR_PUBLIC_KEY_HEX`,
   `OSIRIS_AUDIT_CHECKPOINT_KEY_FILE` / `..._SIGNER_ID` /
   `..._VERIFYING_KEY_HEX`, `OSIRIS_AUDIT_ACTOR`,
   `OSIRIS_AUDIT_ANCHOR_PATH`), a public
   `deployment-manifest.json` pinning every bridge SHA-256 and both
   public-key SHA-256 digests, and `actor-registry.json` (public
   keys/roles/revocation shape the Rust verifier consumes).
5. Runs the full `verify` preflight below and exits non-zero if
   anything disagrees. A failed probe removes newly generated keys,
   leaving no half-provisioned material.

Options: `--actor <id>` (default `osiris-operator`),
`--role <role>` repeatable (`observation` default; also `license`,
`model_approval`, `risk_approval` — grant least privilege),
`--audit-signer-id <id>` (default `osiris-audit-checkpoint`).
Key rotation is a new state dir (or moved-aside old keys) plus a new
signer id — old checkpoints keep verifying under the old pin.

Then start the stack with the env sourced, e.g.:

```sh
set -a; . /var/lib/osiris/operator_deployment.env; set +a
export OSIRIS_RUST_VERIFIERS_ENV_FILE=/var/lib/osiris/operator_deployment.env
bash scripts/quickstart.sh
```

Never commit the env file or key files (host-specific paths, secret
seeds). The manifest and actor registry contain public data only and
may be copied to a verifier host, which then holds no signing
material.

## Verify (fail-closed preflight)

```sh
python3 scripts/operator_deployment_preflight.py verify \
    --env-file /var/lib/osiris/operator_deployment.env
```

Exit 0 only if **all** hold: env file is a non-symlink `0600` file
with no placeholders; every bridge is `REQUIRED=1` with an existing
executable whose SHA-256 matches its pin (the
`pin_rust_verifiers.py check` contract); the paper-broker credential
file exists as a non-symlink `0600` file (stat only — contents are
never read here) and its state dir exists; the manifest's bridge
pins, actor/audit public keys and their digests, signer id, and
actor registry all agree with the env; both key files are
non-symlink, exactly `0600`, and seed-sized (stat only); actor and
audit keys differ; and live Rust probes (actor sign+verify, audit
sign) return exactly the pinned public keys. The JSON report names
every failure; `live_trading_authorized` is always `false`.

Run it after every rebuild/re-pin, key rotation, or host move, and
in deployment automation before starting services.

## Template

`config/operator_deployment.env.example` (regenerate/print with
`... template`) shows the full env shape with placeholders.
`verify` refuses it, by design — provision real values instead.

## Honest limits

- Pinning proves the binaries/keys on disk are the ones provisioned;
  it does not prove reproducible builds or independent review.
- Seeds are files in Rust custody, not an HSM; host compromise of
  the operator account still compromises signing. Back up the state
  dir encrypted, or accept re-provisioning (new pins) on loss.
- External acceptance (independent reviewers, second host, vendor
  licences) is unchanged and never fabricated by this tooling.
