"""Validation and deep cloning for JSON configuration layers."""

from __future__ import annotations

import copy
import math

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]


def validate_json_value(value: object) -> None:
    """Validate that `value` is a standard JSON-compatible Python value."""
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite float is not valid JSON: {value!r}")
        return
    if isinstance(value, list):
        for item in value:
            validate_json_value(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(
                    f"JSON object keys must be str, got {type(key).__name__}"
                )
            validate_json_value(item)
        return
    raise TypeError(f"unsupported JSON value type: {type(value).__name__}")


def validate_layer(layer: object, *, layer_name: str = "layer") -> JsonObject:
    """Validate that `layer` is a JSON object (`dict[str, JsonValue]`) and deep-copy it."""
    if not isinstance(layer, dict):
        raise TypeError(
            f"{layer_name} must be a JSON object (dict), got {type(layer).__name__}"
        )
    validate_json_value(layer)
    return copy.deepcopy(layer)
