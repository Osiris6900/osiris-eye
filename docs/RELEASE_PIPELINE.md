# Release pipeline (draft-only, paper-only)

Reproducible bundle + SBOM + provenance attestation for Osiris Eye.
**PAPER-ONLY: `live_trading_authorized=false`.** Nothing in this pipeline
publishes a release, pushes a tag, or promotes any release gate. A human
triggers it, a human reviews the resulting **draft**, and a human decides
whether to publish or delete that draft.

## Pieces

| Piece | What it does |
|---|---|
| `scripts/generate_release_sbom.py` | Offline, stdlib-only CycloneDX 1.5 SBOM from **every** checked-in lockfile (4× `Cargo.lock` incl. `services/p2p-node/fuzz`, `apps/web/package-lock.json`, `services/quant-api/requirements-lock.txt`). Fail-closed on missing/unexpected lockfiles, unpinned or unhashed entries, conflicting checksums. Deterministic (sorted, UUIDv5 serial from lockfile hashes, timestamp only from `SOURCE_DATE_EPOCH`). |
| `scripts/reproducible_release_build.py` | Builds the bundle: deterministic source tarball (tracked files, sorted, `mtime=SOURCE_DATE_EPOCH`, uid/gid 0, normalized modes, gzip `mtime=epoch`), the SBOM, optional compiled artifacts (`cargo build --locked --release`, `npm ci` + web build) under a normalized environment (`SOURCE_DATE_EPOCH`, `TZ=UTC`, `LC_ALL=C`, `ZERO_AR_DATE=1`, `PYTHONHASHSEED=0`, `CARGO_INCREMENTAL=0`, `--remap-path-prefix`), plus `release-manifest.json` + `SHA256SUMS`. `verify` subcommand re-checks every hash and the exact file set, fail-closed. |
| `scripts/check_release_pipeline.py` | Guard: required files/doc stamps always; when the workflow is landed, also dispatch-only trigger, SHA-pinned actions, least-privilege permissions, draft-only, no tag creation. `--require-workflow` makes a missing workflow fail. |
| `.github/workflows/release-pipeline.yml` | Human-triggered (`workflow_dispatch` only) build → attest → draft-release workflow. **Ships as a patch until a human with workflows permission lands it** (the automation GitHub App cannot push `.github/workflows/**`). |

The license-enriched SBOM (`scripts/generate_dependency_sbom.py` +
`verify_dependency_sbom.py`) is unchanged and remains the license source;
the release SBOM deliberately carries **no licenses** and says so in its
`osiris:completeness` property.

## Honest limits

- **Unsigned until a human runs it.** Local bundles are unsigned
  (`"signed": false` in the manifest). Attestation/signature exist only
  after a human dispatches the workflow.
- **SBOM completeness = lockfile-resolved only.** Artifact bytes are not
  re-fetched or re-verified; hashes are copied from the lockfiles.
  Manifests without a lockfile (e.g. `apps/angel-desktop/Cargo.toml`,
  vendored crates) are listed under `osiris:unresolved-manifests`, not
  silently dropped. It is not a vulnerability scan.
- **Reproducibility scope.** Source tarball, SBOM and manifest are
  byte-deterministic for a given commit. Compiled binaries are best-effort
  (locked deps + env normalization); rustc/Node toolchains are **not**
  pinned by these scripts, so bit-for-bit binary reproduction across
  machines is not claimed. The manifest records exact toolchain versions.
- **No gate promotion.** A draft (or even a published) release from this
  pipeline satisfies no release gate by itself and authorizes no live
  trading (`live_trading_authorized=false` is stamped into the SBOM,
  manifest, workflow and release notes).

## Local use (no signing, no publishing)

```bash
python3 scripts/generate_release_sbom.py --out /tmp/release-sbom.cdx.json
python3 scripts/reproducible_release_build.py build \
  --out /tmp/osiris-bundle --compiled none     # or cargo|web|all
python3 scripts/reproducible_release_build.py verify --out /tmp/osiris-bundle
python3 scripts/check_release_pipeline.py      # add --require-workflow once landed
python3 -m unittest discover -s scripts -p 'test_*release*.py' -v
```

Defaults are fail-closed: a dirty tree or missing toolchain aborts.
`--allow-dirty` / `--allow-missing-toolchain` exist for local inspection
and are recorded in the manifest `completeness` list — never use them for
a bundle you intend to attest.

## Human steps: land the workflow (one time)

The workflow cannot be pushed by the automation App (no `workflows`
permission), so it is delivered as `osiris-eye-r5g-release-workflows.patch`:

```bash
git checkout main && git pull
git apply --check osiris-eye-r5g-release-workflows.patch
git apply osiris-eye-r5g-release-workflows.patch
python3 scripts/check_release_pipeline.py --require-workflow
python3 scripts/check_action_pins.py
git add .github/workflows/release-pipeline.yml
git commit -m "ci: draft-only release pipeline (attestation + cosign)"
git push   # your own credentials, with workflows permission
```

Review the patch before applying: every `uses:` is pinned to a full commit
SHA (attest-build-provenance v2.4.0, cosign-installer v3.9.2, plus the
repo's existing checkout/setup/upload/download/rust-toolchain pins).

## Human steps: cut a draft release

1. Merge the pushable scripts/docs PR; land the workflow as above.
2. GitHub → Actions → **Release pipeline (draft only, paper-only)** →
   Run workflow. Enter a version containing `paper`, e.g.
   `v0.1.0-paper.1` (enforced), choose compiled artifacts (`all` default).
3. Jobs: `build` (`contents: read`) → `attest` (`id-token: write` +
   `attestations: write`, this job only: GitHub artifact attestation over
   every artifact in `SHA256SUMS`, then cosign keyless `sign-blob` over
   `SHA256SUMS`) → `release` (`contents: write`, this job only:
   `gh release create --draft`). No tag is created or pushed; GitHub
   creates the tag only if you publish the draft.
4. Review the draft: manifest completeness notes, SBOM, hashes (below).
   Publish it yourself, or delete it. The workflow never publishes.

## Verification commands (consumer side)

```bash
# 1. Hashes
sha256sum --check SHA256SUMS
python3 scripts/reproducible_release_build.py verify --out <bundle-dir>

# 2. GitHub artifact attestation (provenance: repo, workflow, commit)
gh attestation verify <artifact-file> --repo Osiris6900/osiris-eye
#    e.g. gh attestation verify release-manifest.json --repo Osiris6900/osiris-eye

# 3. Cosign keyless signature over SHA256SUMS
cosign verify-blob \
  --bundle SHA256SUMS.cosign.bundle \
  --certificate-identity-regexp 'https://github.com/Osiris6900/osiris-eye/.github/workflows/release-pipeline.yml@.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  SHA256SUMS
```

All three must pass. The attestation proves the artifacts were built by
that workflow in that repo at that commit; the cosign bundle proves
`SHA256SUMS` was signed by the same workflow identity. Neither proves the
code is safe, audited, or approved for live trading.
