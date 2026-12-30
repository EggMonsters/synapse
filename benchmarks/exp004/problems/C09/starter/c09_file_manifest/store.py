"""Manifest JSON persistence and incremental update orchestration."""

from __future__ import annotations

from pathlib import Path

from c09_file_manifest.models import ManifestDiff, ManifestSnapshot


def save_manifest(snapshot: ManifestSnapshot, output_path: str | Path) -> Path:
    """Write a ManifestSnapshot to output_path as canonical UTF-8 JSON."""
    raise NotImplementedError("save_manifest must be implemented")


def load_manifest(path: str | Path) -> ManifestSnapshot:
    """Load and validate a ManifestSnapshot from a JSON file."""
    raise NotImplementedError("load_manifest must be implemented")


def update_manifest(
    root: str | Path,
    manifest_path: str | Path,
    previous: ManifestSnapshot | None = None,
) -> tuple[ManifestSnapshot, ManifestDiff]:
    """Scan root excluding manifest_path itself, diff with previous, and save."""
    raise NotImplementedError("update_manifest must be implemented")
