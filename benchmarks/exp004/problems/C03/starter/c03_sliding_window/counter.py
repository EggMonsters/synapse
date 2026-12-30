"""Monotonic millisecond sliding-window event counter."""

from __future__ import annotations


class SlidingWindowCounter:
    """Counts monotonic millisecond events within the half-open window `(t - window_ms, t]`."""

    def __init__(self, window_ms: int) -> None:
        """Initialize the counter with a strictly positive millisecond window.

        Raises:
            TypeError: If `window_ms` is not an `int` or is a `bool`.
            ValueError: If `window_ms <= 0`.
        """
        raise NotImplementedError("SlidingWindowCounter.__init__ is not implemented")

    @property
    def window_ms(self) -> int:
        """Return the configured window size in milliseconds."""
        raise NotImplementedError("SlidingWindowCounter.window_ms is not implemented")

    @property
    def last_timestamp_ms(self) -> int | None:
        """Return the most recently recorded timestamp, or `None` if empty."""
        raise NotImplementedError(
            "SlidingWindowCounter.last_timestamp_ms is not implemented"
        )

    def record(self, timestamp_ms: int) -> int:
        """Record an event at `timestamp_ms` and return the active window count.

        Timestamps must be monotonic non-decreasing (`timestamp_ms >= last_timestamp_ms`).
        On invalid input or out-of-order timestamp, raises an exception without
        altering existing state.

        Raises:
            TypeError: If `timestamp_ms` is not an `int` or is a `bool`.
            ValueError: If `timestamp_ms` is smaller than `last_timestamp_ms`.
        """
        raise NotImplementedError("SlidingWindowCounter.record is not implemented")

    def count(self, now_ms: int | None = None) -> int:
        """Return the count of recorded events in `(now_ms - window_ms, now_ms]`.

        When `now_ms` is `None`, returns the active count as of `last_timestamp_ms`
        (or `0` if no events have been recorded). Does not mutate counter state.

        Raises:
            TypeError: If `now_ms` is provided and is not an `int` (or is a `bool`).
            ValueError: If `now_ms` is smaller than `last_timestamp_ms`.
        """
        raise NotImplementedError("SlidingWindowCounter.count is not implemented")
