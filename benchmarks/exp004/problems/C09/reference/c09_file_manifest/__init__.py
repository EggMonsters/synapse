"""Incremental file manifest scanner, differ, and store."""

from c09_file_manifest.diff import diff_snapshots, format_diff_report
from c09_file_manifest.hasher import hash_file
from c09_file_manifest.models import (
    MANIFEST_VERSION,
    FileRecord,
    ManifestDiff,
    ManifestError,
    ManifestSnapshot,
)
from c09_file_manifest.scanner import normalize_rel_path, scan_directory
from c09_file_manifest.store import load_manifest, save_manifest, update_manifest

__all__ = [
    "FileRecord",
    "MANIFEST_VERSION",
    "ManifestDiff",
    "ManifestError",
    "ManifestSnapshot",
    "diff_snapshots",
    "format_diff_report",
    "hash_file",
    "load_manifest",
    "normalize_rel_path",
    "save_manifest",
    "scan_directory",
    "update_manifest",
]
