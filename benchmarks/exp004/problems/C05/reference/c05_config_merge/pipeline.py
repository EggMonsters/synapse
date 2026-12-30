"""Three-layer configuration merge entrypoints."""

from __future__ import annotations

import json

from .merger import merge_two
from .validator import JsonObject, validate_layer


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-standard JSON numeric constant is not allowed: {token}")


def _parse_json_layer(raw: str, layer_name: str) -> JsonObject:
    if not isinstance(raw, str):
        raise TypeError(f"{layer_name} must be str, got {type(raw).__name__}")
    parsed = json.loads(raw, parse_constant=_reject_json_constant)
    return validate_layer(parsed, layer_name=layer_name)


def merge_config_layers(
    defaults: JsonObject,
    project: JsonObject | None = None,
    cli: JsonObject | None = None,
) -> JsonObject:
    """Merge configuration layers in precedence order: `defaults` -> `project` -> `cli`."""
    defaults_layer = validate_layer(defaults, layer_name="defaults")
    project_layer: JsonObject = (
        {} if project is None else validate_layer(project, layer_name="project")
    )
    cli_layer: JsonObject = (
        {} if cli is None else validate_layer(cli, layer_name="cli")
    )

    merged = merge_two(defaults_layer, project_layer)
    return merge_two(merged, cli_layer)


def merge_config_json(
    defaults_json: str,
    project_json: str | None = None,
    cli_json: str | None = None,
) -> JsonObject:
    """Parse JSON object strings and merge them in `defaults -> project -> cli` order."""
    defaults = _parse_json_layer(defaults_json, "defaults_json")
    project = (
        None
        if project_json is None
        else _parse_json_layer(project_json, "project_json")
    )
    cli = None if cli_json is None else _parse_json_layer(cli_json, "cli_json")
    return merge_config_layers(defaults, project, cli)
