# Process-local peer trust, reputation, and quarantine

This is the engineering slice for issue #398. It scores authenticated
observations this process has already checked, and it can quarantine a peer
at the same admission gate as the allowlist and the signed revocation list.
It does not measure independent hosts, does not route around peers, and does
not authorize live trading.

## What an observation is

The node records a score change only after one of these local checks:

- a delivery receipt that `pending_receipts.verify` accepted and committed
- a receipt timeout for a message this process actually sent
- a disconnect of an authenticated connection
- a malformed observation or an invalid receipt signature
- a replay rejection
- a key binding this process verified and stored
- a key-binding epoch rollback the verifier already rejected
- an authority-signed revocation the registry accepted

Caller-supplied metric JSON, including `osiris.p2p_network_intelligence.v1`,
is refused. That advisory script remains advisory. A higher key epoch does
not increase score. Receipt credit is +2 per message id and is not a latency
measurement; latency stays in the existing peer-metrics endpoint.

Scores are integers from 0 to 1000 and start at 500. At or below 200 the peer
is quarantined. Quarantine denies admission even when the allowlist contains
the peer. It never grants admission. Revocation and an allowlist miss still
deny the peer when the local score is 1000.

## Quarantine is not a signed ban

| Reason | Sticky | Cleared by |
|---|---|---|
| `score_threshold` | no | decay toward 500, and only after the score is at least 400 and three decay ticks have passed |
| `epoch_rollback` | yes | a later verified higher epoch, which drops the sticky reason but leaves the score at the floor until ordinary recovery |
| `signed_revocation` | yes | not cleared by decay or receipts. The revocation registry remains the ban |
| `operator` | yes | not cleared by decay. There is no gossip message that sets this |

Decay runs once per health tick. With the default health interval that is a
slow return for a score quarantine, not an instant unban. A signed revocation
does not decay.

`OSIRIS_PEER_TRUST_QUARANTINE` is an optional local JSON path. When it is set,
quarantine tombstones are written before they are published in memory, and a
corrupt or empty file prevents startup. Scores are not stored. A restart
reloads quarantines at score 0. When the variable is unset, quarantine is
memory-only and a restart forgets it; the log says `persistence=memory_only`.
An empty value fails startup. The file mode is `0600` on Unix.

At 256 tracked peers, a new peer is not scored and nobody is evicted. This is
not Sybil resistance. The operator allowlist remains the control for who may
be admitted at all.

## Process-level evidence

`services/p2p-node/src/peer_trust.rs` and
`services/p2p-node/tests/peer_trust_policy.rs` run in one process. The policy
test uses real Ed25519 revocation signatures, real key-binding signatures, and
the durable peer-key store. It checks:

- an allowlisted peer can be decrypted before any abuse
- transport-key rotation to a higher epoch does not raise score
- after the key store is reopened, a lower epoch is rejected and quarantines
- the quarantine file survives a reopen and still blocks admission
- a higher epoch clears only the sticky rollback reason
- a forged revocation does not enter the registry
- an accepted signed revocation stays in force across receipt credit and decay
- an unauthenticated metrics snapshot does not move the score

Those tests are not multi-host evidence.

## BLOCKED: multi-host measurement (external/human)

Independent-host admission, revocation, and key rotation are not measured here.
`scripts/p2p_peer_trust_multihost_harness.py` does not open sockets and does
not simulate peers. It writes a blocker until an operator supplies a bundle,
and a well-formed bundle is still not acceptance by this harness.

Unblock requirements:

1. At least two machines with distinct kernel boot ids. Containers that share
   a kernel do not count.
2. The same reviewed commit built on each machine, with the SHA-256 of
   `osiris-p2p-node` recorded. No private keys in the artifact.
3. Each node configured with the same revocation authority public key, an
   explicit allowlist, and `OSIRIS_PEER_TRUST_QUARANTINE` on durable storage.
4. A live allowlisted session, then an authority-signed revocation that
   disconnects that peer and rejects reconnect, then a transport-key epoch
   increase that peers accept and a lower epoch that they reject.
5. Sanitized logs, commit SHA, binary hashes, boot ids, topology, and UTC
   times retained by the operator.
6. An independent reviewer accepts that artifact. This repository's release
   inventory stays 3 evidenced / 14 partial / 3 remaining until that happens.
   Do not tick a release-gate checkbox from this document.

```sh
python scripts/p2p_peer_trust_multihost_harness.py --output /tmp/osiris-peer-trust-blocker.json
python scripts/p2p_peer_trust_evidence.py /tmp/osiris-peer-trust-evidence.json
```

`scripts/p2p_peer_trust_evidence.py` accepts only a process-local evidence
file with `multi_host_measured` false and a BLOCKED multi-host entry. It
exits non-zero if a file claims a multi-host measurement or live trading.
