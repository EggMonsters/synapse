"""Versioned configuration snapshot representation."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(frozen=True)
class ConfigSnapshot:
    """Represents a versioned view of configuration data."""

    version: int
    data: Mapping[str, Any]
    sources: tuple[str, ...]

    @classmethod
    def create(
        cls,
        version: int,
        data: dict[str, Any],
        sources: Iterable[str],
    ) -> ConfigSnapshot:
        """Create a ConfigSnapshot from a configuration mapping."""
        return cls(version=version, data=data, sources=tuple(sources))

    def to_dict(self) -> dict[str, Any]:
        """Return a mutable dictionary copy of this snapshot's data."""
        return copy.deepcopy(dict(self.data))

    def get(self, dotted_path: str, default: Any = None) -> Any:
        """Fetch a nested value by dotted path, returning default if absent."""
        cursor: Any = self.data
        for segment in dotted_path.split("."):
            if isinstance(cursor, Mapping) and segment in cursor:
                cursor = cursor[segment]
            else:
                return default
        return cursor
