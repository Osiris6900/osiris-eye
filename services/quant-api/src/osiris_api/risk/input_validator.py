"""Spec-path re-export of the strict order input validator.

Canonical implementation: :mod:`osiris_api.risk_validation.input_validator`.
This module only re-exports it -- same objects, no fork.
"""
from ..risk_validation.input_validator import OrderInputValidator, ValidationError

__all__ = ["OrderInputValidator", "ValidationError"]
