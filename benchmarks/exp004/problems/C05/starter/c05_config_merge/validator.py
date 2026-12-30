"""Validation and deep cloning for JSON configuration layers."""

from __future__ import annotations

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]


def validate_json_value(value: object) -> None:
    """Validate that `value` is a standard JSON-compatible Python value.

    Raises:
        TypeError: If `value` contains unsupported Python types or non-`str` dict keys.
        ValueError: If `value` contains a non-finite float (`NaN` or `Infinity`).
    """
    raise NotImplementedError("validate_json_value is not implemented")


def validate_layer(layer: object, *, layer_name: str = "layer") -> JsonObject:
    """Validate that `layer` is a JSON object (`dict[str, JsonValue]`) and deep-copy it.

    Raises:
        TypeError: If `layer` is not a `dict` or contains invalid JSON types.
        ValueError: If `layer` contains non-finite floats.
    """
    raise NotImplementedError("validate_layer is not implemented")
