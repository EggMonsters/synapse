"""Directory scanner for regular files that skips symbolic links."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path

from c09_file_manifest.hasher import hash_file
from c09_file_manifest.models import (
    MANIFEST_VERSION,
    FileRecord,
    ManifestError,
    ManifestSnapshot,
)


def normalize_rel_path(path: Path, root: Path) -> str:
    """Compute a POSIX-style relative path from root to path."""
    return path.relative_to(root).as_posix()


def _resolve_exclusions(
    root_resolved: Path,
    exclude_paths: Iterable[str | Path] | None,
) -> set[str]:
    if not exclude_paths:
        return set()

    excluded: set[str] = set()
    for raw in exclude_paths:
        excl_path = Path(raw)
        candidates: list[Path] = []
        if excl_path.is_absolute():
            candidates.append(excl_path.resolve())
        else:
            candidates.append((root_resolved / excl_path).resolve())
            candidates.append(excl_path.resolve())

        for cand in candidates:
            try:
                rel = cand.relative_to(root_resolved).as_posix()
            except ValueError:
                continue
            if rel and rel != ".":
                excluded.add(rel)
                break
    return excluded


def _is_symlink(path: Path) -> bool:
    return path.is_symlink() or os.path.islink(path)


def scan_directory(
    root: str | Path,
    exclude_paths: Iterable[str | Path] | None = None,
) -> ManifestSnapshot:
    """Scan regular files under root, skipping symlinks and excluded paths."""
    root_input = Path(root)
    if not root_input.exists() or not root_input.is_dir():
        raise ManifestError(f"root directory does not exist or is not a directory: {root}")
    if _is_symlink(root_input):
        raise ManifestError(f"root directory must not be a symbolic link: {root}")

    root_resolved = root_input.resolve()
    excluded = _resolve_exclusions(root_resolved, exclude_paths)
    records: list[FileRecord] = []

    for dirpath, dirnames, filenames in os.walk(root_resolved, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            dpath = current_dir / dname
            if _is_symlink(dpath):
                continue
            rel_dir = normalize_rel_path(dpath, root_resolved)
            if rel_dir in excluded:
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = current_dir / fname
            if _is_symlink(fpath):
                continue
            rel_file = normalize_rel_path(fpath, root_resolved)
            if rel_file in excluded:
                continue
            try:
                st = os.lstat(fpath)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            size, sha256 = hash_file(fpath)
            records.append(FileRecord(rel_path=rel_file, size=size, sha256=sha256))

    records.sort(key=lambda rec: rec.rel_path)
    return ManifestSnapshot(version=MANIFEST_VERSION, records=tuple(records))
