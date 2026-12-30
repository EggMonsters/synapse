"""Recursive two-layer JSON object merging."""

from __future__ import annotations

from .validator import JsonObject, validate_layer


def merge_two(base: JsonObject, override: JsonObject) -> JsonObject:
    """Recursively merge `override` onto `base` without mutating either input.

    Nested objects merge recursively, lists replace wholesale, explicit `None`
    values delete keys from objects, and falsy values are preserved as present.

    Raises:
        TypeError: If `base` or `override` is not a valid JSON object.
        ValueError: If `base` or `override` contains non-finite floats.
    """
    raise NotImplementedError("merge_two is not implemented")
