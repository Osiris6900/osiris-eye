# Pending direct CI workflow wiring (#725 relay receipts, #734 DR)

The automation GitHub App has no `workflows` permission, so it cannot push
`.github/workflows` changes. Until an owner applies the patch below (via
the GitHub web editor or a local push with workflow scope), both suites
already gate CI transitively:

- `scripts/test_p2p_sustained_relay_receipts.py` (#725) is executed as a
  subprocess by the gating `scripts/test_p2p_core_relay_e2ee.py` step in
  the `ci.yml` rust job; a harness failure fails that step.
- `scripts/test_encrypted_backup_dr.py`, `scripts/run_encrypted_dr_drill.py`
  and `scripts/verify_encrypted_dr_artifacts.py` (#734) are executed by the
  gating `scripts/run_paper_service_dr_exercise.py` step in the `ci.yml`
  python job; any failure fails that step.

Scope honesty: both are same-host regression protection only.
`independent_hosts_verified=false`, no release gate is promoted, and
PAPER-ONLY (`live_trading_authorized=false`) throughout. The independent
two-machine DR drill worksheet
(`docs/external-packets/322-379-dr-drill-worksheet.md`) stays blank until
run on genuinely independent hosts.

## Owner apply checklist

1. Apply the `ci.yml` patch below.
2. Remove the `test_p2p_sustained_relay_receipts.py` and
   `test_encrypted_backup_dr.py` entries from `PENDING_WORKFLOW_WIRING` in
   `scripts/check_ci_test_coverage.py` (the ratchet fails on stale entries
   once the direct steps land, which is the reminder).
3. Remove the transitive subprocess calls
   (`run_sustained_relay_receipts` in `test_p2p_core_relay_e2ee.py`,
   `run_encrypted_dr_checks` in `run_paper_service_dr_exercise.py`) so each
   suite runs exactly once.
4. Confirm CI green on the exact head commit before merging.

## Patch: .github/workflows/ci.yml

```diff
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ python job, after the paper service DR exercise step @@
       - name: Exercise actual paper API process loss and local service recovery
         run: python scripts/run_paper_service_dr_exercise.py --output-dir "${{ runner.temp }}/paper-service-dr"
+      - name: Verify encrypted backup restore guards and local DR drill (single-host only)
+        run: |
+          python scripts/test_encrypted_backup_dr.py
+          python scripts/encrypted_backup.py keygen "${{ runner.temp }}/osiris-backup.key"
+          PYTHONPATH=services/quant-api/src python scripts/run_encrypted_dr_drill.py --output-dir "${{ runner.temp }}/osiris-enc-dr" --key-file "${{ runner.temp }}/osiris-backup.key" --rto-target-s 60 --rpo-target-events 1
+          python scripts/verify_encrypted_dr_artifacts.py "${{ runner.temp }}/osiris-enc-dr" --key-file "${{ runner.temp }}/osiris-backup.key" --require-key
@@ python job, syntax-check step: append the sustained harness @@
-        run: python -m py_compile scripts/test_p2p_cross_host_ssh.py ... scripts/p2p_e2ee_acceptance_evidence.py
+        run: python -m py_compile scripts/test_p2p_cross_host_ssh.py ... scripts/p2p_e2ee_acceptance_evidence.py scripts/test_p2p_sustained_relay_receipts.py
@@ rust job, after the core relay E2EE step @@
       - name: Verify core-node E2EE through Circuit Relay v2
         run: python scripts/test_p2p_core_relay_e2ee.py --evidence "${{ runner.temp }}/core-relay-e2ee.json"
+      - name: Verify sustained relay receipt delivery and relay failure/recovery (same-host only)
+        run: python scripts/test_p2p_sustained_relay_receipts.py --evidence "${{ runner.temp }}/sustained-relay-receipts.json"
+      - name: Retain sustained relay receipts evidence
+        if: always()
+        uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4
+        with:
+          name: sustained-relay-receipts-${{ github.run_id }}-${{ github.run_attempt }}
+          path: ${{ runner.temp }}/sustained-relay-receipts.json
+          if-no-files-found: ignore
+          retention-days: 14
```

## Also pending: issue-close readiness suite

`scripts/test_issue_close_readiness.py` is registered in
`PENDING_WORKFLOW_WIRING` (`scripts/check_ci_test_coverage.py`) and runs in
the `verify_all.py` engineering profile. Owner patch for direct CI gating:
add to the `ci.yml` python job
`python -m unittest discover -s scripts -p 'test_issue_close_readiness.py' -v`
and remove its `PENDING_WORKFLOW_WIRING` entry (ratchet enforces removal).
