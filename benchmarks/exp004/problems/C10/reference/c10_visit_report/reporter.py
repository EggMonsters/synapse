"""Deterministic JSON report formatting and end-to-end report builder."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from c10_visit_report.aggregator import aggregate_report
from c10_visit_report.dedup import ingest_sources
from c10_visit_report.models import VisitReport


def report_to_dict(report: VisitReport) -> dict[str, Any]:
    """Convert a VisitReport into a canonical JSON-serializable dictionary."""
    return {
        "days": [
            {
                "by_channel": dict(sorted(day.by_channel.items())),
                "date": day.date,
                "total_visits": day.total_visits,
                "unique_visitors": day.unique_visitors,
            }
            for day in sorted(report.days, key=lambda d: d.date)
        ],
        "duplicate_count": report.duplicate_count,
        "invalid_count": report.invalid_count,
        "total_valid": report.total_valid,
    }


def render_report_json(report: VisitReport) -> str:
    """Render a VisitReport as deterministic indented UTF-8 JSON ending in '\\n'."""
    return json.dumps(report_to_dict(report), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def build_visit_report_json(
    sources: Mapping[str, Iterable[Any]] | Sequence[tuple[str, Iterable[Any]]],
) -> str:
    """Run the full multi-channel ingestion, aggregation, and JSON rendering pipeline."""
    ingest = ingest_sources(sources)
    report = aggregate_report(ingest)
    return render_report_json(report)
