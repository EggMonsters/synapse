"""Snapshot comparison and diff report formatting."""

from __future__ import annotations

from c09_file_manifest.models import ManifestDiff, ManifestSnapshot


def diff_snapshots(
    previous: ManifestSnapshot,
    current: ManifestSnapshot,
) -> ManifestDiff:
    """Compare previous and current snapshots into sorted added/removed/modified tuples."""
    raise NotImplementedError("diff_snapshots must be implemented")


def format_diff_report(diff: ManifestDiff) -> dict[str, list[str]]:
    """Convert a ManifestDiff into a JSON-friendly dictionary of sorted path lists."""
    raise NotImplementedError("format_diff_report must be implemented")
