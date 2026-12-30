"""Task line parsing utilities."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ParsedTask:
    """A normalized task entry consisting of a lowercase group and task name."""

    group: str
    name: str


def parse_task_line(line: str) -> ParsedTask | None:
    """Parse a single raw task line into a `ParsedTask` or `None` if invalid."""
    if not isinstance(line, str):
        raise TypeError(f"line must be str, got {type(line).__name__}")

    raw_group, sep, raw_name = line.partition(":")
    if not sep:
        return None

    group = raw_group.strip().lower()
    name = raw_name.strip()
    if not group or not name:
        return None

    return ParsedTask(group=group, name=name)
