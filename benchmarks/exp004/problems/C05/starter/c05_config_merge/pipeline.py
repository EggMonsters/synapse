"""Three-layer configuration merge entrypoints."""

from __future__ import annotations

from .merger import merge_two
from .validator import JsonObject, validate_layer


def merge_config_layers(
    defaults: JsonObject,
    project: JsonObject | None = None,
    cli: JsonObject | None = None,
) -> JsonObject:
    """Merge configuration layers in precedence order: `defaults` -> `project` -> `cli`.

    Raises:
        TypeError: If `defaults` is not a `dict`, or if any provided layer is invalid.
        ValueError: If any provided layer contains non-finite floats.
    """
    raise NotImplementedError("merge_config_layers is not implemented")


def merge_config_json(
    defaults_json: str,
    project_json: str | None = None,
    cli_json: str | None = None,
) -> JsonObject:
    """Parse JSON object strings and merge them in `defaults -> project -> cli` order.

    Raises:
        TypeError: If a provided argument is not `str`, or parses to a non-object JSON value.
        ValueError: If a JSON string is malformed or contains non-finite numbers.
    """
    raise NotImplementedError("merge_config_json is not implemented")
