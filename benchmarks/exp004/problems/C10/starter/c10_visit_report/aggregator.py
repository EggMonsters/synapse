"""UTC-date daily visit aggregation."""

from __future__ import annotations

from c10_visit_report.dedup import IngestResult
from c10_visit_report.models import VisitReport


def aggregate_report(ingest: IngestResult) -> VisitReport:
    """Aggregate deduplicated UTC visit events into sorted daily summaries."""
    raise NotImplementedError("aggregate_report must be implemented")
