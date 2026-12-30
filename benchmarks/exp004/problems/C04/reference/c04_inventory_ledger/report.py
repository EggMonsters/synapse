"""Daily inventory report generation and formatting."""

from __future__ import annotations

from collections.abc import Iterable

from .ledger import InventoryLedger
from .models import DailyReport, InventoryEvent


def build_daily_report(events: Iterable[InventoryEvent]) -> DailyReport:
    """Aggregate an iterable of inventory events into a sorted `DailyReport`."""
    ledger = InventoryLedger()
    ledger.apply_all(events)
    return DailyReport(
        items=ledger.summaries(),
        rejections=ledger.rejections(),
    )


def format_daily_report(report: DailyReport) -> dict[str, object]:
    """Convert a `DailyReport` into a JSON-serializable dictionary."""
    if not isinstance(report, DailyReport):
        raise TypeError(f"report must be DailyReport, got {type(report).__name__}")

    return {
        "items": [
            {
                "sku": item.sku,
                "ending_balance": item.ending_balance,
                "total_in": item.total_in,
                "total_out": item.total_out,
                "accepted_count": item.accepted_count,
                "rejected_count": item.rejected_count,
            }
            for item in report.items
        ],
        "rejections": [
            {
                "event_id": rej.event_id,
                "sku": rej.sku,
                "delta": rej.delta,
                "reason": rej.reason,
            }
            for rej in report.rejections
        ],
    }
