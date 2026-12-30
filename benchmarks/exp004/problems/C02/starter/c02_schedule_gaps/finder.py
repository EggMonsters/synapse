"""Schedule gap query entry point."""

from __future__ import annotations

from collections.abc import Iterable

from .intervals import Interval, clip_and_merge, validate_interval


def find_free_gaps(
    business_hours: Interval,
    busy_intervals: Iterable[Interval],
) -> list[Interval]:
    """Return sorted, non-empty half-open free intervals within `business_hours`.

    Busy intervals may be unsorted, overlapping, adjacent, or partially/fully
    outside `business_hours`. Input collections are never mutated.

    Raises:
        TypeError: If any interval is malformed or uses non-`int` bounds (including `bool`).
        ValueError: If `business_hours` or any busy interval has `start > end`.
    """
    raise NotImplementedError("find_free_gaps is not implemented")
