"""Public tests for c02_schedule_gaps."""

from __future__ import annotations

import unittest

from c02_schedule_gaps import clip_and_merge, find_free_gaps, validate_interval


class TestScheduleGapsPublic(unittest.TestCase):
    def test_basic_gaps_within_business_hours(self) -> None:
        gaps = find_free_gaps((9, 17), [(10, 12), (14, 15)])
        self.assertEqual(gaps, [(9, 10), (12, 14), (15, 17)])

    def test_clips_busy_intervals_extending_outside_business_hours(self) -> None:
        gaps = find_free_gaps((9, 17), [(7, 10), (16, 20)])
        self.assertEqual(gaps, [(10, 16)])

    def test_no_busy_intervals_returns_full_business_hours(self) -> None:
        self.assertEqual(find_free_gaps((540, 1020), []), [(540, 1020)])

    def test_clip_and_merge_combines_overlapping_spans(self) -> None:
        merged = clip_and_merge([(10, 13), (12, 15)], (9, 17))
        self.assertEqual(merged, [(10, 15)])
        self.assertEqual(validate_interval((9, 17)), (9, 17))


if __name__ == "__main__":
    unittest.main()
