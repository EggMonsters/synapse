"""Validation, clipping, and merging for half-open integer intervals."""

from __future__ import annotations

from collections.abc import Iterable

Interval = tuple[int, int]


def validate_interval(interval: Interval, *, allow_empty: bool = False) -> Interval:
    """Validate a half-open integer interval `(start, end)`.

    Raises:
        TypeError: If `interval` is not a 2-tuple of `int` (excluding `bool`).
        ValueError: If `start > end`, or if `start == end` when `allow_empty` is False.
    """
    raise NotImplementedError("validate_interval is not implemented")


def clip_and_merge(
    busy_intervals: Iterable[Interval],
    window: Interval,
) -> list[Interval]:
    """Clip busy intervals to `window` and merge overlapping or adjacent spans.

    Raises:
        TypeError: If `window` or any busy interval has an invalid type.
        ValueError: If `window` or any busy interval is reversed (`start > end`).
    """
    raise NotImplementedError("clip_and_merge is not implemented")
