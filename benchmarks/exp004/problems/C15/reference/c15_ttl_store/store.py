"""In-memory TTL key-value store with consistent absolute expiration."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .clock import Clock, SystemClock, is_expired
from .storage import StoredRecord, load_records, save_records


class TTLStore:
    """Key-value store supporting per-entry time-to-live and snapshots."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._records: dict[str, StoredRecord] = {}

    def _purge_if_expired(self, key: str, now: float) -> StoredRecord | None:
        rec = self._records.get(key)
        if rec is None:
            return None
        if is_expired(rec.expires_at, now):
            del self._records[key]
            return None
        return rec

    def _purge_all(self, now: float) -> None:
        for key in list(self._records.keys()):
            self._purge_if_expired(key, now)

    def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        now = self._clock.now()
        if ttl is None:
            expires_at: float | None = None
        else:
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl):
                raise ValueError("ttl must be a non-negative finite number or None")
            if ttl < 0:
                raise ValueError("ttl must be non-negative")
            expires_at = now + float(ttl)

        if is_expired(expires_at, now):
            self._records.pop(key, None)
            return
        self._records[key] = StoredRecord(key=key, value=value, expires_at=expires_at)

    def get(self, key: str, default: Any = None) -> Any:
        rec = self._purge_if_expired(key, self._clock.now())
        if rec is None:
            return default
        return rec.value

    def exists(self, key: str) -> bool:
        return self._purge_if_expired(key, self._clock.now()) is not None

    def delete(self, key: str) -> bool:
        rec = self._purge_if_expired(key, self._clock.now())
        if rec is None:
            return False
        del self._records[key]
        return True

    def keys(self) -> list[str]:
        now = self._clock.now()
        self._purge_all(now)
        return list(self._records.keys())

    def save(self, path: Path | str) -> int:
        now = self._clock.now()
        self._purge_all(now)
        return save_records(path, self._records.values(), now)

    def load(self, path: Path | str) -> int:
        now = self._clock.now()
        records = load_records(path, now)
        self._records = {rec.key: rec for rec in records}
        return len(self._records)

    @classmethod
    def from_file(cls, path: Path | str, clock: Clock | None = None) -> TTLStore:
        store = cls(clock=clock)
        store.load(path)
        return store
