"""Schedule gap query entry point."""

from __future__ import annotations

from collections.abc import Iterable

from .intervals import Interval, clip_and_merge, validate_interval


def find_free_gaps(
    business_hours: Interval,
    busy_intervals: Iterable[Interval],
) -> list[Interval]:
    """Return sorted, non-empty half-open free intervals within `business_hours`."""
    open_start, open_end = validate_interval(business_hours, allow_empty=True)
    merged_busy = clip_and_merge(busy_intervals, (open_start, open_end))

    if open_start == open_end:
        return []

    gaps: list[Interval] = []
    cursor = open_start
    for busy_start, busy_end in merged_busy:
        if busy_start > cursor:
            gaps.append((cursor, busy_start))
        cursor = busy_end

    if cursor < open_end:
        gaps.append((cursor, open_end))

    return gaps
