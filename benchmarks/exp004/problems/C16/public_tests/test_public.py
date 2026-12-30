"""Public contract tests for c16_summary_cli."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from c16_summary_cli.cli import main
from c16_summary_cli.formatter import build_summary, summarize_text
from c16_summary_cli.parser import Record, parse_records


class TestPublicSummaryCLI(unittest.TestCase):
    def test_parse_and_build_summary_basic(self) -> None:
        records = parse_records("books,15\ntools,25\nbooks,10\n")
        self.assertEqual(
            records,
            [
                Record(category="books", amount=15),
                Record(category="tools", amount=25),
                Record(category="books", amount=10),
            ],
        )
        summary = build_summary(records)
        self.assertEqual(
            summary,
            {
                "by_category": {"books": 25, "tools": 25},
                "total_amount": 50,
                "total_count": 3,
            },
        )

    def test_pipe_and_file_inputs_produce_identical_output(self) -> None:
        sample = "alpha,10\nbeta,5\nalpha,2\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sample.txt"
            path.write_text(sample, encoding="utf-8")

            pipe_out, pipe_err = io.StringIO(), io.StringIO()
            pipe_rc = main([], stdin=io.StringIO(sample), stdout=pipe_out, stderr=pipe_err)

            file_out, file_err = io.StringIO(), io.StringIO()
            file_rc = main(["--file", str(path)], stdin=io.StringIO(""), stdout=file_out, stderr=file_err)

        self.assertEqual(pipe_rc, 0)
        self.assertEqual(file_rc, 0)
        self.assertEqual(pipe_err.getvalue(), "")
        self.assertEqual(file_err.getvalue(), "")
        self.assertEqual(pipe_out.getvalue(), file_out.getvalue())
        self.assertTrue(pipe_out.getvalue().endswith("\n"))
        self.assertFalse(pipe_out.getvalue().endswith("\n\n"))

    def test_summarize_text_valid_json(self) -> None:
        rendered = summarize_text("ops,7\n")
        self.assertEqual(json.loads(rendered), {"by_category": {"ops": 7}, "total_amount": 7, "total_count": 1})


if __name__ == "__main__":
    unittest.main()
