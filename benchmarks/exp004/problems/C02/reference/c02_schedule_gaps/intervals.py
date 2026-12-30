"""Validation, clipping, and merging for half-open integer intervals."""

from __future__ import annotations

from collections.abc import Iterable

Interval = tuple[int, int]


def _ensure_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be int (not bool), got {type(value).__name__}")
    return value


def validate_interval(interval: Interval, *, allow_empty: bool = False) -> Interval:
    """Validate a half-open integer interval `(start, end)`."""
    if not isinstance(interval, tuple) or len(interval) != 2:
        raise TypeError("interval must be a 2-tuple of (start, end)")

    start = _ensure_int(interval[0], "start")
    end = _ensure_int(interval[1], "end")

    if start > end:
        raise ValueError(f"reversed interval is not allowed: ({start}, {end})")
    if not allow_empty and start == end:
        raise ValueError(f"empty interval is not allowed: ({start}, {end})")
    return (start, end)


def clip_and_merge(
    busy_intervals: Iterable[Interval],
    window: Interval,
) -> list[Interval]:
    """Clip busy intervals to `window` and merge overlapping or adjacent spans."""
    if isinstance(busy_intervals, (str, bytes)):
        raise TypeError("busy_intervals must be an iterable of (start, end) tuples")

    win_start, win_end = validate_interval(window, allow_empty=True)
    clipped: list[Interval] = []

    for raw in busy_intervals:
        start, end = validate_interval(raw, allow_empty=True)
        clipped_start = max(start, win_start)
        clipped_end = min(end, win_end)
        if clipped_start < clipped_end:
            clipped.append((clipped_start, clipped_end))

    if not clipped:
        return []

    clipped.sort()
    merged: list[Interval] = [clipped[0]]
    for start, end in clipped[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))

    return merged
