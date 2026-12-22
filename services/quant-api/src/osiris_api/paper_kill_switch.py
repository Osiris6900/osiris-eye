"""One operator paper kill switch, two deliberately distinct readings.

``OSIRIS_PAPER_KILL_SWITCH`` historically gated only the two approval
endpoints (paper-signal and the integration gate), where it is engaged
by default: unset means no approval. The paths that actually move the
paper book -- paper-execution orders/fills, the paper pipeline (via
``execution_context``) and the durable ledger's synthetic fills -- never
consulted it, so an operator who explicitly engaged the switch still
had live paper fills. They were governed only by the persisted account
kill switch.

This module unifies the explicit-engage case without silently changing
the legacy default for execution:

- ``paper_kill_switch_engaged`` (approval reading): engaged unless the
  operator explicitly disengages (``disengaged``/``off``/``false``/``0``).
  Unset, empty or any other value stays engaged. Unchanged semantics.
- ``paper_kill_switch_explicitly_engaged`` (execution reading): True
  when the operator set a non-empty value that is not a disengage word
  (``engaged``, ``on``, ``true``, ``1``, or any unrecognized value --
  garbage fails closed). Unset/empty is False, so execution keeps its
  existing persisted-account-switch default until the operator opts in
  by setting the variable; making unset halt execution too is an
  operator decision that would stop every existing paper deployment
  that never set the variable. The same explicit-engage reading also
  blocks the paper approval helpers that take a caller-supplied
  kill-switch flag (``paper_workflow.evaluate_paper_workflow`` and
  ``paper_execution_gate.authorize_paper_order``, hence the ghost
  router): a caller claiming the switch is off cannot override an
  operator who explicitly engaged it.

Caller-supplied fields can never disengage either reading. Paper-only:
neither reading can authorize live trading.
"""
from __future__ import annotations

import os

ENV = "OSIRIS_PAPER_KILL_SWITCH"
_DISENGAGED = frozenset({"disengaged", "off", "false", "0"})


def _value() -> str:
    return os.getenv(ENV, "").strip().lower()


def paper_kill_switch_engaged() -> bool:
    """Approval reading: engaged unless explicitly disengaged."""
    return _value() not in _DISENGAGED


def paper_kill_switch_explicitly_engaged() -> bool:
    """Execution reading: an explicit non-disengage setting halts fills."""
    value = _value()
    return bool(value) and value not in _DISENGAGED
