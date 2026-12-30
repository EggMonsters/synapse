"""Manifest JSON persistence and incremental update orchestration."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from c09_file_manifest.diff import diff_snapshots
from c09_file_manifest.models import (
    MANIFEST_VERSION,
    FileRecord,
    ManifestDiff,
    ManifestError,
    ManifestSnapshot,
)
from c09_file_manifest.scanner import scan_directory


def save_manifest(snapshot: ManifestSnapshot, output_path: str | Path) -> Path:
    """Write a ManifestSnapshot to output_path as canonical UTF-8 JSON."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    sorted_records = sorted(snapshot.records, key=lambda rec: rec.rel_path)
    payload = {
        "version": snapshot.version,
        "records": [
            {
                "rel_path": rec.rel_path,
                "size": rec.size,
                "sha256": rec.sha256,
            }
            for rec in sorted_records
        ],
    }
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=".manifest_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return target


def load_manifest(path: str | Path) -> ManifestSnapshot:
    """Load and validate a ManifestSnapshot from a JSON file."""
    target = Path(path)
    if not target.is_file():
        raise ManifestError(f"manifest file does not exist: {target}")

    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"failed to read manifest JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ManifestError("manifest root must be a JSON object")

    version = data.get("version")
    if isinstance(version, bool) or version != MANIFEST_VERSION:
        raise ManifestError(f"unsupported manifest version: {version!r}")

    raw_records = data.get("records")
    if not isinstance(raw_records, list):
        raise ManifestError("manifest records must be a list")

    records: list[FileRecord] = []
    seen_paths: set[str] = set()
    for item in raw_records:
        if not isinstance(item, dict):
            raise ManifestError("each manifest record must be an object")
        rel_path = item.get("rel_path")
        size = item.get("size")
        sha256 = item.get("sha256")
        if not isinstance(rel_path, str) or not rel_path:
            raise ManifestError("record rel_path must be a non-empty string")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ManifestError("record size must be a non-negative integer")
        if not isinstance(sha256, str) or len(sha256) != 64:
            raise ManifestError("record sha256 must be a 64-character hex string")
        try:
            int(sha256, 16)
        except ValueError as exc:
            raise ManifestError("record sha256 must be valid hexadecimal") from exc
        if rel_path in seen_paths:
            raise ManifestError(f"duplicate rel_path in manifest: {rel_path!r}")
        seen_paths.add(rel_path)
        records.append(FileRecord(rel_path=rel_path, size=size, sha256=sha256.lower()))

    records.sort(key=lambda rec: rec.rel_path)
    return ManifestSnapshot(version=MANIFEST_VERSION, records=tuple(records))


def update_manifest(
    root: str | Path,
    manifest_path: str | Path,
    previous: ManifestSnapshot | None = None,
) -> tuple[ManifestSnapshot, ManifestDiff]:
    """Scan root excluding manifest_path itself, diff with previous, and save."""
    out_path = Path(manifest_path)
    if previous is not None:
        base = previous
    elif out_path.is_file():
        base = load_manifest(out_path)
    else:
        base = ManifestSnapshot(version=MANIFEST_VERSION, records=())

    current = scan_directory(root, exclude_paths=[out_path])
    diff = diff_snapshots(base, current)
    save_manifest(current, out_path)
    return current, diff
