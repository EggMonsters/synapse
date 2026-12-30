"""Immutable versioned configuration snapshot representation."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping


def freeze_value(value: Any) -> Any:
    """Recursively freeze dicts, lists, and sets into immutable views."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(freeze_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(freeze_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(freeze_value(item) for item in value)
    return value


def thaw_value(value: Any) -> Any:
    """Recursively convert frozen snapshot structures back into plain Python objects."""
    if isinstance(value, Mapping):
        return {k: thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw_value(item) for item in value]
    if isinstance(value, frozenset):
        return set(thaw_value(item) for item in value)
    return value


@dataclass(frozen=True)
class ConfigSnapshot:
    """Deeply immutable versioned view of configuration data."""

    version: int
    data: Mapping[str, Any]
    sources: tuple[str, ...]

    @classmethod
    def create(
        cls,
        version: int,
        data: Mapping[str, Any],
        sources: Iterable[str],
    ) -> ConfigSnapshot:
        """Create an immutable ConfigSnapshot from a configuration mapping."""
        frozen_data = freeze_value(dict(data))
        return cls(version=version, data=frozen_data, sources=tuple(sources))

    def to_dict(self) -> dict[str, Any]:
        """Return a fresh mutable dictionary copy of this snapshot's data."""
        return thaw_value(self.data)

    def get(self, dotted_path: str, default: Any = None) -> Any:
        """Fetch a nested value by dotted path, returning default if absent."""
        cursor: Any = self.data
        for segment in dotted_path.split("."):
            if isinstance(cursor, Mapping) and segment in cursor:
                cursor = cursor[segment]
            else:
                return default
        return cursor
