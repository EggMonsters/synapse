"""Task group counting and reporting utilities."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .parser import parse_task_line


@dataclass(frozen=True, slots=True)
class TaskCountReport:
    """Summary of parsed task counts grouped by lowercase group name."""

    counts: dict[str, int]
    invalid_count: int
    total_count: int


def count_tasks(lines: Iterable[str]) -> TaskCountReport:
    """Count valid tasks per normalized group and tally invalid lines."""
    if isinstance(lines, (str, bytes)):
        raise TypeError("lines must be an iterable of str, not a bare str or bytes")

    counts: dict[str, int] = {}
    invalid_count = 0
    total_count = 0

    for line in lines:
        total_count += 1
        parsed = parse_task_line(line)
        if parsed is None:
            invalid_count += 1
        else:
            counts[parsed.group] = counts.get(parsed.group, 0) + 1

    ordered_counts = dict(sorted(counts.items()))
    return TaskCountReport(
        counts=ordered_counts,
        invalid_count=invalid_count,
        total_count=total_count,
    )


def count_tasks_from_text(text: str) -> TaskCountReport:
    """Parse multiline text and return its `TaskCountReport`."""
    if not isinstance(text, str):
        raise TypeError(f"text must be str, got {type(text).__name__}")
    if text == "":
        return TaskCountReport(counts={}, invalid_count=0, total_count=0)
    return count_tasks(text.splitlines())
