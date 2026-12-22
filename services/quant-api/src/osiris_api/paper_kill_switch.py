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

Rust trust boundary: the same decision is mirrored in the Rust risk
kernel (``crates/risk-kernel/src/kill_switch.rs``, shared vectors in
``tests/kill_switch_conformance.csv``). When the operator configures
the digest-pinned ``kill-switch-eval`` binary (see
:mod:`osiris_api.rust_kill_switch`), every reading here must agree with
Rust or the switch is treated as engaged under both readings;
``OSIRIS_RUST_KILL_SWITCH_REQUIRED=1`` makes a missing binary engaged
too. Unconfigured and not required keeps the legacy Python-only
behaviour exactly.
"""
from __future__ import annotations

import os

from .rust_kill_switch import rust_kill_switch_reading

ENV = "OSIRIS_PAPER_KILL_SWITCH"
_DISENGAGED = frozenset({"disengaged", "off", "false", "0"})


def _python_reading(raw: str | None) -> tuple[bool, bool]:
    value = (raw or "").strip().lower()
    disengaged = value in _DISENGAGED
    return (not disengaged, bool(value) and not disengaged)


def _reading(
    *, persisted: bool = False, caller_kill_claim: object = False,
) -> tuple[bool, bool, bool]:
    """(approval, execution, effective) with Rust agreement enforced.

    Disagreement, a broken configured binary, or a required-but-missing
    binary all read as fully engaged: the boundary fails closed, it
    never silently picks the more permissive side.
    """
    raw = os.getenv(ENV)
    approval, execution = _python_reading(raw)
    effective = bool(
        persisted is True or execution or caller_kill_claim is not False)
    status, verdict = rust_kill_switch_reading(
        raw, persisted=persisted, caller_kill_claim=caller_kill_claim)
    if status == "not_configured":
        return approval, execution, effective
    if status != "ok" or verdict is None:
        return True, True, True
    if (verdict["approval_engaged"] is not approval
            or verdict["execution_engaged"] is not execution
            or verdict["effective_execution_kill"] is not effective):
        return True, True, True
    return approval, execution, effective


def paper_kill_switch_engaged() -> bool:
    """Approval reading: engaged unless explicitly disengaged."""
    return _reading()[0]


def paper_kill_switch_explicitly_engaged() -> bool:
    """Execution reading: an explicit non-disengage setting halts fills."""
    return _reading()[1]


def effective_paper_kill_switch(
    *, persisted: bool, caller_kill_claim: object = False,
) -> bool:
    """Composed execution kill switch for one paper submission/fill.

    The persisted account switch, an explicitly engaged operator
    switch, or a caller claim that is not exactly ``False`` each halt
    execution on their own; a caller can engage but can never
    disengage the other two. Rust-verified when configured, exactly
    like the two readings above.
    """
    return _reading(
        persisted=persisted, caller_kill_claim=caller_kill_claim)[2]
