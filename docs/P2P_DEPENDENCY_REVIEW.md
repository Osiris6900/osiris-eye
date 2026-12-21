# P2P dependency inventory and verification boundary

This document combines a source and lockfile review with a point-in-time OSV
advisory scan. It is not license clearance, a complete software bill of
materials, reachability proof, or a cryptographic/independent security audit.

## Rust resolution

`services/p2p-node/Cargo.lock` uses lock format 4 and records 447 packages:
the local node plus 446 crates.io packages. Every registry entry has a checksum.
No Git dependencies, alternate registries, or manifest `[patch]` overrides were
found. These facts describe the configured sources; they do not establish that
the dependencies are free of vulnerabilities.

| Component | Locked version |
|---|---|
| libp2p | 0.57.1 |
| libp2p-noise | 0.47.0 |
| libp2p-identity | 0.3.1 |
| libp2p-yamux | 0.48.0 |
| hickory-proto / hickory-resolver | 0.26.3 |
| yamux | 0.14.1 |
| snow | 0.10.2 |
| ed25519-dalek (direct node dependency) | 3.0.0 |
| x25519-dalek (direct node dependency) | 3.0.0 |
| curve25519-dalek | 5.1.0 |
| chacha20poly1305 | 0.10.1 |
| hkdf (direct node dependency) | 0.12.4 |
| sha2 (direct node dependency) | 0.10.9 |
| rusqlite | 0.41.1 |
| libsqlite3-sys | 0.39.1 |

The CI node build and tests use `--locked`, so dependency resolution cannot
silently update this lockfile during those commands. Commit the lockfile with
the implementation. A floating Rust `stable` toolchain and platform/native
build inputs still prevent a claim of byte-for-byte reproducible binaries.
The node package declares `UNLICENSED`; dependency licensing and redistribution
terms require a separate inventory and operator review before distribution.

The lock now resolves snow 0.10.2 and a single curve25519-dalek 5.1.0. The
direct ed25519-dalek and x25519-dalek dependencies moved to the 3.x lines that
require that curve crate. Key bytes, signatures, and Diffie-Hellman outputs
stay on the same primitives. Static X25519 secrets are still 32 OS-random
bytes; x25519-dalek 3 fills them through its getrandom helper because its
`random_from_rng` trait is rand_core 0.10. This is not an independent
cryptographic review. A later primitive change still needs compatibility
vectors and explicit protocol review before rollout.

## Python deployment lock

The supported Python deployment environment is now resolved and hashed in
`services/quant-api/requirements-lock.txt` (schema
`osiris.python-deployment-lock.v1`). It was generated on Python 3.11 — the
supported deployment interpreter — by `scripts/resolve_python_lock.py`
(pip-tools backtracking resolver) from `services/quant-api/pyproject.toml`
with the supported `streams` extra, and contains 24 exactly pinned
distributions, each carrying `--hash=sha256` artifact digests from the package
index. The development ranges in `pyproject.toml` remain the compatibility
declaration; the lock is the deployment evidence. The optional `ibkr` extra is
deliberately outside the supported deployment set.

`scripts/check_python_lock.py` is the offline gate: it fails closed unless
every entry is pinned and hashed, the lock header matches the current
`pyproject.toml` byte hash (staleness), every direct deployment requirement
is present and in range, and every version is valid PEP 440. `pip install
--require-hashes -r services/quant-api/requirements-lock.txt` reproduces the
environment on Python 3.11. `scripts/generate_dependency_sbom.py` now adds one
CycloneDX component per pin in that lock. The optional `ibkr` extra and
development installs from version ranges stay outside that set, so the SBOM
is still not a whole-environment inventory.

## CycloneDX dependency inventory

`scripts/generate_dependency_sbom.py` generates deterministic CycloneDX 1.5 JSON
from the Cargo lock, the npm lock, and the hashed Python deployment lock. The
Cargo and npm portions are three local applications, 451 crates.io libraries
and 132 npm libraries. Each of the 24 deployment pins is an additional library
whose `pkg:pypi` purl, version, license expression, and every `--hash=sha256`
digest come from the lock and `docs/PYTHON_LICENSE_PROVENANCE.json`. Those
digests are copied from the lock; the wheel and sdist bytes are not downloaded
again. Duplicate SBOM references, unsupported Cargo sources, missing
licenses/integrity data, a license record that does not match the lock hash,
and crate checksum mismatches fail closed.

Crates.io exact-version API responses supply crate license metadata and are
checked against the lockfile checksum. The local cache permits later offline
regeneration; delete or refresh that cache when performing a new metadata
review. Generation is deterministic across checkout paths and online/offline
runs with the same inputs and cache.

The three local applications include `osiris-quant-api`. With the deployment
lock present, its resolution property is `hashed-deployment-lock`, and the
version ranges from `pyproject.toml` remain recorded as declarations beside
the pinned components. The optional `ibkr` extra is not in the lock, so those
pins are not a whole-environment inventory.

This inventory is not a license-compatibility or redistribution decision,
provenance attestation, reproducible-build proof, or independent security
assessment. Exact-version license metadata still requires operator review
against the actual distributed artifacts.

## OSV advisory evidence

`scripts/scan_dependency_advisories.py` queries OSV for every exact registry
package in the Cargo and npm lockfiles and writes
`docs/P2P_DEPENDENCY_ADVISORIES.json`. The checked-in report records the source
commit, input SHA-256 hashes, query timestamp, package counts, matched advisory
IDs, aliases and selected OSV record fields. Its offline validation fails when
the report's source identity, timestamp, input hashes, package coverage, finding
IDs/classifications or derived summary counts are stale or internally
inconsistent. The checks derive expected counts from the current lock inputs;
they do not require a fixed number of advisories after remediation.

The retained report is `docs/P2P_DEPENDENCY_ADVISORIES.json`, queried at
`2026-12-21T20:09:07Z` with source commit
`a0dc3750509d6b99e0d60459e4a048b22d81adcc` (#348 round-5). That commit
contains every hashed input: **all four** Cargo locks (including
`services/p2p-node/fuzz/Cargo.lock`, which the previous fixed lock list
silently excluded — 52 unscanned packages), the npm lock,
`services/quant-api/pyproject.toml`, and
`services/quant-api/requirements-lock.txt`. The query covered 661 packages
(498 crates.io, 139 npm, 24 PyPI) and returned 0 vulnerability groups and
0 maintenance-only groups; `--fail-on-vulnerability` exited 0, after fixing
parse5 7.3.0 → 8.1.1 (GHSA-wp8c-jm64-5g84) found by this scan. Python
deployment coverage is `scanned`, not `unresolved`. The previous retained
report (609 packages, source
`0f12958c62f0b7fbbc08becad5d383cb21804222`) was squash-merged as #561, so
its source commit is not an ancestor of `main`; the checker now fails
closed unless the source commit is present in repository history.

The previous retained report recorded source commit
`c6649a79c8d20a13332b11d112b1f243ca38bf95`. That commit is not an ancestor of
`main`; it exists only on the unmerged `cursor/serde-json-audit-fb71` branch
(its lock contents reached `main` through other PRs), so a fresh or shallow
clone without that branch could not run the offline `--check` verification
(`git show <source>:<input>` failed). The checker now fails closed with an
explicit "source commit is not present in this checkout" message in that
case, and the regenerated report's source commit is an ancestor of the
`r2/rust-advisories` branch, reachable from `main` once merged. Regenerating
also surfaced a then-new finding, `vite` 8.3.6
(GHSA-p4f5-76q4-ffq7 / CVE-2026-140097, published 2026-12-16, after the
previous 2026-12-12 scan); `vite` was bumped to the fixed 8.3.7 before the
retained scan above.

No package is currently classified maintenance-only:
`config/osv_maintenance_only.json` is empty, so any future OSV match —
including a reintroduced `paste` — defaults to the vulnerability
classification and fails `--fail-on-vulnerability`. Unknown or unclassified
records are not suppressed.

The libp2p 0.57.1 remediation is already on `main` via PR #173
(`974de9ce04585e1d38824136514325f231b2bdaf`). At baseline
`5176eae8843a1e5144ac903f37843fe9bb46cdd9`, `services/p2p-node/Cargo.lock`
resolves hickory-proto, hickory-resolver, and hickory-net 0.26.3 and a single
yamux 0.14.1 through libp2p-yamux 0.48.0. Those versions are unchanged.
The retained OSV report above is the advisory evidence for the current lock.

`cargo metadata --manifest-path services/p2p-node/Cargo.toml --locked
--format-version 1` records the enabled libp2p features `autonat`, `dcutr`,
`gossipsub`, `identify`, `kad`, `macros`, `mdns`, `noise`, `relay`, `tcp`,
`tokio`, `upnp`, and `yamux`. `cargo tree --locked` shows hickory-proto 0.26.3
required by libp2p-mdns 0.49.0 and yamux 0.14.1 required by libp2p-yamux 0.48.0.
OSIRIS call sites pass `yamux::Config::default()`. The `dns` feature is absent
from that feature list. Cargo still locks the optional libp2p-dns 0.45.0 /
hickory-resolver 0.26.3 edge, and libp2p-quic / libp2p-metrics, because the
lock records optional dependencies as well as enabled ones. Those locked
copies are already on the patched Hickory line. They were left in the lock.

`libsqlite3-sys` 0.30.1, required by `rusqlite` 0.32.1 with the `bundled`
feature, matched `RUSTSEC-2026-0459` (`CVE-2026-119375`, `GHSA-72w2-rjgg-q729`).
The OSV range introduces the issue in 0.6.0 and records the fix in 0.39.0,
which bundles SQLite 3.54.0. `libsqlite3-sys` 0.39.1 bundles SQLite 3.54.1 and
is published with `rusqlite` 0.41. This lock resolves `rusqlite` 0.41.1 and
`libsqlite3-sys` 0.39.1. An OSV query on 2026-11-09 returned no vulnerability
for either version. The node enables `bundled`, not `bundled-sqlcipher`. No
older `libsqlite3-sys` copy remains in the lock.

`paste` 1.0.15 (RUSTSEC-2024-0436, unmaintained; the advisory covers every
paste release and names no fixed version) was on an enabled Linux path:
`cargo tree --locked` showed the proc-macro required by netlink-packet-core
0.8.2, required by if-watch 3.2.2, required by both libp2p-tcp 0.45.0 and
libp2p-mdns 0.49.0. Rechecked on 2026-12-21: crates.io still lists paste
1.0.15, if-watch 3.2.2, and libp2p 0.57.1 as the newest releases;
netlink-packet-core 0.9.0/1.0.0 drop paste by removing the `buffer!` macros
(breaking) and do not satisfy if-watch's `netlink-packet-core ^0.8.1`
requirement, and libp2p-tcp/libp2p-mdns depend on if-watch unconditionally.
No semver-compatible bump removes paste, so upstream netlink-packet-core
0.8.2 is vendored at `services/p2p-node/vendor/netlink-packet-core/` (MIT,
crates.io checksum
`b897d7bd4f0af82e68d40d0344cf37e97f9c97ddf74a098de3e4da05e96ca395`) with
exactly two source-line changes replacing `paste` with the maintained
`pastey` 0.2.3 fork (as upstream 0.8.0 did), applied via `[patch.crates-io]`
in the p2p-node and fuzz manifests. `paste` no longer appears in either
lockfile. Because the patched crate is path-sourced it has no registry
checksum in the lock: the OSV scan covers `pastey` but not the vendored
copy, and the SBOM marks it `osiris:cargo-source = path (not crates.io
registry)` rather than presenting it as a registry component. Provenance
and the removal condition (an if-watch/libp2p stack on netlink-packet-core
0.9+) are recorded in `services/p2p-node/vendor/netlink-packet-core/VENDOR.md`.
This disposition still needs independent review; it does not accept T01.

`scripts/check_p2p_known_vulnerable_locks.py` rejects any locked
hickory-proto below 0.26.1, hickory-resolver below 0.26.2, hickory-net below
0.26.1, yamux below 0.13.10, or libsqlite3-sys below 0.39.0, including when a
patched copy is locked beside an older one. Pre-releases, build metadata,
leading zeros, and other non-stable version strings for those crates are
rejected rather than treated as meeting the fix line. paste at any version
is now blocked outright (it was eliminated from the lock; see above), so a
lock refresh cannot silently reintroduce RUSTSEC-2024-0436.
Dependency-security CI runs the gate on every pull request. The gate is
regression protection for versions already on main. It is not a new upgrade
and it does not clear license, provenance, or a universal vulnerability claim.

A historical local resolved-environment pip-audit scan is retained in
[PYTHON_DEPENDENCY_AUDIT.json](PYTHON_DEPENDENCY_AUDIT.json): no known
advisories after upgrading cryptography, pytest and pip. It covered a
development environment rather than the supported deployment lock and is
superseded as advisory evidence by the combined OSV report above, which now
queries the exact locked PyPI pins. OSV matching is point-in-time advisory
evidence, not proof of exploitation, a universal vulnerability-free result,
or an independent audit.

## Python license and artifact provenance

`scripts/check_license_provenance.py` gates license/redistribution metadata
and artifact provenance for the Python lock, offline by default. Evidence
lives in `docs/PYTHON_LICENSE_PROVENANCE.json` (schema
`osiris.python-license-provenance.v1`): per distribution, the PyPI JSON API
license expression, legacy field and license classifiers, refreshed
`2026-11-08T16:20:14Z` at source commit
`58290743079880aa6c32d871e0d823851501becc`, which contains the hashed lock.
The policy in `config/license_policy.json` allows permissive expressions
(MIT, MIT-0, Apache-2.0, BSD-2/3-Clause, 0BSD, ISC, Zlib, CC0-1.0, PSF-2.0,
Python-2.0, MPL-2.0); `OR` expressions pass when any branch is allowed, `AND`
expressions (bundled subcomponents, e.g. numpy's
`BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0`) require every branch.
All 24 locked distributions pass with zero policy overrides. Copyleft and
proprietary expressions are recognized explicitly so they are denied by name
rather than as "unknown".

Artifact provenance for Python is the lock itself: every distribution is
pinned to an exact version with `--hash=sha256` digests recorded from the
package index at resolution time, and installation with `--require-hashes`
fails on any artifact substitution. The gate fails closed on missing
evidence, version mismatch, stale evidence (lock byte hash), disallowed or
unusable expressions, and evidence records absent from the lock. License
metadata is maintainer-declared, not a source-text audit or legal advice.

## CI action pinning ratchet

The 59 remote `uses` references across eight workflows are now pinned to full
commit SHAs resolved through GitHub on 2026-11-07. The ratchet baseline is empty,
so new mutable references fail closed. Reviewed reference resolution:

| Previous reference | Resolved commit |
|---|---|
| `actions/checkout@v4` | `11d5960a326750d5838078e36cf38b85af677262` |
| `actions/download-artifact@v4` | `d3f86a106a0bac45b974a628896c90dbdf5c8093` |
| `actions/setup-node@v4` | `49933ea5288caeca8642d1e84afbd3f7d6820020` |
| `actions/setup-python@v5` | `a26af69be951a213d495a4c3e4e4022e16d87065` |
| `actions/upload-artifact@v4` | `ea165f8d65b6e75b540449e92b4886f43607fa02` |
| `dtolnay/rust-toolchain@stable` | `b725eda525362e7cf34af9a7243cac1e3f01a7ec` |
| `tailscale/github-action@v3` | `6cae46e2d796f265265cfcf628b72a32b4d7cade` |

The offline checker validates workflow YAML, embedded shell syntax and immutable
references. Pinning prevents a moved tag from silently changing the selected
action; it does not audit action source, attest release artifacts or replace an
independent security review. Workflow permission is required to publish these
changes; local validation alone does not establish deployment.

## Reproduce and remaining checks

```bash
cargo metadata --manifest-path services/p2p-node/Cargo.toml --locked --offline --no-deps --format-version 1
cargo test --manifest-path services/p2p-node/Cargo.toml --locked --all-targets
cargo build --manifest-path services/p2p-node/Cargo.toml --locked --release
python -m pip check
python -m pip freeze
python scripts/check_p2p_workflows.py
python scripts/test_check_p2p_workflows.py
python scripts/test_generate_dependency_sbom.py
python scripts/generate_dependency_sbom.py --output /tmp/osiris-eye-sbom.json
python scripts/generate_dependency_sbom.py --offline --output /tmp/osiris-eye-sbom-offline.json
cmp /tmp/osiris-eye-sbom.json /tmp/osiris-eye-sbom-offline.json
python scripts/check_p2p_known_vulnerable_locks.py services/p2p-node/Cargo.lock
python scripts/test_check_p2p_known_vulnerable_locks.py
python scripts/test_scan_dependency_advisories.py
python scripts/scan_dependency_advisories.py \
  --source-commit <full-sha-of-commit-containing-the-lock-inputs> \
  --output docs/P2P_DEPENDENCY_ADVISORIES.json
python3.11 -m venv /tmp/lockenv && /tmp/lockenv/bin/pip install pip-tools
/tmp/lockenv/bin/python scripts/resolve_python_lock.py
python scripts/check_python_lock.py
python scripts/test_check_python_lock.py
python scripts/check_license_provenance.py
python scripts/check_license_provenance.py --refresh --source-commit <full-sha>
python scripts/test_check_license_provenance.py
```

`cargo test --locked --manifest-path services/p2p-node/Cargo.toml --all-targets`
on Rust 1.99.1 (the stable toolchain CI selects through
`dtolnay/rust-toolchain`) exited 0: 210 tests passed and 0 failed. Those
same-host results do not establish independent-host, cross-network,
hostile-load, production-capacity, external-audit, or exploitability evidence.

Before a public release, refresh the combined advisory report, remediate its
current findings, triage reachability, re-resolve and re-scan the Python lock
after any `pyproject.toml` change, regenerate the SBOM so its Python pins match
the lock, and record toolchain and artifact hashes. Complete the actual third-party CI action
SHA/digest pinning and trust review before release; the ratchet alone does not
clear that gate. `--fail-on-vulnerability` returns exit status 2 after writing a
report when any vulnerability group remains, so it can gate a remediated tree.
The checked-in evidence does not support a “zero known vulnerabilities” claim.
