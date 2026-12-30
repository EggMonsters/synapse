"""Hidden tests for c01_task_counter."""

from __future__ import annotations

import unittest

from c01_task_counter import (
    ParsedTask,
    count_tasks,
    count_tasks_from_text,
    parse_task_line,
)


class TestTaskCounterHidden(unittest.TestCase):
    def test_empty_group_or_empty_name_are_invalid_and_excluded(self) -> None:
        lines = [
            ": task without group",
            "   : still no group",
            "ops:",
            "ops:   \t  ",
            ":",
            "  :  ",
            "",
            "   ",
        ]
        for line in lines:
            self.assertIsNone(parse_task_line(line))

        report = count_tasks(lines)
        self.assertEqual(report.counts, {})
        self.assertEqual(report.invalid_count, len(lines))
        self.assertEqual(report.total_count, len(lines))

    def test_additional_colons_in_task_name_are_preserved(self) -> None:
        parsed = parse_task_line("  Auth : oauth:v2:token:refresh  ")
        self.assertEqual(
            parsed,
            ParsedTask(group="auth", name="oauth:v2:token:refresh"),
        )
        parsed_leading = parse_task_line("db: :memory:init")
        self.assertEqual(parsed_leading, ParsedTask(group="db", name=":memory:init"))

    def test_group_lowercased_while_task_name_case_preserved(self) -> None:
        parsed = parse_task_line("InfraOps : MigrateDB-V2")
        self.assertEqual(parsed, ParsedTask(group="infraops", name="MigrateDB-V2"))

        report = count_tasks(["InfraOps: A", "INFRAOPS: B", "infraops : C"])
        self.assertEqual(report.counts, {"infraops": 3})
        self.assertEqual(list(report.counts.keys()), ["infraops"])

    def test_total_conservation_across_mixed_stream(self) -> None:
        lines = (
            item
            for item in [
                "alpha: one",
                "ALPHA : two:three",
                ": missing group",
                "beta:",
                "no_colon_here",
                "Beta : four",
                "   ",
                "gamma\t:\t five",
                "gamma: six:seven:eight",
            ]
        )
        report = count_tasks(lines)
        self.assertEqual(report.counts, {"alpha": 2, "beta": 1, "gamma": 2})
        self.assertEqual(report.invalid_count, 4)
        self.assertEqual(report.total_count, 9)
        self.assertEqual(
            sum(report.counts.values()) + report.invalid_count,
            report.total_count,
        )

    def test_empty_inputs(self) -> None:
        empty_iter = count_tasks([])
        self.assertEqual(empty_iter.counts, {})
        self.assertEqual(empty_iter.invalid_count, 0)
        self.assertEqual(empty_iter.total_count, 0)

        empty_text = count_tasks_from_text("")
        self.assertEqual(empty_text.counts, {})
        self.assertEqual(empty_text.invalid_count, 0)
        self.assertEqual(empty_text.total_count, 0)

    def test_unicode_and_internal_whitespace_preserved(self) -> None:
        parsed = parse_task_line("  数据组 : 清洗:日志 批次 1  ")
        self.assertEqual(parsed, ParsedTask(group="数据组", name="清洗:日志 批次 1"))

        report = count_tasks_from_text("后端: 接口:鉴权\r\n 后端 : 性能压测\n\n无冒号")
        self.assertEqual(report.counts, {"后端": 2})
        self.assertEqual(report.invalid_count, 2)
        self.assertEqual(report.total_count, 4)

    def test_type_validation_errors(self) -> None:
        with self.assertRaises(TypeError):
            parse_task_line(123)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            count_tasks("ops: deploy")
        with self.assertRaises(TypeError):
            count_tasks(b"ops: deploy")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            count_tasks(["ops: ok", None])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            count_tasks_from_text(None)  # type: ignore[arg-type]

    def test_input_list_not_mutated_and_keys_sorted(self) -> None:
        raw = ["Zeta: 1", "alpha: 2", "Middle: 3", "bad"]
        snapshot = list(raw)
        report = count_tasks(raw)
        self.assertEqual(raw, snapshot)
        self.assertEqual(list(report.counts.keys()), ["alpha", "middle", "zeta"])


if __name__ == "__main__":
    unittest.main()
