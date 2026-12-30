"""Multi-channel ingestion with validation filtering and global event_id deduplication."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from c10_visit_report.models import VisitEvent
from c10_visit_report.parser import parse_raw_event


@dataclass(frozen=True)
class IngestResult:
    """Outcome of ingesting and deduplicating multi-channel visit records."""

    events: tuple[VisitEvent, ...]
    invalid_count: int
    duplicate_count: int


def _iter_source_pairs(
    sources: Mapping[str, Iterable[Any]] | Sequence[tuple[str, Iterable[Any]]],
) -> list[tuple[str, Iterable[Any]]]:
    if isinstance(sources, Mapping):
        return list(sources.items())
    return list(sources)


def ingest_sources(
    sources: Mapping[str, Iterable[Any]] | Sequence[tuple[str, Iterable[Any]]],
) -> IngestResult:
    """Parse, filter invalid records, and deduplicate valid events across channels."""
    accepted: list[VisitEvent] = []
    seen_ids: set[str] = set()
    invalid_count = 0
    duplicate_count = 0

    for source_channel, records in _iter_source_pairs(sources):
        for raw in records:
            try:
                event = parse_raw_event(raw, default_channel=source_channel)
            except ValueError:
                invalid_count += 1
                continue

            if event.event_id in seen_ids:
                duplicate_count += 1
                continue

            seen_ids.add(event.event_id)
            accepted.append(event)

    return IngestResult(
        events=tuple(accepted),
        invalid_count=invalid_count,
        duplicate_count=duplicate_count,
    )
