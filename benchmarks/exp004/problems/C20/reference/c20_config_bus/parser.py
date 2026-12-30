"""Multi-source configuration parser and deep merge helpers."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any


class ConfigParseError(ValueError):
    """Raised when a configuration source cannot be parsed."""


@dataclass(frozen=True)
class ConfigSource:
    """Configuration source descriptor."""

    name: str
    kind: str
    content: Any


def _parse_kv_scalar(raw: str) -> Any:
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered == "null":
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def _insert_dotted(target: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = [segment.strip() for segment in dotted_key.split(".")]
    if not parts or any(not segment for segment in parts):
        raise ConfigParseError(f"invalid dotted key: '{dotted_key}'")
    cursor = target
    for segment in parts[:-1]:
        existing = cursor.get(segment)
        if existing is None:
            existing = {}
            cursor[segment] = existing
        elif not isinstance(existing, dict):
            raise ConfigParseError(f"key conflict at '{segment}' while setting '{dotted_key}'")
        cursor = existing
    cursor[parts[-1]] = value


def parse_source(source: ConfigSource) -> dict[str, Any]:
    """Parse a single ConfigSource into a nested dictionary."""
    if source.kind == "dict":
        if not isinstance(source.content, dict):
            raise ConfigParseError(f"source '{source.name}': expected dict content")
        return copy.deepcopy(source.content)

    if source.kind == "json":
        if not isinstance(source.content, str):
            raise ConfigParseError(f"source '{source.name}': expected JSON string")
        try:
            loaded = json.loads(source.content)
        except json.JSONDecodeError as exc:
            raise ConfigParseError(f"source '{source.name}': invalid JSON: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigParseError(f"source '{source.name}': JSON root must be an object")
        return loaded

    if source.kind == "kv":
        if not isinstance(source.content, str):
            raise ConfigParseError(f"source '{source.name}': expected text for kv source")
        parsed: dict[str, Any] = {}
        for line_no, raw_line in enumerate(source.content.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if "=" not in stripped:
                raise ConfigParseError(
                    f"source '{source.name}' line {line_no}: expected 'key=value'"
                )
            key, val = stripped.split("=", 1)
            _insert_dotted(parsed, key.strip(), _parse_kv_scalar(val.strip()))
        return parsed

    raise ConfigParseError(f"source '{source.name}': unsupported kind '{source.kind}'")


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override into base and return a new dictionary."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged
