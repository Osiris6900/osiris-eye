# Paper writer failover runbook

The paper book has one lease row in the ledger file. SQLite serializes
writers of that file. The lease rejects a second owner, or the same owner
with a different incarnation, while the previous lease is unexpired. This
page says what the local exercise proves and what is still blocked.

`LIVE_EXECUTION_ENABLED` stays false. Nothing here routes an order to a
broker or an exchange.

## What an operator can run here

From the repository root, on one machine:

```bash
python3 scripts/run_paper_writer_fence_exercise.py --output /tmp/paper-writer-fence.json
```

The report's `measurement_class` is `single_host_process_simulation`. It
records the commit the process could see. That commit is not acceptance
evidence. The exercise is not an independent-host drill.

A passing report shows three local facts:

- A second process with the same `OSIRIS_PAPER_WRITER_TOKEN` and a different
  `OSIRIS_PAPER_WRITER_INCARNATION` cannot commit while the lease is live.
- After the 30 second lease, the next incarnation of that token takes the
  next epoch. The clock in that step is injected. The exercise does not wait
  30 seconds of wall time.
- The previous incarnation then cannot commit. Cash, fills and the epoch stay
  where the new incarnation left them.

Unset tokens still share the owner `shared-file`. Unset incarnations match
each other. Those two choices are what let a restarted process keep writing
one file. They do not tell two hosts apart.

## BLOCKED (external / human)

Do not mark #375, T18 or T19 accepted from the exercise above.

### Independent-host partition and failover

Unblock only with all of the following:

- Two or more hosts that do not share a process, a kernel or a clock.
- One paper database both hosts can open (shared storage with POSIX locks, or
  a file replicated by a mechanism this repository does not provide).
- Distinct `OSIRIS_PAPER_WRITER_TOKEN` values, or one token with a distinct
  `OSIRIS_PAPER_WRITER_INCARNATION` on each host.
- A partition that stops the current writer from renewing, a wait past the
  30 second lease, a committed paper mutation by the surviving host, and a
  later attempt by the original writer that fails with `split_brain_rejected`
  and changes no cash, order, fill, mark or kill switch.
- Retained logs that name the hosts, the start and end times, the exact
  40-character commit, and the command above or its successor. A simulated
  clock and a second process on the same host do not satisfy this item.

### Quorum

Unblock only with a reviewed consensus design and a multi-host drill of that
design. The SQLite lease is not Raft and does not count votes. Shipping
another in-process election will not close this item.

### Copied database that reuses the token

Unblock by comparing the two ledger files after the copy, or by an external
witness that is not stored inside the copied file. This lease cannot see a
second file. Preventing the copy from writing before anyone compares the
files needs that witness (a lock service or a host the copy does not
include). A later comparison harness has to label itself as a single-host
file copy unless the files came from independent hosts.

### Release inventory

Leave the release inventory at 3 evidenced / 14 partial / 3 remaining until
an evidence review accepts real artifacts. This runbook does not edit
`docs/release-gate-status.json`.
