"""UTC-date daily visit aggregation."""

from __future__ import annotations

from collections import defaultdict

from c10_visit_report.dedup import IngestResult
from c10_visit_report.models import DailySummary, VisitReport


def aggregate_report(ingest: IngestResult) -> VisitReport:
    """Aggregate deduplicated UTC visit events into sorted daily summaries."""
    visits_by_day: dict[str, int] = defaultdict(int)
    visitors_by_day: dict[str, set[str]] = defaultdict(set)
    channels_by_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for event in ingest.events:
        day = event.utc_date
        visits_by_day[day] += 1
        visitors_by_day[day].add(event.visitor_id)
        channels_by_day[day][event.channel] += 1

    days: list[DailySummary] = []
    for day in sorted(visits_by_day.keys()):
        sorted_channels = dict(sorted(channels_by_day[day].items()))
        days.append(
            DailySummary(
                date=day,
                total_visits=visits_by_day[day],
                unique_visitors=len(visitors_by_day[day]),
                by_channel=sorted_channels,
            )
        )

    return VisitReport(
        days=tuple(days),
        total_valid=len(ingest.events),
        invalid_count=ingest.invalid_count,
        duplicate_count=ingest.duplicate_count,
    )
