"""Monotonic millisecond sliding-window event counter."""

from __future__ import annotations

from collections import deque


def _ensure_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be int (not bool), got {type(value).__name__}")
    return value


class SlidingWindowCounter:
    """Counts monotonic millisecond events within the half-open window `(t - window_ms, t]`."""

    def __init__(self, window_ms: int) -> None:
        validated_window = _ensure_int(window_ms, "window_ms")
        if validated_window <= 0:
            raise ValueError(f"window_ms must be positive, got {validated_window}")
        self._window_ms: int = validated_window
        self._events: deque[int] = deque()
        self._last_timestamp_ms: int | None = None

    @property
    def window_ms(self) -> int:
        return self._window_ms

    @property
    def last_timestamp_ms(self) -> int | None:
        return self._last_timestamp_ms

    def record(self, timestamp_ms: int) -> int:
        ts = _ensure_int(timestamp_ms, "timestamp_ms")
        if self._last_timestamp_ms is not None and ts < self._last_timestamp_ms:
            raise ValueError(
                f"timestamp_ms must be monotonic non-decreasing: "
                f"{ts} < {self._last_timestamp_ms}"
            )

        cutoff = ts - self._window_ms
        while self._events and self._events[0] <= cutoff:
            self._events.popleft()

        self._events.append(ts)
        self._last_timestamp_ms = ts
        return len(self._events)

    def count(self, now_ms: int | None = None) -> int:
        if now_ms is None:
            return len(self._events)

        now = _ensure_int(now_ms, "now_ms")
        if self._last_timestamp_ms is not None and now < self._last_timestamp_ms:
            raise ValueError(
                f"now_ms must not precede last_timestamp_ms: "
                f"{now} < {self._last_timestamp_ms}"
            )

        cutoff = now - self._window_ms
        return sum(1 for ts in self._events if ts > cutoff)
