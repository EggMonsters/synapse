"""JSON parsing and atomic file serialization helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def parse_json_list(raw: Any) -> list[Any]:
    """Decode a JSON-encoded list or return a list copy; invalid inputs return ``[]``."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, tuple):
        return list(raw)
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except ValueError:
        return []


def parse_json_obj(raw: Any) -> dict[str, Any]:
    """Decode a JSON-encoded object; non-dict or malformed values return ``{}``."""
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def atomic_write_json(
    path: Path | str,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = False,
    suffix: str = ".tmp",
) -> None:
    """Atomically write JSON to ``path`` via sibling temporary file replacement."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + suffix)
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=indent, sort_keys=sort_keys),
        encoding="utf-8",
    )
    tmp.replace(target)
