"""Core data models and exceptions for file manifest snapshots."""

from __future__ import annotations

from dataclasses import dataclass

MANIFEST_VERSION = 1


class ManifestError(ValueError):
    """Raised when scanning or loading a manifest fails validation."""


@dataclass(frozen=True)
class FileRecord:
    """Metadata and content digest for a single regular file."""

    rel_path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class ManifestSnapshot:
    """Immutable sorted snapshot of regular files under a root directory."""

    version: int
    records: tuple[FileRecord, ...]


@dataclass(frozen=True)
class ManifestDiff:
    """Three-way sorted report of path changes between two snapshots."""

    added: tuple[str, ...]
    removed: tuple[str, ...]
    modified: tuple[str, ...]

    @property
    def has_changes(self) -> bool:
        """Return True if any paths were added, removed, or modified."""
        raise NotImplementedError("ManifestDiff.has_changes must be implemented")
