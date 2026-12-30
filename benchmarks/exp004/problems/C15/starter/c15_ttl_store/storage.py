"""JSON snapshot storage for TTL store records."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .clock import is_expired


@dataclass(frozen=True)
class StoredRecord:
    """Single key-value entry with optional expiration timestamp."""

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
        if rec.expires_at is None:
            ttl = None
        else:
            ttl = max(0.0, rec.expires_at - now)
        serialized.append(
            {
                "key": rec.key,
                "value": rec.value,
                "ttl": ttl,
            }
        )
    payload = {"version": 1, "records": serialized}
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(serialized)


def load_records(path: Path | str, now: float) -> list[StoredRecord]:
    target = Path(path)
    payload = json.loads(target.read_text(encoding="utf-8"))
    loaded: list[StoredRecord] = []
    for entry in payload.get("records", []):
        ttl = entry.get("ttl")
        if ttl:
            expires_at: float | None = now + float(ttl)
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
