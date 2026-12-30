"""Clock abstractions and expiration checks."""

from __future__ import annotations

import math
import time
from typing import Protocol


class Clock(Protocol):
    """Protocol providing the current timestamp in seconds."""

    def now(self) -> float: ...


class SystemClock:
    """Wall-clock implementation backed by time.time()."""

    def now(self) -> float:
        return time.time()


class ManualClock:
    """Deterministic clock controlled explicitly by callers."""

    def __init__(self, initial: float = 0.0) -> None:
        if isinstance(initial, bool) or not isinstance(initial, (int, float)) or not math.isfinite(initial):
            raise ValueError("initial timestamp must be a finite number")
        self._now = float(initial)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
            raise ValueError("seconds must be a finite number")
        if seconds < 0:
            raise ValueError("seconds must be non-negative")
        self._now += float(seconds)
        return self._now

    def set(self, timestamp: float) -> None:
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
            raise ValueError("timestamp must be a finite number")
        self._now = float(timestamp)


def is_expired(expires_at: float | None, now: float) -> bool:
    if expires_at is None:
        return False
    return now >= expires_at
