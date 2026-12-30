"""Hidden tests for c07_csv_exporter."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from c07_csv_exporter import ExportError, ExportSchema, export_csv, normalize_row, render_csv


class TestCsvExporterHidden(unittest.TestCase):
    def test_quotes_newlines_and_commas_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "special.csv"
            rows = [
                {
                    "title": 'Say "Hello, world"',
                    "body": "line1\nline2, with \"quotes\"\nline3",
                    "tag": "a,b,c",
                }
            ]
            export_csv(out, ["title", "body", "tag"], rows)

            with out.open("r", encoding="utf-8", newline="") as f:
                parsed = list(csv.DictReader(f))
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]["title"], 'Say "Hello, world"')
            self.assertEqual(parsed[0]["body"], "line1\nline2, with \"quotes\"\nline3")
            self.assertEqual(parsed[0]["tag"], "a,b,c")

    def test_numeric_zero_and_false_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "zeros.csv"
            rows = [
                {"count": 0, "ratio": 0.0, "active": False, "note": ""},
            ]
            export_csv(out, ["count", "ratio", "active", "note"], rows)

            with out.open("r", encoding="utf-8", newline="") as f:
                parsed = list(csv.reader(f))
            self.assertEqual(
                parsed,
                [
                    ["count", "ratio", "active", "note"],
                    ["0", "0.0", "False", ""],
                ],
            )

    def test_empty_rows_still_writes_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "empty.csv"
            result = export_csv(out, ["a", "b", "c"], [])
            self.assertEqual(result.row_count, 0)
            self.assertEqual(out.read_text(encoding="utf-8"), "a,b,c\n")

    def test_failed_export_does_not_overwrite_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "existing.csv"
            original_content = "id,name\n99,original\n"
            out.write_text(original_content, encoding="utf-8")

            bad_rows = (
                row
                for row in [
                    {"id": 1, "name": "valid"},
                    {"id": 2, "name": "invalid", "unexpected": "x"},
                ]
            )
            with self.assertRaises(ExportError):
                export_csv(out, ["id", "name"], bad_rows)

            self.assertEqual(out.read_text(encoding="utf-8"), original_content)

    def test_failed_export_does_not_create_new_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nested" / "new.csv"
            with self.assertRaises(ExportError):
                export_csv(out, ["id"], [{"id": 1, "extra": 2}])
            self.assertFalse(out.exists())

    def test_invalid_headers_and_non_mapping_rows_rejected(self) -> None:
        with self.assertRaises(ExportError):
            render_csv([], [])
        with self.assertRaises(ExportError):
            render_csv("abc", [])  # type: ignore[arg-type]
        with self.assertRaises(ExportError):
            render_csv(["id", "id"], [])
        with self.assertRaises(ExportError):
            render_csv(["id", "   "], [])
        with self.assertRaises(ExportError):
            normalize_row(["not", "a", "mapping"], ["id"])  # type: ignore[arg-type]

    def test_schema_normalize_and_input_immutability(self) -> None:
        schema = ExportSchema(("k2", "k1", "k3"))
        source = {"k1": 0, "k2": "v"}
        row_out = schema.normalize(source)
        self.assertEqual(row_out, ["v", "0", ""])
        self.assertEqual(source, {"k1": 0, "k2": "v"})


if __name__ == "__main__":
    unittest.main()
