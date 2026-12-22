# Key custody

Paper-only system. No live execution is enabled by anything in this document.

## Policy

1. **Node private keys live only in the Rust node** (`services/p2p-node`):
   the libp2p identity key (`OSIRIS_NODE_KEY`), the X25519 transport key
   (`OSIRIS_TRANSPORT_KEY`), and the relay identity keys
   (`OSIRIS_RELAY_NODE_KEY`, `OSIRIS_RELAY_CLIENT_KEY`). Python may pass
   these *paths* to the Rust binary; Python never opens, reads, or writes
   those files.
2. **Rust key files are `0600` from creation and broad permissions are
   refused on load.** That hardening is PR #572 (`identity_file.rs`:
   `create_new` with mode `0600` on Unix, pre-planted symlinks fail, and a
   pre-existing group/other-accessible key file is refused with a
   `chmod 600` remedy). This branch verifies that work; it does not
   duplicate it. Note the base tree still chmods after writing in
   `main.rs`/`relay.rs`/`relay-client.rs` — the race-free creation and the
   load-time refusal arrive with #572, so do not deploy key custody claims
   from this branch alone.
3. **Python secrets are environment-only.** Python never reads or writes a
   private key file. Legacy file configuration is refused fail-closed
   rather than silently ignored, because ignoring it could start the
   process unsigned or with a different key than the operator configured:
   - `OSIRIS_AUDIT_SIGNING_KEY_FILE` set → signing key load returns
     `key_file_refused`; checkpoints/bundles are not signed and
     verification stays `unverifiable`. Use `OSIRIS_AUDIT_SIGNING_KEY`
     (PKCS8 PEM text or standard-base64 32-byte Ed25519 seed).
   - `OSIRIS_KEY_RING_FILE` set, a `file:` key-ring source, `--from-ring`,
     or `--output` → `key_file_refused`. Use `OSIRIS_KEY_RING` (the JSON
     ring document) or the legacy `OSIRIS_CONTROL_MASTER_KEY` trio.
   - `keys --action init|rotate` → `key_provisioning_external`. Generating
     material in Python would require handing it back through a file,
     stdout, or a response. Provision and rotate in the operator's secret
     manager, inject the ring via the environment, then run
     `keys --action reencrypt` / `validate` here.
   - Public keys are not private custody: `OSIRIS_AUDIT_VERIFYING_KEY_FILE`
     (public verifying key) remains a file, symlinks refused.
4. **Secrets are redacted from everything that leaves the process.**
   `osiris_api.secret_redaction` is the single implementation:
   - Log records (root, uvicorn, fastapi, and control-plane loggers,
     including exception tracebacks) scrub configured environment secret
     values, key-ring material, bearer/session credentials, inline
     `key=value` secrets, URL userinfo passwords, PEM private-key blocks,
     and known token prefixes.
   - HTTP error details are redacted; unhandled exceptions return the
     stable code `internal_error`, never exception text.
   - Response payloads in admin/control-plane routes keep the existing
     `scan_payload` defence-in-depth check; `redact_obj` masks
     secret-keyed fields at any depth for other callers.
   - Written artifacts refuse secret material: audit anchors are not
     written if they contain a configured secret or a private-key block
     (`anchor_refused_key_material`).
   Redaction is defence in depth, not a licence to log credentials: a
   secret that is neither configured nor credential-shaped cannot be
   recognised.
5. **No Python node private-key custody.**
   `p2p_identity.generate_node_identity` / `sign_enrollment_challenge` and
   the `p2p_e2ee` encrypt/decrypt/transport helpers are fail-closed stubs:
   node identities, signing, and E2EE are performed by Rust p2p-node only.
   Python keeps public-key enrollment verification, envelope screening,
   and replay guards. No API route generates, accepts, stores, or
   returns a node private key; the registry stores public keys only.
   (Test-only client fixtures under `services/quant-api/tests/` model a
   peer client and are never imported by production code.)
6. **Disposable fixtures** (`scripts/browser_platform20_fixture.py`)
   generate a fresh ephemeral TLS key per run, never read one back, and
   write key/token files `0600` from creation (temp file + atomic
   replace) inside a `0700` directory.

## Operator migration

```bash
# Audit signing (was OSIRIS_AUDIT_SIGNING_KEY_FILE=/path/key.pem):
export OSIRIS_AUDIT_SIGNING_KEY=<base64-32-byte-seed-or-PEM-text>
unset OSIRIS_AUDIT_SIGNING_KEY_FILE

# Key ring (was OSIRIS_KEY_RING_FILE=/path/ring.json):
export OSIRIS_KEY_RING=<ring-json-document-from-your-secret-manager>
unset OSIRIS_KEY_RING_FILE
python -m osiris_api.control_plane.cli keys --action validate
```

Inject these through the deployment's secret manager / service environment,
never on a command line, in chat, or in a committed file. Environment
values are visible to same-uid processes via `/proc/<pid>/environ` on
Linux; that is the accepted trade-off of the env-only rule, and it is why
the Rust node keys — the long-lived network identity — stay in `0600`
files owned by the Rust process instead.

## Residual gaps

- Rust `0600`-from-creation + load refusal depends on PR #572 merging;
  this branch deliberately does not duplicate it.
- Python still holds audit-signing and control-plane key material in
  memory (env-injected). Moving signing into the Rust node or an HSM/KMS
  is future work; `ExternalKmsAdapter` remains disabled fail-closed.
- Redaction cannot catch a secret that is neither configured in the
  environment nor credential-shaped.
