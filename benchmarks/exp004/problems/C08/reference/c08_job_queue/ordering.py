"""Ordering helpers for priority-descending, FIFO-ascending scheduling."""

from __future__ import annotations

from collections.abc import Iterable

from c08_job_queue.models import QueueEntry


def heap_key(entry: QueueEntry) -> tuple[int, int]:
    """Return comparison key ordering higher priority first and earlier seq first."""
    return (-entry.job.priority, entry.seq)


def sort_entries(entries: Iterable[QueueEntry]) -> list[QueueEntry]:
    """Return entries sorted in exact dequeue order."""
    return sorted(entries, key=heap_key)
