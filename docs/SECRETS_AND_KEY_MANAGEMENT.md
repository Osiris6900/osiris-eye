# Secrets and key management

Package 58 adds versioning, rotation, and startup checks to the existing
control-plane secrets module. It does not create a key, place an order, or
enable live trading. `live_trading_authorized` and `LIVE_EXECUTION_ENABLED`
stay false.

No private key belongs in this repository. Python secrets are
environment-only (see `docs/KEY_CUSTODY.md`): Python never reads or writes a
key-ring file. Do not paste key material into chat or pass it as a
command-line argument.

## What is loaded

One interface reads a key ring from the environment only:
`env:OSIRIS_KEY_RING`, the JSON document in that variable. A `file:` source
or `OSIRIS_KEY_RING_FILE` is refused fail-closed (`key_file_refused`).

Each entry has a purpose, an explicit key id, a positive version, and a
status of `active` or `retired`. Setting the ring together with
`OSIRIS_CONTROL_MASTER_KEY` is refused (`ambiguous_key_source`).

Purposes:

| Purpose | Algorithm | Use |
| --- | --- | --- |
| `identity-master` | AES-256-GCM, 32 bytes | Encrypts control-plane secrets, including authenticator seeds |
| `audit-signing` | Ed25519 seed, 32 bytes | Signs evidence. Verification accepts retired versions |
| `api-token` | Opaque text | Active token is the one to issue. Retired tokens still match |
| `broker-credential` | Opaque text | Same read rules as `api-token` |

`api-token` and `broker-credential` are stored and checked by this layer. The
paper API middleware and the broker adapters still read their existing
environment variables, so paper mode does not require this ring.

A single identity master key can still be supplied without a file:

```bash
export OSIRIS_CONTROL_MASTER_KEY_ID=identity-master-1
export OSIRIS_CONTROL_MASTER_KEY_VERSION=1
export OSIRIS_CONTROL_MASTER_KEY=<standard-base64-of-32-random-bytes>
```

The value is not a key id. A strong key without an id and version is refused
with `key_id_required`. This path cannot rotate. Use `OSIRIS_KEY_RING` for that.

## Provision and rotate

Provisioning and rotation happen in the operator's secret manager, not in
this process: generating material here would require handing it back
through a file, stdout, or a response. `keys --action init` and
`keys --action rotate` therefore refuse with `key_provisioning_external`,
and `--from-ring` / `--output` refuse with `key_file_refused`.

Build the ring document in the secret manager (each entry: purpose, key id,
version, status, algorithm, base64 material), inject it, and validate:

```bash
export OSIRIS_KEY_RING=<ring-json-document-from-your-secret-manager>
python -m osiris_api.control_plane.cli keys --action validate
```

`validate` exits 0 when no key source is configured. That is normal for a
paper-only process. It exits 2 when a configured source is invalid. The
error text is a code such as `weak_key` or `key_file_refused`, not the key.

A key that is short, low-entropy, a placeholder (`changeme`, `placeholder`,
`password`, and similar samples), or reused for two purposes is refused.

To rotate the identity master key: add the new version as `active` in the
secret manager, demote the previous active key to `retired`, redeploy with
the updated `OSIRIS_KEY_RING`, then re-encrypt so the database no longer
needs the retired key:

```bash
python -m osiris_api.control_plane.cli keys --action reencrypt \
  --database /var/lib/osiris/control.sqlite3
```

Keep the retired key until `reencrypt` has succeeded. After that, a later
ring may omit it. Omitting it makes older ciphertext undecryptable.
`reencrypt` stops rather than skipping rows when 1000 secrets are stored.
It prints counts and key ids, not plaintext.

Audit signing keys rotate the same way. Signatures name the key id and
version that produced them; verification uses that version, including a
retired one, and new signatures use only the active version. Keep every
retired signing key that still has signatures to verify. The separate
single audit signing key is `OSIRIS_AUDIT_SIGNING_KEY` (env only; see
`docs/AUDIT_EVIDENCE_KEYS.md`).

## Startup and paper mode

`validate_startup_keys` is not called from paper execution. An unset ring, and
a ring the paper path never reads, does not stop paper marks or paper orders.
Control-plane identity reads the ring when an enroll, login, or secret write
needs it, and fails that request when the configured key is invalid.

## What is not enabled

`ExternalKmsAdapter` always raises `external_kms_disabled`. It does not open a
socket. `VaultSecrets` remains an explicit HTTPS client that the caller must
construct. Startup does not contact Vault, a KMS, or any other network
service.

## Committed-secret check

```bash
python scripts/scan_committed_secrets.py
```

The command fails when a tracked file contains a private-key body, a known
token prefix (`ghp_`, `github_pat_`, `AKIA`, Slack `xox*`, `sk_live_`), or a
dotenv filename other than `*.example`. CI runs this command. The report lists
the kind and path and does not print the secret.

## Credential inventory and placeholder boundaries (#374 strike)

`credential_inventory()` in `control_plane/secrets.py` lists every known
credential/P2P-key environment variable (key ring, API/admin/paper-writer
tokens, vendor keys, audit signing key file, P2P node/transport/relay key
files) with its purpose and rotation route. It reports presence,
placeholder, weak-short (<16 chars), missing-file, symlink, and
loose-permission status only — values are never returned and key files are
stat-checked, never read. `fail_closed` is true when any *configured*
entry is a placeholder/weak or a key file is group/world-writable or
world-readable; unconfigured entries are normal in paper/ghost mode. This
is code-side inventory only: it does not attest operator rotation or
host encryption-at-rest, which remain operator evidence.

Placeholder values (`changeme`, `placeholder`, `your-key`, …) now fail
closed at every credential boundary: `resolve_reference` (which also
requires an upper-case env name), the Vault client token and values, the
Alpaca paper broker, vendor adapters, and the connections readiness
check. Key custody stays env-only: `file:` key-ring sources are refused
at any permissions (`key_file_refused`, docs/KEY_CUSTODY.md), and the
inventory flags a configured `OSIRIS_KEY_RING_FILE` as a problem.

Log redaction is installed on root/app loggers and root handlers, so
a configured secret logged by any module — including inside a traceback
or an exception argument — is replaced with `[redacted]`. Handlers
created after the ring loads need `install_log_redaction(...)` called
again after logging is configured. The research-lab `redact()` helper
also strips `token=`/`secret_key=`/cookie shapes, URL userinfo, JWTs,
quoted values with spaces, and `Authorization: Basic/Bearer` credentials;
its `audit()` reports present-but-weak (<16 chars) secrets and fails
closed on them.
