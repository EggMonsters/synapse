"""Disk source-file SHA-256 fingerprinting for cache invalidation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from synapse_core.common import extract_context_files, normalize_rel_path


def task_referenced_files(task: dict[str, Any]) -> list[str]:
    """Collect normalized file paths referenced in ``read_files`` and context headers."""
    paths: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        norm = normalize_rel_path(raw)
        if norm and norm not in seen:
            seen.add(norm)
            paths.append(norm)

    raw_reads = task.get("read_files")
    if isinstance(raw_reads, str) and raw_reads.strip():
        try:
            parsed = json.loads(raw_reads)
            items = parsed if isinstance(parsed, list) else raw_reads.splitlines()
        except ValueError:
            items = raw_reads.splitlines()
        for item in items:
            _add(item)
    elif isinstance(raw_reads, (list, tuple, set)):
        for item in raw_reads:
            _add(item)

    for extracted in extract_context_files(task.get("context") or ""):
        _add(extracted)
    return paths


def compute_files_fingerprint(
    file_paths: Any,
    base_dir: str | Path | None = None,
) -> tuple[dict[str, str], str]:
    """Compute ``({norm_path: sha256[:16]}, aggregate_fingerprint)`` for existing files on disk."""
    if not file_paths:
        return {}, ""
    items = [file_paths] if isinstance(file_paths, str) else list(file_paths)
    root = Path(base_dir).resolve() if base_dir is not None else None
    file_hashes: dict[str, str] = {}

    for raw in items:
        norm = normalize_rel_path(raw)
        if not norm:
            continue
        path = Path(norm)
        if path.is_absolute():
            target = path
            if root is not None:
                try:
                    key_path = target.resolve().relative_to(root).as_posix()
                except ValueError:
                    key_path = norm
            else:
                key_path = norm
        else:
            target = (root / norm) if root is not None else Path(norm)
            key_path = norm

        try:
            if not target.is_file():
                continue
            digest = hashlib.sha256(target.read_bytes()).hexdigest()[:16]
        except OSError:
            continue
        file_hashes[key_path] = digest

    if not file_hashes:
        return {}, ""
    ordered = dict(sorted(file_hashes.items()))
    payload = json.dumps(ordered, sort_keys=True, ensure_ascii=False)
    code_fp = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return ordered, code_fp


def parse_stored_file_hashes(raw: Any) -> dict[str, str]:
    """Decode stored JSON ``file_hashes`` mapping safely."""
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if k}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if k}
    except ValueError:
        pass
    return {}
