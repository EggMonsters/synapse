"""Compatibility facade delegating to ``synapse_core.verification.lab``."""

from synapse_core.verification.lab import CASES, EXPECTED, grade, unique_object

__all__ = ["CASES", "EXPECTED", "grade", "unique_object"]
