"""Multi-channel ingestion with validation filtering and global event_id deduplication."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from c10_visit_report.models import VisitEvent


@dataclass(frozen=True)
class IngestResult:
    """Outcome of ingesting and deduplicating multi-channel visit records."""

    events: tuple[VisitEvent, ...]
    invalid_count: int
    duplicate_count: int


def ingest_sources(
    sources: Mapping[str, Iterable[Any]] | Sequence[tuple[str, Iterable[Any]]],
) -> IngestResult:
    """Parse, filter invalid records, and deduplicate valid events across channels."""
    raise NotImplementedError("ingest_sources must be implemented")
