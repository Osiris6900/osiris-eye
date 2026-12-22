# Host auto-complete — first-run registration + auto evidence collector

PAPER-ONLY (`live_trading_authorized=false`); **acceptance=false always**.
This automates the *paperwork* around a real second-host join; it does not
create, simulate, or substitute for that join, and it does not close
#366/#405. Independent hosts, runbook rows 3–8 in
`docs/external-packets/366-405-second-host-acceptance-runbook.md`, and an
independent reviewer are still required.

## What happens automatically

1. **First run on a host** — `scripts/host_auto_evidence.py` writes a local
   `registration.json` (hostname, hashed host fingerprint, platform,
   timestamp) under the state dir. Nothing is sent anywhere. Later runs
   reuse it; a corrupt registration fails closed instead of silently
   re-registering under a new identity.
2. **A real peer joins** — the daemon hook watches the node log. Only a
   `peer_connected=<peer_id>` line for a peer that is not this node (and,
   when a bootstrap multiaddr is given, exactly that peer) triggers
   collection. No join, a self-connection, or an unrelated peer collects
   nothing (exit 3).
3. **Bundle** — an `osiris.second-host-evidence.v1` `evidence.json` (same
   schema as `scripts/second_host_evidence.sh`) built from observed log
   lines and host facts, plus `registration.json`, `verdict.json`,
   `manifest.json` (SHA-256 per file) and `issue-comment-draft.md`.
   Only `peer_id=` / `listener_ready` / `peer_connected=` lines are copied;
   key-material lines are dropped.
4. **Validation** — the bundle is checked with the existing checkers
   (`check_second_host_evidence.validate_set`,
   `check_second_host_matrix_evidence.evaluate`); their verdicts are stored
   verbatim in `verdict.json`. Loopback / private-LAN / overlay joins keep
   their derived class and never become cross-host evidence.
5. **Issue comment draft** — a local Markdown draft for #366/#405 stating
   `acceptance: false`. It is **never posted automatically**; a human
   reviews the bundle and posts it.

First-join idempotence: the same (own peer, joined peer, git head) triple
collects once (`already_collected` afterwards) unless `--force` is given.

## Run it

```bash
# daemon/hook mode (e.g. alongside the node, systemd, or Termux session)
sh scripts/host_auto_evidence_hook.sh \
  /ip4/<other-host>/tcp/4001/p2p/<PeerId> node.log

# one-shot (wrapper / cron / ExecStartPost)
python3 scripts/host_auto_evidence.py collect --log node.log \
  --bootstrap-peer /ip4/<other-host>/tcp/4001/p2p/<PeerId>
```

The collector probes the local node `/health` (`OSIRIS_HEALTH_URL`, default
`http://127.0.0.1:19090/health`) at collect time; a failed probe is recorded
as `health_ok=0`, never assumed. `--synthetic` /
`OSIRIS_EVIDENCE_SYNTHETIC=1` stamps `synthetic: true` on every artifact
(test fixtures only; synthetic bundles credit no matrix row).

When the real second host joins, the remaining human steps are only:
review the bundle directory, attach `evidence.json` + `manifest.json` with
the draft on #366/#405, and get the independent review. That is the honest
auto-complete boundary — everything after the join is prepared, nothing
about acceptance is pre-decided.
