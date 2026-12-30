"""Public tests for c03_sliding_window."""

from __future__ import annotations

import io
import unittest

from c03_sliding_window import SlidingWindowCounter, run_cli


class TestSlidingWindowPublic(unittest.TestCase):
    def test_basic_recording_and_expiry(self) -> None:
        counter = SlidingWindowCounter(100)
        self.assertEqual(counter.record(1000), 1)
        self.assertEqual(counter.record(1050), 2)
        self.assertEqual(counter.record(1120), 2)
        self.assertEqual(counter.count(), 2)
        self.assertEqual(counter.last_timestamp_ms, 1120)

    def test_equal_timestamps_count_as_separate_events(self) -> None:
        counter = SlidingWindowCounter(50)
        self.assertEqual(counter.record(500), 1)
        self.assertEqual(counter.record(500), 2)
        self.assertEqual(counter.record(500), 3)

    def test_cli_processes_monotonic_stream(self) -> None:
        stdin = io.StringIO("100\n120\n200\n")
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = run_cli(["--window-ms", "100"], stdin=stdin, stdout=stdout, stderr=stderr)
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), "1\n2\n2\n")
        self.assertEqual(stderr.getvalue(), "")

    def test_non_positive_window_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SlidingWindowCounter(0)


if __name__ == "__main__":
    unittest.main()
