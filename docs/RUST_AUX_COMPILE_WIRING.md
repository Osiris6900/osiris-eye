# Rust aux compile wiring: angel-desktop + p2p-node fuzz

The only two Cargo manifests no gating workflow builds are
`apps/angel-desktop/Cargo.toml` (eframe GUI wrapper; bin source
`services/p2p-node/src/angel_desktop.rs`) and
`services/p2p-node/fuzz/Cargo.toml` (6 libFuzzer harnesses for the P2P wire
decoders). Both are registered in
`scripts/check_ci_test_coverage.py` `MANIFEST_ALLOWLIST`, with committed
lockfiles that are inventoried, advisory-scanned and in the SBOM. This
document is the plan to get both compile-checked on every PR, split by who
can apply each half. PAPER-ONLY (`live_trading_authorized=false`)
throughout; compile-checking fuzz harnesses is **not** a fuzz campaign and
promotes no release gate.

## Already wired (non-workflow, in this change)

- `scripts/check_rust_aux_compile_wiring.py` — static, offline validation
  that both manifests, lockfiles, the angel bin path/default feature/eframe
  `glow+x11+wayland` features, all 6 fuzz `[[bin]]` targets, their
  `fuzz_targets/*.rs` files and at least one corpus seed per target are
  present and consistent. It also pins the exact compile commands:
  - `cargo check --locked --manifest-path apps/angel-desktop/Cargo.toml --all-targets`
  - `cargo check --locked --manifest-path services/p2p-node/fuzz/Cargo.toml --bins`
- `--execute angel|fuzz|all` on that script runs the command(s) and fails
  closed (exit 2) when cargo is missing — never a silent skip.
- The static check runs in the `verify_all.py` engineering profile
  (`rust-aux-compile-wiring`), so it needs no GUI libraries, clang or
  nightly toolchain locally. Its tests live in the already-CI-covered
  `scripts/test_check_ci_test_coverage.py` (a new test file would need
  `PENDING_WORKFLOW_WIRING` registration, whose ceiling is shrink-only).
- Both commands were verified green on stable cargo locally on
  2026-12-23 (angel `--all-targets`, fuzz `--bins`; ~1m45s each cold).
  Stable is enough for *compiling* the harnesses; actually running
  libFuzzer still needs cargo-fuzz + nightly and remains a separate,
  unclaimed campaign.

## Owner apply: gating `rust-aux` job in `.github/workflows/ci.yml`

The automation GitHub App has no `workflows` permission, so this half
needs an owner push (GitHub web editor or a local push with workflow
scope). Insert this job into `ci.yml` (e.g. between the `rust` and `web`
jobs). The two `cargo check` lines are literal on purpose: the
`check_ci_test_coverage.py` manifest ratchet scans workflow run lines for
`cargo ... --manifest-path ...`, so once this job lands the two
`MANIFEST_ALLOWLIST` entries become stale and **must be removed in the
same change** — the ratchet failing on them is the reminder. Action pins
reuse the SHAs already in `ci.yml`.

```yaml
  rust-aux:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4
        with:
          persist-credentials: false
      - uses: dtolnay/rust-toolchain@b725eda525362e7cf34af9a7243cac1e3f01a7ec # stable
      - name: Install angel-desktop GUI and fuzz build system libraries
        run: |
          sudo apt-get update
          sudo apt-get install -y --no-install-recommends clang libgl1-mesa-dev libwayland-dev libx11-dev libxkbcommon-dev pkg-config
      - name: Validate aux Rust compile wiring plan
        run: python3 scripts/check_rust_aux_compile_wiring.py
      - name: Compile-check angel-desktop GUI wrapper
        run: cargo check --locked --manifest-path apps/angel-desktop/Cargo.toml --all-targets
      - name: Compile-check P2P wire fuzz harnesses (compile only, not a fuzz campaign)
        run: cargo check --locked --manifest-path services/p2p-node/fuzz/Cargo.toml --bins
```

Owner checklist:

1. Add the `rust-aux` job above to `.github/workflows/ci.yml`.
2. Remove both entries from `MANIFEST_ALLOWLIST` in
   `scripts/check_ci_test_coverage.py` (same change; the coverage ratchet
   in the `python` job fails on the stale entries otherwise) and update
   the `test_real_repository_aux_wiring_is_consistent` expectation in
   `scripts/test_check_ci_test_coverage.py` to an empty allowlist.
3. Confirm CI green on the exact head commit (all four jobs) before
   merging. First run is the real proof the apt package list is complete
   on `ubuntu-latest`; if a build script probes for another `-dev`
   package, add it to the apt line rather than dropping the check.

## Deliberately not claimed

- No fuzz campaign, coverage-guided run or crash-free claim: that needs
  cargo-fuzz + nightly, a time budget and corpus management, and should
  land as its own scheduled (non-gating) workflow if wanted.
- No angel-desktop runtime/display test: `cargo check --all-targets`
  type-checks the bin and its unit test; it does not open a window or
  connect to the public feed.
- No release-gate promotion and no live-trading authorization change.
