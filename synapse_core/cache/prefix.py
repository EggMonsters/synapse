"""Context canonicalization and content hashing for KV / prefix cache alignment."""

from __future__ import annotations

import hashlib
from typing import Any

from synapse_core.common import FILE_HEADER_RE, extract_context_files as extract_files
from synapse_core.context.prompt_builder import normalize_context


def context_hash(context: Any) -> str:
    """Return a 24-hex-char SHA-256 hash of canonicalized shared context."""
    norm = normalize_context(context)
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


__all__ = ["FILE_HEADER_RE", "context_hash", "extract_files", "normalize_context"]
