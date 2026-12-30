"""Data models for UTC visit events and daily summary reports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class VisitEvent:
    """A validated visit event normalized to UTC."""

    event_id: str
    visitor_id: str
    channel: str
    utc_timestamp: datetime
    utc_date: str


@dataclass(frozen=True)
class DailySummary:
    """Aggregated visit statistics for a single UTC calendar date."""

    date: str
    total_visits: int
    unique_visitors: int
    by_channel: dict[str, int]


@dataclass(frozen=True)
class VisitReport:
    """Complete multi-day visit report with ingestion counters."""

    days: tuple[DailySummary, ...]
    total_valid: int
    invalid_count: int
    duplicate_count: int
