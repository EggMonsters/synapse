"""Task line parsing utilities."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ParsedTask:
    """A normalized task entry consisting of a lowercase group and task name."""

    group: str
    name: str


def parse_task_line(line: str) -> ParsedTask | None:
    """Parse a single raw task line into a `ParsedTask` or `None` if invalid.

    The line is split on the first colon (`:`). Whitespace around the colon and
    at the edges of the line is stripped, and the group name is normalized to
    lowercase. Lines without a colon, or with an empty group or empty task name
    after trimming, return `None`.

    Raises:
        TypeError: If `line` is not a `str`.
    """
    raise NotImplementedError("parse_task_line is not implemented")
