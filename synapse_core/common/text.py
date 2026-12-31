"""Text truncation, reason concatenation, and token-quoting helpers."""

from __future__ import annotations

from typing import Any


def truncate_text(text: Any, max_len: int) -> str:
    """Truncate text cleanly with an ellipsis when exceeding ``max_len``."""
    if max_len <= 0:
        return ""
    clean = (text or "").strip() if isinstance(text, str) else str(text or "").strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…" if max_len > 1 else "…"


def append_reason(existing: str | None, addition: str | None) -> str:
    """Append a deduplicated note to a dot-separated task reason string."""
    cur = (existing or "").strip()
    add = (addition or "").strip()
    if not add:
        return cur
    if add in cur:
        return cur
    return f"{cur} · {add}" if cur else add


def strip_matching_quotes(token: str) -> str:
    """Strip a single matched pair of surrounding single or double quotes."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token
