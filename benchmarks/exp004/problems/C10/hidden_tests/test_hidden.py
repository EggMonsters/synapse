"""Hidden tests for c10_visit_report."""

from __future__ import annotations

import json
import unittest

from c10_visit_report import (
    aggregate_report,
    build_visit_report_json,
    ingest_sources,
    parse_utc_timestamp,
)


class TestVisitReportHidden(unittest.TestCase):
    def test_cross_day_utc_boundary_attribution(self) -> None:
        sources = {
            "us_west": [
                # 2025-03-01 23:30 -02:00 -> 2025-03-02 01:30 UTC
                {"event_id": "e-next", "visitor_id": "u1", "timestamp": "2025-03-01T23:30:00-02:00"},
            ],
            "asia": [
                # 2025-03-02 01:00 +08:00 -> 2025-03-01 17:00 UTC
                {"event_id": "e-prev", "visitor_id": "u2", "timestamp": "2025-03-02T01:00:00+08:00"},
            ],
        }
        payload = json.loads(build_visit_report_json(sources))
        self.assertEqual(
            payload["days"],
            [
                {
                    "date": "2025-03-01",
                    "total_visits": 1,
                    "unique_visitors": 1,
                    "by_channel": {"asia": 1},
                },
                {
                    "date": "2025-03-02",
                    "total_visits": 1,
                    "unique_visitors": 1,
                    "by_channel": {"us_west": 1},
                },
            ],
        )

    def test_naive_timestamp_without_timezone_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_utc_timestamp("2025-03-01T12:00:00")
        with self.assertRaises(ValueError):
            parse_utc_timestamp("2025-03-01")

        sources = {
            "web": [
                {"event_id": "naive-1", "visitor_id": "u1", "timestamp": "2025-03-01T12:00:00"},
                {"event_id": "good-1", "visitor_id": "u2", "timestamp": "2025-03-01T12:00:00+00:00"},
            ]
        }
        payload = json.loads(build_visit_report_json(sources))
        self.assertEqual(payload["invalid_count"], 1)
        self.assertEqual(payload["total_valid"], 1)
        self.assertEqual(payload["days"][0]["unique_visitors"], 1)

    def test_invalid_record_does_not_claim_event_id_first_valid_wins(self) -> None:
        sources = [
            (
                "web",
                [
                    # Invalid timestamp (naive), must NOT reserve "evt-42"
                    {"event_id": "evt-42", "visitor_id": "bad_u", "timestamp": "2025-05-01T08:00:00"},
                ],
            ),
            (
                "app",
                [
                    # First VALID occurrence of "evt-42" -> accepted!
                    {"event_id": "evt-42", "visitor_id": "good_u", "timestamp": "2025-05-01T08:00:00+00:00"},
                ],
            ),
            (
                "partner",
                [
                    # Second valid occurrence -> duplicate!
                    {"event_id": "evt-42", "visitor_id": "other_u", "timestamp": "2025-05-02T08:00:00+00:00"},
                ],
            ),
        ]
        ingest = ingest_sources(sources)
        self.assertEqual(ingest.invalid_count, 1)
        self.assertEqual(ingest.duplicate_count, 1)
        self.assertEqual(len(ingest.events), 1)
        self.assertEqual(ingest.events[0].channel, "app")
        self.assertEqual(ingest.events[0].visitor_id, "good_u")

        report = aggregate_report(ingest)
        self.assertEqual(report.total_valid, 1)
        self.assertEqual(len(report.days), 1)
        self.assertEqual(report.days[0].date, "2025-05-01")
        self.assertEqual(report.days[0].by_channel, {"app": 1})

    def test_invalid_count_and_unique_visitors_strictly_separated(self) -> None:
        sources = {
            "web": [
                "not-a-mapping",
                {"event_id": "bad1", "visitor_id": "ghost_1", "timestamp": "not-a-date"},
                {"event_id": "bad2", "visitor_id": "", "timestamp": "2025-06-01T00:00:00Z"},
                {"event_id": "ok1", "visitor_id": "u1", "timestamp": "2025-06-01T01:00:00Z"},
                {"event_id": "ok2", "visitor_id": "u1", "timestamp": "2025-06-01T02:00:00Z"},
                {"event_id": "ok3", "visitor_id": "u2", "timestamp": "2025-06-01T03:00:00Z"},
            ]
        }
        payload = json.loads(build_visit_report_json(sources))
        self.assertEqual(payload["invalid_count"], 3)
        self.assertEqual(payload["total_valid"], 3)
        self.assertEqual(payload["duplicate_count"], 0)
        self.assertEqual(payload["days"][0]["total_visits"], 3)
        self.assertEqual(payload["days"][0]["unique_visitors"], 2)

    def test_rerun_produces_byte_identical_json(self) -> None:
        sources = {
            "zeta": [
                {"event_id": "e2", "visitor_id": "v2", "timestamp": "2025-07-02T05:00:00+02:00"},
                {"event_id": "e1", "visitor_id": "v1", "timestamp": "2025-07-01T23:00:00-03:00"},
            ],
            "alpha": [
                {"event_id": "e3", "visitor_id": "v1", "timestamp": "2025-07-02T01:00:00Z"},
            ],
        }
        out1 = build_visit_report_json(sources)
        out2 = build_visit_report_json(sources)
        self.assertEqual(out1, out2)
        self.assertTrue(out1.endswith("\n"))

    def test_empty_sources_and_explicit_record_channel_override(self) -> None:
        empty_payload = json.loads(build_visit_report_json({"web": [], "app": []}))
        self.assertEqual(
            empty_payload,
            {
                "days": [],
                "duplicate_count": 0,
                "invalid_count": 0,
                "total_valid": 0,
            },
        )

        override_sources = {
            "default_src": [
                {
                    "event_id": "e1",
                    "visitor_id": "u1",
                    "channel": "wechat",
                    "timestamp": "2025-08-01T00:00:00Z",
                }
            ]
        }
        payload = json.loads(build_visit_report_json(override_sources))
        self.assertEqual(payload["days"][0]["by_channel"], {"wechat": 1})


if __name__ == "__main__":
    unittest.main()
