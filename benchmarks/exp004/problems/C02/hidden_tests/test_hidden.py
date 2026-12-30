"""Hidden tests for c02_schedule_gaps."""

from __future__ import annotations

import unittest

from c02_schedule_gaps import clip_and_merge, find_free_gaps, validate_interval


class TestScheduleGapsHidden(unittest.TestCase):
    def test_unsorted_input_is_handled_without_mutation(self) -> None:
        busy = [(15, 16), (10, 11), (13, 14), (8, 9)]
        original = list(busy)
        gaps = find_free_gaps((9, 17), busy)
        self.assertEqual(busy, original)
        self.assertEqual(gaps, [(9, 10), (11, 13), (14, 15), (16, 17)])

    def test_overlapping_and_adjacent_busy_produce_no_phantom_gaps(self) -> None:
        busy = [
            (10, 12),
            (12, 14),  # adjacent
            (11, 13),  # nested overlap
            (14, 15),  # adjacent again
            (14, 16),  # extending overlap
        ]
        self.assertEqual(clip_and_merge(busy, (9, 17)), [(10, 16)])
        self.assertEqual(find_free_gaps((9, 17), busy), [(9, 10), (16, 17)])

    def test_full_day_coverage_returns_empty_list(self) -> None:
        self.assertEqual(find_free_gaps((9, 17), [(9, 17)]), [])
        self.assertEqual(find_free_gaps((9, 17), [(8, 18)]), [])
        self.assertEqual(
            find_free_gaps((9, 17), [(12, 17), (8, 12)]),
            [],
        )
        self.assertEqual(
            find_free_gaps((9, 17), [(9, 11), (11, 14), (13, 17)]),
            [],
        )

    def test_reversed_intervals_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            validate_interval((12, 10))
        with self.assertRaises(ValueError):
            find_free_gaps((17, 9), [])
        with self.assertRaises(ValueError):
            find_free_gaps((9, 17), [(11, 10)])
        # Even a reversed interval completely outside business hours must fail.
        with self.assertRaises(ValueError):
            find_free_gaps((9, 17), [(22, 20)])

    def test_empty_intervals_and_boundary_touching(self) -> None:
        # Empty business hours yields no gaps.
        self.assertEqual(find_free_gaps((9, 9), [(8, 10)]), [])
        # Zero-length busy interval does not split a free gap.
        self.assertEqual(find_free_gaps((9, 17), [(12, 12)]), [(9, 17)])
        # Busy intervals touching only boundaries [7, 9) and [17, 19) occupy no open time.
        self.assertEqual(find_free_gaps((9, 17), [(7, 9), (17, 19)]), [(9, 17)])
        with self.assertRaises(ValueError):
            validate_interval((10, 10), allow_empty=False)
        self.assertEqual(validate_interval((10, 10), allow_empty=True), (10, 10))

    def test_bool_and_invalid_types_rejected(self) -> None:
        with self.assertRaises(TypeError):
            validate_interval((False, 10))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            validate_interval((9, True))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            find_free_gaps((9, 17), [(False, True)])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            find_free_gaps((9, 17), [(9.5, 10)])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            find_free_gaps([9, 17], [])  # type: ignore[arg-type]

    def test_generator_input_and_negative_or_large_coordinates(self) -> None:
        gen = ((s, e) for s, e in [(20, 30), (-5, 5), (10, 20)])
        self.assertEqual(find_free_gaps((0, 40), gen), [(5, 10), (30, 40)])


if __name__ == "__main__":
    unittest.main()
