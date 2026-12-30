"""Directory scanner for regular files that skips symbolic links."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from c09_file_manifest.models import ManifestSnapshot


def normalize_rel_path(path: Path, root: Path) -> str:
    """Compute a POSIX-style relative path from root to path."""
    raise NotImplementedError("normalize_rel_path must be implemented")


def scan_directory(
    root: str | Path,
    exclude_paths: Iterable[str | Path] | None = None,
) -> ManifestSnapshot:
    """Scan regular files under root, skipping symlinks and excluded paths."""
    raise NotImplementedError("scan_directory must be implemented")
