"""Public tests for c04_inventory_ledger."""

from __future__ import annotations

import unittest

from c04_inventory_ledger import (
    REASON_DUPLICATE_EVENT_ID,
    REASON_NEGATIVE_INVENTORY,
    InventoryEvent,
    ItemDailySummary,
    RejectedEvent,
    build_daily_report,
    format_daily_report,
)


class TestInventoryLedgerPublic(unittest.TestCase):
    def test_aggregates_and_sorts_by_sku(self) -> None:
        events = [
            InventoryEvent("e1", "SKU-B", 10),
            InventoryEvent("e2", "SKU-A", 5),
            InventoryEvent("e3", "SKU-B", -3),
        ]
        report = build_daily_report(events)
        self.assertEqual(
            report.items,
            (
                ItemDailySummary("SKU-A", 5, 5, 0, 1, 0),
                ItemDailySummary("SKU-B", 7, 10, 3, 2, 0),
            ),
        )
        self.assertEqual(report.rejections, ())

    def test_deduplicates_same_event_id(self) -> None:
        events = [
            InventoryEvent("e1", "SKU-A", 10),
            InventoryEvent("e1", "SKU-A", 5),
        ]
        report = build_daily_report(events)
        self.assertEqual(report.items[0].ending_balance, 10)
        self.assertEqual(report.items[0].accepted_count, 1)
        self.assertEqual(report.items[0].rejected_count, 1)
        self.assertEqual(
            report.rejections,
            (RejectedEvent("e1", "SKU-A", 5, REASON_DUPLICATE_EVENT_ID),),
        )

    def test_rejects_negative_inventory_event(self) -> None:
        events = [
            InventoryEvent("e1", "SKU-A", 2),
            InventoryEvent("e2", "SKU-A", -5),
        ]
        report = build_daily_report(events)
        self.assertEqual(report.items[0].ending_balance, 2)
        self.assertEqual(
            report.rejections,
            (RejectedEvent("e2", "SKU-A", -5, REASON_NEGATIVE_INVENTORY),),
        )

    def test_format_daily_report_structure(self) -> None:
        report = build_daily_report([InventoryEvent("e1", "SKU-A", 4)])
        payload = format_daily_report(report)
        self.assertEqual(
            payload,
            {
                "items": [
                    {
                        "sku": "SKU-A",
                        "ending_balance": 4,
                        "total_in": 4,
                        "total_out": 0,
                        "accepted_count": 1,
                        "rejected_count": 0,
                    }
                ],
                "rejections": [],
            },
        )


if __name__ == "__main__":
    unittest.main()
