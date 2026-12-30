"""Public contract tests for c19_batch_import."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from c19_batch_import.checkpoint import CheckpointStore
from c19_batch_import.pipeline import ImportPipeline
from c19_batch_import.reader import BatchReader
from c19_batch_import.sink import ImportSink, SinkWriteError
from c19_batch_import.validator import RecordValidator


class TestPublicBatchImport(unittest.TestCase):
    def test_single_clean_import_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "input.csv"
            src.write_text(
                "r1,books,10\nr2,tools,20\nbad_line\nr3,books,5\n",
                encoding="utf-8",
            )
            pipeline = ImportPipeline(
                BatchReader(src, batch_size=2),
                RecordValidator(),
                ImportSink(root / "sink.json"),
                CheckpointStore(root / "cp.json"),
            )
            summary = pipeline.run()
            self.assertEqual(summary.imported_count, 3)
            self.assertEqual(summary.invalid_count, 1)
            self.assertEqual(summary.total_amount, 35)
            self.assertEqual(summary.by_category, {"books": 15, "tools": 20})
            self.assertEqual(summary.last_committed_line, 4)
            self.assertTrue(summary.completed)

    def test_resume_after_mid_batch_failure_does_not_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "input.csv"
            src.write_text(
                "r1,alpha,10\nr2,alpha,20\nr3,beta,30\nr4,beta,40\n",
                encoding="utf-8",
            )
            sink_path = root / "sink.json"
            cp_path = root / "cp.json"

            failing_pipeline = ImportPipeline(
                BatchReader(src, batch_size=3),
                RecordValidator(),
                ImportSink(sink_path, fail_on_record_id="r2"),
                CheckpointStore(cp_path),
            )
            with self.assertRaises(SinkWriteError):
                failing_pipeline.run()

            resumed_pipeline = ImportPipeline(
                BatchReader(src, batch_size=3),
                RecordValidator(),
                ImportSink(sink_path),
                CheckpointStore(cp_path),
            )
            summary = resumed_pipeline.run()
            self.assertEqual(summary.imported_count, 4)
            self.assertEqual(summary.total_amount, 100)
            self.assertEqual(summary.by_category, {"alpha": 30, "beta": 70})

    def test_re_running_completed_import_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "input.csv"
            src.write_text("r1,ops,12\nr2,ops,8\n", encoding="utf-8")
            pipeline = ImportPipeline(
                BatchReader(src, batch_size=2),
                RecordValidator(),
                ImportSink(root / "sink.json"),
                CheckpointStore(root / "cp.json"),
            )
            first = pipeline.run()
            second = pipeline.run()
            self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
