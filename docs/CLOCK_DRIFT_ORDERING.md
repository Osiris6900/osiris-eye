# Clock drift and event ordering

Issue #378. This is process-local engineering. It does not close the issue,
does not accept a release gate, and does not authorize live trading.

`services/quant-api/src/osiris_api/control_plane/clock_ordering.py` consumes a
sample shaped like `control_plane.clock.measure_reply` plus `sampled_at`. The
existing SNTP measurement is unchanged: it still does not adjust the operating
system clock and still reports `time_source_authenticated: false`.

## Fail-closed rule

The default absolute offset bound is 250 ms. A sample outside that bound, a
missing sample, a stale sample (age counted from `sampled_at`, not from when
the decision was recorded), an excessive round trip, a sample timestamp
ahead of the authority clock, a sample older than the previous sample, or an
authority clock that moves backward produces no admitted event.
Monotonic per-origin sequence numbers start at 1. Gaps, regressions (including
a duplicate seq behind a rewound cursor), reused event ids, per-origin event
timestamps that move backward, and event timestamps outside the skew bound
(default 1 second) are refused and the cursor does not move. A cursor that
does not match its stored last event is corrupt and fails closed.

`POST /control-plane/clock/measure` records its SNTP measurement in this
gate and returns the sealed decision, so excessive drift can latch the
drift-incident path instead of being measured and discarded. SNTP replies
with a zero reference timestamp or root delay/dispersion over 1 second are
rejected; the source remains unauthenticated. Host clock health with unknown
uncertainty, an unsynchronised stratum/leap state, or an injected/env health
claim whose own offset/uncertainty exceed the bound is degraded fail-closed.
Timestamp provenance with offset or uncertainty over 250 ms is untrusted.

`admit_mesh` preflight refusals admit on no gate, but separate databases are
not atomic: if a clock moves between preflight and admission after some
gates admitted, it raises `clock_mesh_partial_admission:<reason>` and records
refusals on the remaining gates rather than claiming none admitted. Gates in
a mesh must have distinct peer ids as well as distinct databases.

A fresh sample inside the bound can admit later events. That recovery is
automatic for this gate only. It is not an operator incident clearance; incident
latch behavior is a separate control.

Signed replication in `control_plane/replication.py` is a different log. This
gate does not replace it. P2P envelope lifetime checks in the Rust node are
also unchanged.

## What a passing test shows

Unit tests and `scripts/clock_drift_ordering_check.py` inject clocks in one
process. The loopback SNTP test talks to `127.0.0.1` on this machine. Reports
use `evidence_level` `single_host_injected_clock` or
`process_local_injected_or_loopback_sample`. `independent_host_verified` and
`release_gate_accepted` stay false.

```bash
python scripts/clock_drift_ordering_check.py --output /tmp/clock-drift-self-check.json
python -m pytest -q services/quant-api/tests/test_clock_ordering.py
```

Exit 0 on the self-check means the injected within-drift case was admitted and
the excessive-drift case was refused. It does not mean issue #378 is accepted.

An operator file can be scored without being treated as proof:

```bash
python scripts/clock_drift_ordering_check.py --samples path/to/samples.json
```

Scoring `within_bound` requires at least two distinct, non-loopback hosts;
a single-host or loopback bundle fails closed. The file's `evidence_level`
must be `operator_supplied_samples`. A file that
sets `independent_host_verified`, `release_gate_accepted`, or
`live_trading_authorized` to true is rejected. The written report remains
`status: BLOCKED`.

## BLOCKED authenticated time

NTS and PTP are not implemented. `measure_reply` always sets
`time_source_authenticated` to false, and a sample that claims true is
rejected (`unverified_time_authentication_claim`). Unblock requires a reviewed
NTS or PTP client, pinned trust anchors, and an operator-accepted source.
This process cannot commission that review.

## BLOCKED (external/human)

Independent-host drift evidence is not produced here. Unblock #378's
cross-node acceptance only when all of the following exist:

- At least two computers that are not the same machine and not loopback.
- Operator-captured chrony or ntpd output from each host against the agreed source.
- Hostnames, UTC capture time, offset, stratum, and round trip, passed through
  `scripts/clock_drift_ordering_check.py --samples`.
- A named reviewer who accepts that capture. This process cannot sign that
  acceptance, and a green local test is not that acceptance.

Release inventory stays 3 evidenced / 14 partial / 3 remaining.
