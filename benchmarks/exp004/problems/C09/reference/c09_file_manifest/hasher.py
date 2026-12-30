"""Streaming SHA-256 content hasher."""

from __future__ import annotations

import hashlib
from pathlib import Path

from c09_file_manifest.models import ManifestError


def hash_file(path: str | Path, chunk_size: int = 65536) -> tuple[int, str]:
    """Read a file in binary chunks and return (byte_size, sha256_hexdigest)."""
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ManifestError("chunk_size must be a positive integer")

    target = Path(path)
    if not target.is_file():
        raise ManifestError(f"path is not a readable regular file: {target}")

    digest = hashlib.sha256()
    total_size = 0
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            total_size += len(chunk)
            digest.update(chunk)
    return total_size, digest.hexdigest()
