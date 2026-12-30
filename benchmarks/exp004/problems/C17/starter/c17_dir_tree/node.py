"""Directory node representation and name validation."""

from __future__ import annotations

from dataclasses import dataclass, field


def validate_dir_name(name: str) -> str:
    """Validate a single directory path segment."""
    if not isinstance(name, str) or not name:
        raise ValueError("directory name must be a non-empty string")
    if "/" in name or "\\" in name:
        raise ValueError("directory name must not contain path separators")
    if name in {".", ".."}:
        raise ValueError("directory name must not be '.' or '..'")
    return name


@dataclass
class DirNode:
    """Represents a directory node in the hierarchy."""

    node_id: str
    name: str
    parent_id: str | None
    children: list[str] = field(default_factory=list)
