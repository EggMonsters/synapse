"""JSON snapshot storage for TTL store records using absolute deadlines."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .clock import is_expired


@dataclass(frozen=True)
class StoredRecord:
    """Single key-value entry with optional absolute expiration timestamp."""

    key: str
    value: Any
    expires_at: float | None


def save_records(
    path: Path | str,
    records: Iterable[StoredRecord],
    now: float,
) -> int:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized: list[dict[str, Any]] = []
    for rec in records:
        if is_expired(rec.expires_at, now):
            continue
        serialized.append(
            {
                "key": rec.key,
                "value": rec.value,
                "expires_at": rec.expires_at,
            }
        )
    payload = {"version": 1, "records": serialized}
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=".ttl_tmp_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return len(serialized)


def load_records(path: Path | str, now: float) -> list[StoredRecord]:
    target = Path(path)
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
        raise ValueError("invalid snapshot format")

    loaded: list[StoredRecord] = []
    for entry in payload["records"]:
        if not isinstance(entry, dict) or "key" not in entry or "value" not in entry:
            raise ValueError("invalid record entry")
        raw_expires_at = entry.get("expires_at")
        if raw_expires_at is not None:
            if isinstance(raw_expires_at, bool) or not isinstance(raw_expires_at, (int, float)):
                raise ValueError("invalid expires_at value")
            expires_at: float | None = float(raw_expires_at)
        else:
            expires_at = None
        if not is_expired(expires_at, now):
            loaded.append(
                StoredRecord(
                    key=entry["key"],
                    value=entry["value"],
                    expires_at=expires_at,
                )
            )
    return loaded
