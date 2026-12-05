# Paper journal convergence

Two paper ledgers each keep a hash-chained audit log. `classify_audit_replay`
compares those chains and does not write either database.

- The same chain, or a remote chain that is already a prefix of the local
  one, is `duplicate`. Nothing is appended.
- A remote chain that continues the local chain is `extension_refused`. The
  extra rows are not applied to cash, positions or orders.
- A fork after a shared prefix is `diverged` / `conflict_refused`. Two chains
  with no shared prefix are `unrelated` / `conflict_refused`.
- A broken hash, a gap in `seq`, or a chain longer than 200,000 rows fails
  closed before a classification is returned.
- `account_consensus_verified` is false. `live_execution` is false.

A shared prefix does not prove the file was copied. The same initialization
can produce the same first row. The exercise script copies one file on one
machine and then forks the copy. Its `measurement_class` is
`single_host_file_copy`.

```bash
python3 scripts/run_paper_convergence_exercise.py --output /tmp/paper-convergence.json
```

The control-plane replicator already refuses a conflicting signed event and
rolls the whole batch back. Replaying the same signed event counts as a
duplicate. That log is not the paper cash balance. Both paths leave
`account_consensus_verified` false.

## BLOCKED (external / human)

Do not mark #397, T18 or T19 accepted from this comparison.

### Independent-node convergence

Unblock only with two hosts that do not share a process, a kernel or a disk.
Each host exports its paper audit chain. Retain the classifier status, both
head hashes, both lengths, the host names and the exact 40-character commit.
A file copy on one machine does not satisfy this item.

### Financial catch-up

Unblock only with a reviewed rule for which cash, positions and orders win,
and an independent-host drill of that rule. This code refuses to append the
other chain. It does not net balances.

### Quorum and fork repair

Unblock only with a reviewed consensus design. Comparing two hash chains does
not repair a fork and does not count votes.

Leave the release inventory at 3 evidenced / 14 partial / 3 remaining until
an evidence review accepts real artifacts. This page does not edit
`docs/release-gate-status.json`.
