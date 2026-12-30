"""Recursive two-layer JSON object merging."""

from __future__ import annotations

import copy

from .validator import JsonObject, validate_layer


def _apply_patch(target: JsonObject, patch: JsonObject) -> JsonObject:
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            existing = target.get(key)
            if isinstance(existing, dict):
                target[key] = _apply_patch(existing, value)
            else:
                target[key] = _apply_patch({}, value)
        else:
            target[key] = copy.deepcopy(value)
    return target


def merge_two(base: JsonObject, override: JsonObject) -> JsonObject:
    """Recursively merge `override` onto `base` without mutating either input."""
    base_copy = validate_layer(base, layer_name="base")
    override_copy = validate_layer(override, layer_name="override")
    merged = _apply_patch({}, base_copy)
    return _apply_patch(merged, override_copy)
