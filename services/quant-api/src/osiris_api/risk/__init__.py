"""Risk package (spec path): re-exports, fail-closed, paper-only.

Two existing implementations are surfaced here without changing either:

- ``osiris_api.risk_validation`` -- strict input validation
  (:class:`OrderInputValidator`) and the conservative pre-trade gate
  (:class:`RiskEngine`, kill switch on by default, always denies until a
  real portfolio gate is integrated);
- the legacy flat module ``osiris_api/risk.py`` -- simulation risk checks
  (:class:`RiskLimits`, :func:`check_order`, :func:`check_execution`,
  :func:`pretrade_gate`, paper clock gate).

Note: a package directory shadows a same-named module in Python's import
system, so this package loads the legacy ``risk.py`` by file path and
re-exports its public names. Existing ``from osiris_api.risk import
RiskLimits`` callers therefore keep working unchanged, with the exact
same objects. Nothing here authorizes live trading.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from ..risk_validation.engine import RiskEngine, RiskResult
from ..risk_validation.input_validator import OrderInputValidator, ValidationError


def _load_legacy_risk_module() -> ModuleType:
    """Load sibling ``risk.py`` (shadowed by this package) by path."""
    legacy_path = Path(__file__).resolve().parent.parent / "risk.py"
    spec = importlib.util.spec_from_file_location(
        "osiris_api._legacy_risk_module", legacy_path)
    if spec is None or spec.loader is None:  # fail closed, never guess
        raise ImportError(f"cannot load legacy risk module: {legacy_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


_legacy = _load_legacy_risk_module()

RiskLimits = _legacy.RiskLimits
bind_paper_clock_gate = _legacy.bind_paper_clock_gate
reset_paper_clock_gate = _legacy.reset_paper_clock_gate
check_order = _legacy.check_order
check_execution = _legacy.check_execution
pretrade_gate = _legacy.pretrade_gate

__all__ = [
    "OrderInputValidator",
    "RiskEngine",
    "RiskLimits",
    "RiskResult",
    "ValidationError",
    "bind_paper_clock_gate",
    "check_execution",
    "check_order",
    "pretrade_gate",
    "reset_paper_clock_gate",
]
