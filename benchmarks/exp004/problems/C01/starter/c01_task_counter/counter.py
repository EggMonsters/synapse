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
    """Count valid tasks per normalized group and tally invalid lines.

    Raises:
        TypeError: If `lines` is a bare `str`/`bytes` or contains non-`str` items.
    """
    raise NotImplementedError("count_tasks is not implemented")


def count_tasks_from_text(text: str) -> TaskCountReport:
    """Parse multiline text and return its `TaskCountReport`.

    Raises:
        TypeError: If `text` is not a `str`.
    """
    raise NotImplementedError("count_tasks_from_text is not implemented")
