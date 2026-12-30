"""Public tests for c07_csv_exporter."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from c07_csv_exporter import ExportError, ExportResult, export_csv, render_csv


class TestCsvExporterPublic(unittest.TestCase):
    def test_export_follows_header_order_and_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "users.csv"
            rows = [
                {"city": "上海", "id": 1, "name": "Alice"},
                {"name": "张伟", "id": 2, "city": "北京"},
            ]
            result = export_csv(out, ["id", "name", "city"], rows)
            self.assertIsInstance(result, ExportResult)
            self.assertEqual(result.path, out)
            self.assertEqual(result.row_count, 2)
            self.assertEqual(result.columns, ("id", "name", "city"))

            with out.open("r", encoding="utf-8", newline="") as f:
                parsed = list(csv.reader(f))
            self.assertEqual(
                parsed,
                [
                    ["id", "name", "city"],
                    ["1", "Alice", "上海"],
                    ["2", "张伟", "北京"],
                ],
            )

    def test_missing_fields_become_empty_strings(self) -> None:
        text = render_csv(
            ["id", "name", "note"],
            [{"id": 10}, {"id": 11, "name": "Bob", "note": None}],
        )
        self.assertEqual(text, "id,name,note\n10,,\n11,Bob,\n")

    def test_extra_field_raises_export_error(self) -> None:
        with self.assertRaises(ExportError):
            render_csv(
                ["id", "name"],
                [{"id": 1, "name": "ok"}, {"id": 2, "name": "bad", "extra": "boom"}],
            )


if __name__ == "__main__":
    unittest.main()
