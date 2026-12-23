# Sustained same-host soak harness (PAPER-ONLY)

`scripts/run_p2p_soak.py` measures one encrypted workload burst plus one
sink restart and can span SSH-linked hosts. This directory covers the
missing sustained slice on **one host**: repeated probe cycles over minutes
to hours, with leak-trend and latency-drift verdicts and a resumable,
tamper-evident evidence journal.

## Honesty labels (constants, not options)

Every journal record and summary carries:

- `measurement_class=single_host_process_regression`
- `same_host=true`, `independent_host=false`
- `acceptance_satisfied=false`
- `paper_only=true`, `live_trading_authorized=false`

A journal claiming anything stronger is rejected on `--resume` /
`--verify-only`. This harness is **not** independent-host evidence, NAT or
relay evidence, T04/T19 acceptance, production-uptime proof, or a
live-trading authorization. Those still need real separate hosts and
independent review.

## What it checks (fail-closed verdict)

- minimum sample count and probe success ratio (error budget);
- consecutive-failure abort, so a dead target stops the run early;
- probe latency p95 and first-window vs last-window p95 drift;
- least-squares RSS, open-FD, and state-directory disk slopes per hour
  (slow leaks fail even when peaks look fine). A resource that was not
  requested/measured is recorded as an explicit `skipped: not_measured`
  check, never silently counted as measured;
- the journal itself: append-only JSONL, each record hash-chained to the
  previous one, sequence- and monotonic-elapsed-checked on resume.

## Usage

Validate a plan without running anything:

```sh
python3 scripts/soak/sustained_same_host.py --dry-run-plan \
  --duration-seconds 3600 --interval-seconds 10 \
  --journal /tmp/soak/journal.jsonl
```

One-hour same-host run against a loopback health probe, also sampling the
node process and its state directory:

```sh
python3 scripts/soak/sustained_same_host.py \
  --duration-seconds 3600 --interval-seconds 10 \
  --probe-command "python3 scripts/soak/my_loopback_probe.py" \
  --pid <node-pid> --state-dir <node-state-dir> \
  --journal /tmp/soak/journal.jsonl \
  --summary-out /tmp/soak/summary.json
```

The probe is an operator-supplied local argv parsed with `shlex` (never a
shell string); exit code 0 means the target answered. Point it at a small
loopback health check of the paper network.

Resume after the controller itself restarts (chain is re-verified first;
elapsed time continues from the journal):

```sh
python3 scripts/soak/sustained_same_host.py --resume ...same plan flags...
python3 scripts/soak/sustained_same_host.py --verify-only \
  --journal /tmp/soak/journal.jsonl
```

Exit codes: `0` verdict pass (or plan/verify ok), `1` verdict fail,
`2` invalid plan or journal. Plans are bounded (duration ≤ 24 h, sample
count capped) so a typo cannot launch an unbounded run.
