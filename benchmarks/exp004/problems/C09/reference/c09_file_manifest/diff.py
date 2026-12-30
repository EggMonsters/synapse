"""Snapshot comparison and diff report formatting."""

from __future__ import annotations

from c09_file_manifest.models import ManifestDiff, ManifestSnapshot


def diff_snapshots(
    previous: ManifestSnapshot,
    current: ManifestSnapshot,
) -> ManifestDiff:
    """Compare previous and current snapshots into sorted added/removed/modified tuples."""
    prev_map = {rec.rel_path: rec for rec in previous.records}
    curr_map = {rec.rel_path: rec for rec in current.records}

    prev_keys = set(prev_map.keys())
    curr_keys = set(curr_map.keys())

    added = tuple(sorted(curr_keys - prev_keys))
    removed = tuple(sorted(prev_keys - curr_keys))
    modified = tuple(
        sorted(
            path
            for path in (prev_keys & curr_keys)
            if prev_map[path].sha256 != curr_map[path].sha256
            or prev_map[path].size != curr_map[path].size
        )
    )
    return ManifestDiff(added=added, removed=removed, modified=modified)


def format_diff_report(diff: ManifestDiff) -> dict[str, list[str]]:
    """Convert a ManifestDiff into a JSON-friendly dictionary of sorted path lists."""
    return {
        "added": list(diff.added),
        "removed": list(diff.removed),
        "modified": list(diff.modified),
    }
