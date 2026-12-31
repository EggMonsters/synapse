"""Repository path resolution, POSIX path normalization, context headers, and hashing."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

FILE_HEADER_RE = re.compile(r"^---\s*文件:\s*(.+?)\s*---$", re.MULTILINE)
HEADER_SUFFIX_RE = re.compile(r"\s+\((?:L\d+-L\d+|AST:[^)]+)\)\s*$")
LINE_RANGE_RE = re.compile(r"^(.*):(\d+)-(\d+)$")


def get_repo_root() -> Path:
    """Return the Synapse repository root directory."""
    return Path(__file__).resolve().parents[2]


def get_data_dir() -> Path:
    """Return the configured Synapse data directory (``SYNAPSE_DATA`` or ``<root>/.synapse``)."""
    env_dir = os.getenv("SYNAPSE_DATA", "").strip()
    if env_dir:
        return Path(env_dir)
    return get_repo_root() / ".synapse"


def normalize_rel_path(
    raw: Any,
    *,
    strip_quotes: bool = False,
    strip_header_meta: bool = True,
) -> str:
    """Normalize a relative file path to POSIX separators without leading ``./``."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        if strip_quotes:
            raw = str(raw)
        else:
            return ""
    text = raw.strip()
    if not text:
        return ""
    if strip_quotes and len(text) >= 2 and (
        (text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")
    ):
        text = text[1:-1].strip()
    if strip_header_meta:
        text = HEADER_SUFFIX_RE.sub("", text).strip()
        match = LINE_RANGE_RE.match(text)
        if match and int(match.group(2)) >= 1 and int(match.group(3)) >= int(match.group(2)):
            text = match.group(1).strip()
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def clean_path_list(raw: Any, name: str = "paths", limit: int = 40) -> list[str]:
    """Validate and normalize a bounded list of file paths (JSON list, newline text, or list)."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                raw = parsed
            else:
                raw = [s.strip() for s in raw.splitlines() if s.strip()]
        except ValueError:
            raw = [s.strip() for s in raw.splitlines() if s.strip()]
    if not isinstance(raw, list) or len(raw) > limit:
        raise ValueError(f"{name} 必须是最多 {limit} 项的路径列表")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or len(item) > 300:
            raise ValueError(f"{name} 包含无效路径")
        norm = item.strip().replace("\\", "/")
        if norm.startswith("./"):
            norm = norm[2:]
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def extract_context_files(text: Any) -> tuple[str, ...]:
    """Extract sorted unique file names from ``--- 文件: <name> ---`` context headers."""
    if not isinstance(text, str) or not text:
        return ()
    return tuple(sorted({m.group(1).strip() for m in FILE_HEADER_RE.finditer(text) if m.group(1).strip()}))


def sha256_file(path: Path | str) -> str:
    """Compute SHA-256 hex digest of a file in 1 MiB chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    """Compute SHA-256 hex digest of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
