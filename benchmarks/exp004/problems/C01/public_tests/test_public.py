"""Public tests for c01_task_counter."""

from __future__ import annotations

import unittest

from c01_task_counter import (
    ParsedTask,
    TaskCountReport,
    count_tasks,
    count_tasks_from_text,
    parse_task_line,
)


class TestTaskCounterPublic(unittest.TestCase):
    def test_parse_trims_around_colon_and_lowercases_group(self) -> None:
        parsed = parse_task_line("  Backend : Build API  ")
        self.assertEqual(parsed, ParsedTask(group="backend", name="Build API"))

    def test_count_tasks_merges_case_insensitive_groups(self) -> None:
        lines = [
            "Ops: deploy",
            "OPS : restart",
            "dev: fix bug",
        ]
        report = count_tasks(lines)
        self.assertEqual(
            report,
            TaskCountReport(
                counts={"dev": 1, "ops": 2},
                invalid_count=0,
                total_count=3,
            ),
        )

    def test_count_tasks_separates_invalid_lines(self) -> None:
        lines = [
            "qa: smoke test",
            "missing_colon",
            "QA: regression",
        ]
        report = count_tasks(lines)
        self.assertEqual(report.counts, {"qa": 2})
        self.assertEqual(report.invalid_count, 1)
        self.assertEqual(report.total_count, 3)

    def test_count_tasks_from_text_basic(self) -> None:
        text = "Design: wireframe\nDESIGN : review\nbad line\n"
        report = count_tasks_from_text(text)
        self.assertEqual(report.counts, {"design": 2})
        self.assertEqual(report.invalid_count, 1)
        self.assertEqual(report.total_count, 3)


if __name__ == "__main__":
    unittest.main()
