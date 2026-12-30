"""Deterministic JSON report formatting and end-to-end report builder."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from c10_visit_report.models import VisitReport


def report_to_dict(report: VisitReport) -> dict[str, Any]:
    """Convert a VisitReport into a canonical JSON-serializable dictionary."""
    raise NotImplementedError("report_to_dict must be implemented")


def render_report_json(report: VisitReport) -> str:
    """Render a VisitReport as deterministic indented UTF-8 JSON ending in '\\n'."""
    raise NotImplementedError("render_report_json must be implemented")


def build_visit_report_json(
    sources: Mapping[str, Iterable[Any]] | Sequence[tuple[str, Iterable[Any]]],
) -> str:
    """Run the full multi-channel ingestion, aggregation, and JSON rendering pipeline."""
    raise NotImplementedError("build_visit_report_json must be implemented")
