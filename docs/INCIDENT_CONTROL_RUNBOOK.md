# Incident control runbook

Issues #399 and #378. This is the operator procedure for the process-local
incident latch. It does not close either issue, does not accept a release
gate, and does not authorize live trading.

The control record lives in the control-plane database used by
`IncidentService`. Excessive clock drift, recorded by
`control_plane/clock_ordering.py`, is the automatic open path. The existing
paper-ledger kill switch in `paper_execution.set_kill_switch` is a separate
switch. This control can only request that it be turned on.

## What fail-closed means here

- An absolute clock offset outside the drift bound opens a critical incident,
  latches the operational kill switch, and quarantines that peer.
- `ClockOrderGate.admit` then refuses events for that database even after a
  later sample is inside the bound. The latch holds until an operator resolves
  the incident.
- Resolution requires a fresh within-drift sample. A backward authority clock
  is refused.
- Resolution sets `paper_kill_switch_released` false. It does not call
  `set_kill_switch(False)`. An operator who engaged the paper kill switch
  clears that switch only through the existing paper control, after this
  latch is already clear, and only as a deliberate paper-only action.
- Live trading stays unauthorized. A critical operator incident with no peer
  still latches the kill switch. Naming a peer quarantines that peer.

## Single-process check

This injects clocks in one process. It does not engage the paper ledger and
it is not an operator drill.

```bash
python scripts/incident_control_check.py --output /tmp/incident-self-check.json
python -m pytest -q services/quant-api/tests/test_incident_control.py
```

Exit 0 means the injected case latched, stayed latched after the offset
recovered, and admitted only after resolution. The report `status` stays
`BLOCKED`.

## Operator drill

1. Confirm `OSIRIS_CONTROL_DB` points at the intended control database and
   that live execution is not enabled.
2. Record a clock sample with the existing clock measurement path. Do not
   treat `time_source_authenticated` as true. NTS and PTP are not implemented.
3. If the decision reason is `excessive_clock_drift`, an operator session
   calls `POST /control-plane/incidents/from-clock-drift`. Repeating the call
   returns the open incident instead of opening a second one for that peer.
4. To engage the paper ledger switch, call
   `POST /control-plane/incidents/paper-kill` while the latch is active.
   Confirm the paper snapshot shows `kill_switch_active: true` and
   `live_execution: false`. This call refuses when the latch is not active.
5. Keep new ordered events refused. Quarantined peers stay refused even if
   another peer is not quarantined.
6. After a fresh sample is inside the drift bound, resolve with
   `POST /control-plane/incidents/{incident_id}/resolve` and a short reason.
   Confirm the operational latch is clear. Confirm the paper kill switch is
   still active if step 4 was used.
7. Clear the paper kill switch only by the existing paper control, as its own
   paper-only action. Do not describe that clearance as live-trading
   permission.

Authenticated routes that change incidents require an operator MFA session.
A bearer token is not enough. Status is readable by a viewer and is `Cache-Control: no-store`. It includes
open incidents, the latch, quarantined peers, and the latest drift decision
for each peer. Those decisions still report `time_source_authenticated` false.

## BLOCKED (external/human)

Independent operator acceptance is not produced by the self-check or by a
green CI run. Unblock only when all of the following exist:

- A named operator runs the drill against the real control database and the
  real paper ledger, not an injected clock in one process.
- The retained incident id, the paper kill audit row, and confirmation that
  resolution did not clear the paper kill switch.
- Independent review of that record. This process cannot sign that review.

Release inventory stays 3 evidenced / 14 partial / 3 remaining.
