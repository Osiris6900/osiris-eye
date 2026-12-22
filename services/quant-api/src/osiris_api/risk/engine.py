"""Spec-path re-export of the fail-closed risk engine.

Canonical implementation: :mod:`osiris_api.risk_validation.engine`
(kill switch active by default; denies until a real portfolio gate is
integrated). This module only re-exports it -- same objects, no fork.
"""
from ..risk_validation.engine import RiskEngine, RiskResult

__all__ = ["RiskEngine", "RiskResult"]
