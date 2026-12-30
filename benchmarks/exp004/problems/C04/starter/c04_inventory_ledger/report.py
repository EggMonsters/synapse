"""Daily inventory report generation and formatting."""

from __future__ import annotations

from collections.abc import Iterable

from .ledger import InventoryLedger
from .models import DailyReport, InventoryEvent


def build_daily_report(events: Iterable[InventoryEvent]) -> DailyReport:
    """Aggregate an iterable of inventory events into a sorted `DailyReport`."""
    raise NotImplementedError("build_daily_report is not implemented")


def format_daily_report(report: DailyReport) -> dict[str, object]:
    """Convert a `DailyReport` into a JSON-serializable dictionary.

    Raises:
        TypeError: If `report` is not a `DailyReport`.
    """
    raise NotImplementedError("format_daily_report is not implemented")
