# DR drill worksheet — #322 / #379 (two-machine)

> **BLANK / NOT RUN.** No recovery, RTO, or RPO is claimed here.
> Existing material first: `docs/operator-evidence-runbook-t18-t19.md`
> (why single-runner and cross-job artifacts are not production DR),
> `docs/PAPER_HA_FAILOVER_RUNBOOK.md` (writer-lease failover boundary),
> `docs/PAPER_SERVICE_RECOVERY_ACCEPTANCE.md`,
> `docs/evidence/deploy-recovery.schema.json`. This packet is the timed,
> fill-in worksheet for a real two-machine drill. PAPER-ONLY, synthetic
> paper state only; never drill against the only copy of real state.

## 0. Drill declaration (fill before starting; thresholds fixed in advance)

- Date (UTC): __________  Drill lead: __________  Independent observer: __________
- Commit SHA (40 hex): ____________________  Host A (primary) class: __________
  Host B (recovery) class: __________  Same provider/LAN? ☐ no ☐ yes (then partial only)
- State in scope: ☐ paper ledger SQLite ☐ node identity/peer keys (custody only,
  never copied into evidence) ☐ config ☐ other: __________
- Backup mechanism + custody (where bytes live, who can read them): __________
- Encryption at rest for backups: __________  Key custody (role): __________
- **RTO target (pre-agreed): ______ min. RPO target (pre-agreed): ______ min /
  ______ events.** Writing targets after measuring invalidates the drill.
- Failure to inject: ☐ kill primary process ☐ power off / disconnect host A
  ☐ corrupt primary DB copy ☐ network partition A↔B ☐ other: __________
- Abort criteria: ____________________

## 1. Baseline local exercise (sanity only — single host, not DR evidence)

```bash
PYTHONPATH=services/quant-api/src python3 scripts/run_paper_dr_exercise.py \
  --output-dir /tmp/osiris-paper-dr
python3 scripts/verify_paper_dr_artifacts.py /tmp/osiris-paper-dr
```

Encrypted variant (AES-256-GCM, measured local RTO/RPO, no plaintext
retained; still single-host sanity only):

```bash
python3 scripts/encrypted_backup.py keygen /tmp/osiris-backup.key
PYTHONPATH=services/quant-api/src python3 scripts/run_encrypted_dr_drill.py \
  --output-dir /tmp/osiris-enc-dr --key-file /tmp/osiris-backup.key \
  --rto-target-s 60 --rpo-target-events 1
python3 scripts/verify_encrypted_dr_artifacts.py /tmp/osiris-enc-dr \
  --key-file /tmp/osiris-backup.key --require-key
```

Restore guards: restoring the same backup twice into one destination
directory, or an older backup after a newer one was restored there, is
refused via an atomic restore-receipt claim
(`.osiris-restore-receipt-<backup_id>.json`, hashes/ids only). The
operator override is `--allow-duplicate-restore` and is recorded in the
receipt. The guard is same-directory/same-host only — it does not fence
a restore into a different directory or host, so the two-machine drill
below must still prove host A rejoin/split-brain behaviour separately.

`--output-dir` is required on the DR exercise scripts (including the encrypted drill) and must be a
fresh directory outside the checkout (a reused directory is refused).
They import `osiris_api`, so run with the quant-api package installed or
`PYTHONPATH` set as above (CI installs it). The ledger exercise now
acknowledges one fill after the backup, so its report measures a local
RTO/RPO with exactly one acknowledged fill missing at restore, then
reapplies that intent once and proves the retry idempotent. Verify a
retained service-level bundle offline with
`python3 scripts/verify_paper_service_dr_artifacts.py <dir> --commit <sha40>`
(slow hosts may set `OSIRIS_DR_SERVICE_START_TIMEOUT_S`, 30–600). A pass
proves the fixture backup/restore path works; it says nothing about
independent-host recovery. `scripts/dr_recovery_evidence.sh` is a
same-directory copy/hash check — likewise not a drill. The
`deploy-recovery-dry-run` workflow validates a plan/example JSON and, on
`scenario=full`, additionally runs the synthetic single-runner ledger
exercise and a cross-job restore of its artifact; neither is production
or independent-host DR, and a green dispatch is not T18.

## 2. Timed drill (record wall-clock UTC for every row; one clock source: __________)

| Step | UTC time | Evidence captured |
| --- | --- | --- |
| Last durable paper event before failure (id + timestamp) | | |
| Backup completed + SHA-256 of backup bytes | | `sha256sum` output |
| Failure injected (what, by whom) | | |
| Failure detected (alert/log line) | | |
| Recovery declared by drill lead | | |
| Backup transferred to host B (bytes, duration) | | |
| Restore completed on B; integrity check result | | |
| Service healthy on B (health endpoint / reconcile clean) | | |
| First new paper order accepted on B (synthetic) | | |
| Host A rejoins; split-brain check (stale writer rejected) | | |

## 3. RTO / RPO computation (show arithmetic, no rounding to target)

- **RTO** = healthy-on-B time − failure-injected time = __________ (target: ______)
- **RPO (time)** = failure time − last durable event recovered on B = __________
- **RPO (events)** = events durable on A before failure − events present on B
  after restore = __________ (list any lost event ids: __________)
- Reconciliation after restore: cash/positions/orders match pre-failure
  snapshot? ☐ yes ☐ no — diff attached: __________
  (cross-check with `scripts/check_paper_cross_runner_restore.py
  --source-dir <dir> --output <file>` where applicable; both flags required)
- Duplicate/replayed orders after recovery: ______ (must be 0 accepted twice)
- `live_trading_authorized` still `false`, no broker contacted: ☐ confirmed

## 4. Result and sign-off (blank until run)

- Result vs pre-agreed targets: ☐ RTO met ☐ RPO met ☐ neither ☐ drill aborted: ______
- Deviations / surprises / negative outcomes (required, even on pass): __________
- Evidence bundle: this worksheet + sanitized logs + backup/restore hashes +
  exact commands/exit codes, hashed with `sha256sum`, retained at: __________
- Mapped to `docs/evidence/deploy-recovery.schema.json` fields where applicable ☐
- Drill lead signature/date: ____________________
- Independent observer signature/date: ____________________

CI regression note: the local encrypted drill, its artifact verifier, and
`scripts/test_encrypted_backup_dr.py` (duplicate/stale restore guards) run
in CI transitively via the gating `run_paper_service_dr_exercise.py` step
in the `ci.yml` python job, so a local-drill regression fails CI. Direct
workflow steps are prepared in `docs/CI_WORKFLOW_WIRING_PENDING.md` for an
owner push (the automation GitHub App cannot push `.github/workflows`).
This is single-host regression protection only — it is not the two-machine
drill above and verifies no independent host.

T18 stays Partial until a drill like this passes on genuinely independent
hosts with accepted backup custody and the bundle is independently reviewed.
