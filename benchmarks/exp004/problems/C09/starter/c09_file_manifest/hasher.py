"""Streaming SHA-256 content hasher."""

from __future__ import annotations

from pathlib import Path


def hash_file(path: str | Path, chunk_size: int = 65536) -> tuple[int, str]:
    """Read a file in binary chunks and return (byte_size, sha256_hexdigest)."""
    raise NotImplementedError("hash_file must be implemented")
