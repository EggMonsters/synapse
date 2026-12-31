"""Thread-safe consecutive-failure circuit breaker shared by Judge and WorkerPool."""

from __future__ import annotations

import math
import threading
import time
from collections import Counter


class CircuitBreaker:
    """Trips for ``cooldown_seconds`` after ``threshold`` consecutive failures per key."""

    def __init__(self, threshold: int = 3, cooldown_seconds: float = 60.0) -> None:
        self.threshold = max(1, int(threshold))
        self.cooldown_seconds = float(cooldown_seconds)
        self.failures: Counter[str] = Counter()
        # Scheduler callers historically read a zero cooldown for unseen keys.
        self.until: dict[str, float] = Counter()
        self._lock = threading.Lock()

    def is_open(self, key: str, now_monotonic: float | None = None) -> bool:
        now_t = time.monotonic() if now_monotonic is None else now_monotonic
        with self._lock:
            return self.until.get(key, 0.0) > now_t

    def cooldown_remaining(self, key: str, now_monotonic: float | None = None) -> int:
        now_t = time.monotonic() if now_monotonic is None else now_monotonic
        with self._lock:
            return max(0, math.ceil(self.until.get(key, 0.0) - now_t))

    def record_success(self, key: str) -> None:
        with self._lock:
            self.failures[key] = 0

    def record_failure(self, key: str, now_monotonic: float | None = None) -> bool:
        """Record a failure; return True if this failure tripped the breaker."""
        now_t = time.monotonic() if now_monotonic is None else now_monotonic
        with self._lock:
            self.failures[key] += 1
            if self.failures[key] >= self.threshold:
                self.until[key] = now_t + self.cooldown_seconds
                self.failures[key] = 0
                return True
            return False

    def snapshot_until(self) -> dict[str, float]:
        with self._lock:
            return dict(self.until)
