# Deployment: Rust verifier digest pinning + REQUIRED=1

Paper-only: `live_trading_authorized=false` always. Pinning a verifier
authorizes no live trading, no broker hostname, and no data licence.

## Why

Every Rust trust-boundary bridge already fails closed *when configured*
(digest-pinned binary, verdict must agree), and each has a
`<PREFIX>_REQUIRED=1` mode that refuses Python-only fallback. But
nothing built the binaries, pinned their digests, or forced
`REQUIRED=1` at deployment time, so a deployment could silently run
Python-only while believing Rust was verifying. This closes that gap.

The single source of truth is `config/rust_verifier_bridges.json`
(11 bridges: paper-signal, attestation, feed-admission, key-custody,
keyless-archive, p1-trust, paper-broker-gateway, receipt-claim,
exact-risk, kill-switch, risk-primitives). The tool refuses a registry that drifts from
the real cargo manifests, `src/bin/*.rs` sources, or the Python bridge
modules' env names.

## Build + pin (deployment host)

```sh
# Paper-broker gateway extra paths (operator-owned; credential file is
# never read by the pinning tool, only its path is carried through):
export OSIRIS_PAPER_BROKER_CREDENTIAL_FILE=/opt/osiris/paper-credential
export OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR=/opt/osiris/gateway-state

python3 scripts/pin_rust_verifiers.py build --out config/rust_verifiers.env
python3 scripts/pin_rust_verifiers.py check --env-file config/rust_verifiers.env
```

`build` runs `cargo build --release --locked` for every registry
binary, then writes `config/rust_verifiers.env` (mode 0600, atomic,
refuses to overwrite without `--force`) containing, per bridge:

```
<PREFIX>_BIN=/abs/path/to/binary
<PREFIX>_SHA256=<sha256 of that exact file>
<PREFIX>_REQUIRED=1
```

Already-built binaries: `pin --bin-dir <dir> --out <env file>`.
Symlinked or non-executable binaries are refused; re-pin after every
rebuild — a rebuilt binary with a stale digest fails the preflight and
every bridge invocation, by design.

`config/rust_verifiers.env.example` is the same shape with placeholder
digests for review; `check` fails closed on it. Never deploy it as-is,
and never commit a real pinned env file (paths are host-specific).

## Preflight (fail closed)

```sh
python3 scripts/pin_rust_verifiers.py check --env-file config/rust_verifiers.env
# or, with the env already exported:
python3 scripts/pin_rust_verifiers.py check
```

Exit 0 only if **every** bridge has `REQUIRED=1`, an existing
executable binary, a SHA-256 matching the pin, and its extra env
present. The JSON report names each failing bridge and reason;
`live_trading_authorized` is always `false`.

## Enforcement at startup

```sh
export OSIRIS_RUST_VERIFIERS_ENV_FILE=$PWD/config/rust_verifiers.env
bash scripts/quickstart.sh            # preflight runs before API/web start
sh scripts/start_network.sh --keyless --dashboard
```

With `OSIRIS_RUST_VERIFIERS_ENV_FILE` set (or
`OSIRIS_DEPLOYMENT_REQUIRE_RUST_VERIFIERS=1` with the env exported),
both entry points source/check the pinning and refuse to start on any
failure. Without either variable, local dev keeps its previous
behaviour and bridge status honestly reports `python_only` /
`not_configured` — never claimed as Rust-verified.

Staging config validation (`scripts/check_staging_config.py`) also
refuses Python-only staging: every bridge must be `REQUIRED=1` with a
pinned binary path and a well-formed SHA-256 present.

For the full operator flow -- bridges plus Ed25519 actor/audit key
generation, public-key pinning, and one fail-closed preflight -- see
docs/OPERATOR_DEPLOYMENT_PREFLIGHT.md
(scripts/operator_deployment_preflight.py provision).

## Honest limits

- Pinning proves the binary on disk is the binary that was pinned; it
  does not prove the build was reproducible or independently reviewed.
- The paper-broker credential file contents are never read here; its
  0600/ownership checks stay inside the Rust gateway.
- External acceptance (independent reviewers, second host, vendor
  licences) is unchanged and never fabricated by this tooling.
