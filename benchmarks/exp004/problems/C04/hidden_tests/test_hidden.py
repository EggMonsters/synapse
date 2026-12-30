"""Hidden tests for c04_inventory_ledger."""

from __future__ import annotations

import json
import unittest

from c04_inventory_ledger import (
    REASON_DUPLICATE_EVENT_ID,
    REASON_NEGATIVE_INVENTORY,
    DailyReport,
    InventoryEvent,
    InventoryLedger,
    ItemDailySummary,
    RejectedEvent,
    build_daily_report,
    format_daily_report,
    validate_event,
)


class TestInventoryLedgerHidden(unittest.TestCase):
    def test_negative_inventory_rejection_still_consumes_event_id(self) -> None:
        events = [
            InventoryEvent("evt-1", "APPLE", -3),   # rejected: negative, consumes evt-1
            InventoryEvent("evt-1", "APPLE", 10),   # rejected: duplicate_event_id
            InventoryEvent("evt-2", "APPLE", 4),    # accepted
            InventoryEvent("evt-1", "BANANA", 8),   # rejected: cross-SKU duplicate_event_id
        ]
        report = build_daily_report(events)
        self.assertEqual(
            report.items,
            (
                ItemDailySummary("APPLE", 4, 4, 0, 1, 2),
                ItemDailySummary("BANANA", 0, 0, 0, 0, 1),
            ),
        )
        self.assertEqual(
            report.rejections,
            (
                RejectedEvent("evt-1", "APPLE", -3, REASON_NEGATIVE_INVENTORY),
                RejectedEvent("evt-1", "APPLE", 10, REASON_DUPLICATE_EVENT_ID),
                RejectedEvent("evt-1", "BANANA", 8, REASON_DUPLICATE_EVENT_ID),
            ),
        )

    def test_cross_sku_duplicate_event_id_keeps_first_event_only(self) -> None:
        ledger = InventoryLedger()
        self.assertTrue(ledger.apply(InventoryEvent("global-99", "ZEBRA", 6)))
        self.assertFalse(ledger.apply(InventoryEvent("global-99", "ALPHA", 20)))

        self.assertTrue(ledger.has_seen_event_id("global-99"))
        self.assertEqual(ledger.balance_of("ZEBRA"), 6)
        self.assertEqual(ledger.balance_of("ALPHA"), 0)
        self.assertEqual(
            ledger.rejections(),
            (RejectedEvent("global-99", "ALPHA", 20, REASON_DUPLICATE_EVENT_ID),),
        )
        self.assertEqual([s.sku for s in ledger.summaries()], ["ALPHA", "ZEBRA"])

    def test_empty_input_produces_empty_report(self) -> None:
        report = build_daily_report([])
        self.assertEqual(report, DailyReport(items=(), rejections=()))
        formatted = format_daily_report(report)
        self.assertEqual(formatted, {"items": [], "rejections": []})
        # Ensure JSON serializability
        self.assertEqual(json.loads(json.dumps(formatted)), formatted)

    def test_zero_delta_and_exact_zero_balance_are_allowed(self) -> None:
        events = [
            InventoryEvent("e1", "ITEM", 0),
            InventoryEvent("e2", "ITEM", 5),
            InventoryEvent("e3", "ITEM", -5),
            InventoryEvent("e4", "ITEM", -1),  # rejected: would go to -1
            InventoryEvent("e5", "ITEM", 0),   # accepted at balance 0
        ]
        report = build_daily_report(events)
        self.assertEqual(
            report.items,
            (ItemDailySummary("ITEM", 0, 5, 5, 4, 1),),
        )
        self.assertEqual(
            report.rejections,
            (RejectedEvent("e4", "ITEM", -1, REASON_NEGATIVE_INVENTORY),),
        )

    def test_validation_errors_do_not_consume_event_id_or_mutate_state(self) -> None:
        ledger = InventoryLedger()
        self.assertTrue(ledger.apply(InventoryEvent("ok-1", "SKU-1", 3)))

        with self.assertRaises(TypeError):
            ledger.apply(InventoryEvent("bad-bool", "SKU-1", True))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ledger.apply(InventoryEvent("bad-bool-2", "SKU-1", False))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ledger.apply(InventoryEvent("   ", "SKU-1", 1))
        with self.assertRaises(ValueError):
            ledger.apply(InventoryEvent("bad-sku", "", 1))

        self.assertFalse(ledger.has_seen_event_id("bad-bool"))
        self.assertFalse(ledger.has_seen_event_id("bad-sku"))
        self.assertEqual(ledger.balance_of("SKU-1"), 3)
        self.assertEqual(ledger.rejections(), ())

    def test_type_checks_on_api_boundaries(self) -> None:
        with self.assertRaises(TypeError):
            validate_event("not-an-event")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            validate_event(InventoryEvent(123, "SKU", 1))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            validate_event(InventoryEvent("e1", 456, 1))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            build_daily_report("not-events")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            format_daily_report({"items": []})  # type: ignore[arg-type]

        ledger = InventoryLedger()
        with self.assertRaises(TypeError):
            ledger.balance_of(123)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ledger.has_seen_event_id(None)  # type: ignore[arg-type]

    def test_generator_stream_and_unseen_sku_balance(self) -> None:
        ledger = InventoryLedger()
        self.assertEqual(ledger.balance_of("UNKNOWN"), 0)

        stream = (
            InventoryEvent(f"id-{i}", sku, delta)
            for i, (sku, delta) in enumerate(
                [("C", 10), ("A", 2), ("B", 5), ("C", -4), ("A", -3), ("B", 1)]
            )
        )
        report = build_daily_report(stream)
        self.assertEqual([item.sku for item in report.items], ["A", "B", "C"])
        self.assertEqual([item.ending_balance for item in report.items], [2, 6, 6])
        self.assertEqual(len(report.rejections), 1)
        self.assertEqual(report.rejections[0].event_id, "id-4")
        self.assertEqual(report.rejections[0].reason, REASON_NEGATIVE_INVENTORY)


if __name__ == "__main__":
    unittest.main()
