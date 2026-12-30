"""Hidden tests for c03_sliding_window."""

from __future__ import annotations

import io
import unittest

from c03_sliding_window import SlidingWindowCounter, run_cli


class TestSlidingWindowHidden(unittest.TestCase):
    def test_exact_left_boundary_expires(self) -> None:
        counter = SlidingWindowCounter(100)
        self.assertEqual(counter.record(1000), 1)
        # 1099 - 100 = 999 < 1000 -> event at 1000 is still inside (999, 1099]
        self.assertEqual(counter.record(1099), 2)
        # 1100 - 100 = 1000 -> event at 1000 is on left-open boundary and expires
        self.assertEqual(counter.record(1100), 2)
        self.assertEqual(counter.count(1199), 1)
        self.assertEqual(counter.count(1200), 0)

    def test_duplicate_timestamps_all_expire_together(self) -> None:
        counter = SlidingWindowCounter(10)
        self.assertEqual(counter.record(100), 1)
        self.assertEqual(counter.record(100), 2)
        self.assertEqual(counter.record(100), 3)
        self.assertEqual(counter.record(109), 4)
        self.assertEqual(counter.record(110), 2)  # all three at 100 expire

    def test_out_of_order_record_raises_and_preserves_state(self) -> None:
        counter = SlidingWindowCounter(100)
        self.assertEqual(counter.record(200), 1)
        self.assertEqual(counter.record(250), 2)

        with self.assertRaises(ValueError):
            counter.record(249)

        # State must be completely untouched after failed call
        self.assertEqual(counter.last_timestamp_ms, 250)
        self.assertEqual(counter.count(), 2)
        self.assertEqual(counter.record(250), 3)
        self.assertEqual(counter.record(300), 3)  # 200 expired, 250, 250, 300 remain

    def test_count_query_does_not_mutate_state_and_rejects_backwards(self) -> None:
        counter = SlidingWindowCounter(50)
        self.assertEqual(counter.count(), 0)
        self.assertEqual(counter.count(100), 0)
        self.assertIsNone(counter.last_timestamp_ms)

        counter.record(100)
        counter.record(120)
        # Querying far in the future must not advance last_timestamp_ms or evict stored events
        self.assertEqual(counter.count(1000), 0)
        self.assertEqual(counter.last_timestamp_ms, 120)
        self.assertEqual(counter.count(), 2)
        self.assertEqual(counter.record(130), 3)

        with self.assertRaises(ValueError):
            counter.count(129)
        self.assertEqual(counter.last_timestamp_ms, 130)
        self.assertEqual(counter.count(), 3)

    def test_non_positive_window_and_bool_type_checks(self) -> None:
        for bad_window in (0, -1, -500):
            with self.assertRaises(ValueError):
                SlidingWindowCounter(bad_window)

        with self.assertRaises(TypeError):
            SlidingWindowCounter(True)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            SlidingWindowCounter(False)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            SlidingWindowCounter(10.0)  # type: ignore[arg-type]

        counter = SlidingWindowCounter(10)
        with self.assertRaises(TypeError):
            counter.record(True)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            counter.count(False)  # type: ignore[arg-type]
        self.assertIsNone(counter.last_timestamp_ms)

    def test_cli_skips_blank_lines_and_handles_empty_stdin(self) -> None:
        stdin = io.StringIO("\n  \n10\n\n10\n20\n  \n")
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = run_cli(["--window-ms", "10"], stdin=stdin, stdout=stdout, stderr=stderr)
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), "1\n2\n1\n")
        self.assertEqual(stderr.getvalue(), "")

        empty_out = io.StringIO()
        empty_err = io.StringIO()
        self.assertEqual(
            run_cli(["--window-ms", "10"], stdin=io.StringIO(""), stdout=empty_out, stderr=empty_err),
            0,
        )
        self.assertEqual(empty_out.getvalue(), "")
        self.assertEqual(empty_err.getvalue(), "")

    def test_cli_errors_on_non_positive_window_bad_line_and_backwards_timestamp(self) -> None:
        # Non-positive window
        out1, err1 = io.StringIO(), io.StringIO()
        self.assertEqual(
            run_cli(["--window-ms", "-5"], stdin=io.StringIO("100\n"), stdout=out1, stderr=err1),
            2,
        )
        self.assertEqual(out1.getvalue(), "")
        self.assertNotEqual(err1.getvalue().strip(), "")

        # Out-of-order timestamp
        out2, err2 = io.StringIO(), io.StringIO()
        self.assertEqual(
            run_cli(["--window-ms", "50"], stdin=io.StringIO("100\n99\n110\n"), stdout=out2, stderr=err2),
            2,
        )
        self.assertEqual(out2.getvalue(), "1\n")
        self.assertNotEqual(err2.getvalue().strip(), "")

        # Malformed integer line
        out3, err3 = io.StringIO(), io.StringIO()
        self.assertEqual(
            run_cli(["--window-ms", "50"], stdin=io.StringIO("100\nabc\n"), stdout=out3, stderr=err3),
            2,
        )
        self.assertEqual(out3.getvalue(), "1\n")
        self.assertNotEqual(err3.getvalue().strip(), "")

        # Missing required flag
        out4, err4 = io.StringIO(), io.StringIO()
        self.assertEqual(run_cli([], stdin=io.StringIO(""), stdout=out4, stderr=err4), 2)
        self.assertNotEqual(err4.getvalue().strip(), "")

    def test_window_of_one_millisecond(self) -> None:
        counter = SlidingWindowCounter(1)
        self.assertEqual(counter.record(0), 1)
        self.assertEqual(counter.record(0), 2)
        self.assertEqual(counter.record(1), 1)


if __name__ == "__main__":
    unittest.main()
