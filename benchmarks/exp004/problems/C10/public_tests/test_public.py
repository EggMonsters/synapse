"""Public tests for c10_visit_report."""

from __future__ import annotations

import json
import unittest

from c10_visit_report import build_visit_report_json


class TestVisitReportPublic(unittest.TestCase):
    def test_multi_channel_aggregation_to_json(self) -> None:
        sources = {
            "web": [
                {"event_id": "e1", "visitor_id": "u1", "timestamp": "2025-04-01T10:00:00Z"},
                {"event_id": "e2", "visitor_id": "u2", "timestamp": "2025-04-01T11:00:00+00:00"},
            ],
            "app": [
                {"event_id": "e3", "visitor_id": "u1", "timestamp": "2025-04-01T12:00:00+00:00"},
            ],
        }
        payload = json.loads(build_visit_report_json(sources))
        self.assertEqual(payload["total_valid"], 3)
        self.assertEqual(payload["invalid_count"], 0)
        self.assertEqual(payload["duplicate_count"], 0)
        self.assertEqual(
            payload["days"],
            [
                {
                    "date": "2025-04-01",
                    "total_visits": 3,
                    "unique_visitors": 2,
                    "by_channel": {"app": 1, "web": 2},
                }
            ],
        )

    def test_cross_source_duplicate_event_id_deduplicated(self) -> None:
        sources = {
            "web": [
                {"event_id": "dup-1", "visitor_id": "u1", "timestamp": "2025-04-02T09:00:00Z"},
            ],
            "mobile": [
                {"event_id": "dup-1", "visitor_id": "u999", "timestamp": "2025-04-02T09:05:00Z"},
            ],
        }
        payload = json.loads(build_visit_report_json(sources))
        self.assertEqual(payload["total_valid"], 1)
        self.assertEqual(payload["duplicate_count"], 1)
        self.assertEqual(payload["days"][0]["by_channel"], {"web": 1})
        self.assertEqual(payload["days"][0]["unique_visitors"], 1)

    def test_invalid_record_filtered_and_counted(self) -> None:
        sources = {
            "web": [
                {"event_id": "", "visitor_id": "u1", "timestamp": "2025-04-03T08:00:00Z"},
                {"event_id": "ok-1", "visitor_id": "u1", "timestamp": "2025-04-03T08:00:00Z"},
            ],
        }
        payload = json.loads(build_visit_report_json(sources))
        self.assertEqual(payload["total_valid"], 1)
        self.assertEqual(payload["invalid_count"], 1)
        self.assertEqual(payload["days"][0]["total_visits"], 1)


if __name__ == "__main__":
    unittest.main()
