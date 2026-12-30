"""Hidden verification tests for c19_batch_import."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from c19_batch_import.checkpoint import Checkpoint, CheckpointStore
from c19_batch_import.pipeline import ImportPipeline
from c19_batch_import.reader import BatchReader
from c19_batch_import.sink import ImportSink, SinkWriteError
from c19_batch_import.validator import RecordValidator


SAMPLE_CONTENT = "\n".join(
    [
        "r1,食品,10",
        "bad_row_1",
        "r2,图书,25",
        "r3,食品,15",
        "r4,日用,-3",
        "r5,图书,30",
        "r6,食品,20",
        "missing_fields",
        "r7,日用,5",
    ]
) + "\n"


class TestHiddenBatchImport(unittest.TestCase):
    def _run_clean_baseline(self, root: Path, batch_size: int = 3) -> tuple[object, list, list]:
        src = root / "baseline.csv"
        src.write_text(SAMPLE_CONTENT, encoding="utf-8")
        sink = ImportSink(root / "base_sink.json")
        cp = CheckpointStore(root / "base_cp.json")
        summary = ImportPipeline(BatchReader(src, batch_size=batch_size), RecordValidator(), sink, cp).run()
        return summary, sink.load_records(), sink.load_invalid_lines()

    def test_mid_batch_failure_recovery_matches_single_pass_exactly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_summary, base_records, base_invalid = self._run_clean_baseline(root, batch_size=3)

            src = root / "input.csv"
            src.write_text(SAMPLE_CONTENT, encoding="utf-8")
            sink_path = root / "sink.json"
            cp_path = root / "cp.json"

            # Fail mid-way in batch 2 (lines 4, 5, 6 -> r3, invalid r4, r5)
            p1 = ImportPipeline(
                BatchReader(src, batch_size=3),
                RecordValidator(),
                ImportSink(sink_path, fail_on_record_id="r5"),
                CheckpointStore(cp_path),
            )
            with self.assertRaises(SinkWriteError):
                p1.run()

            # Checkpoint must remain at batch 1 end (line 3) and never exceed committed data
            cp_after_fail = CheckpointStore(cp_path).load()
            sink_after_fail = ImportSink(sink_path)
            self.assertEqual(cp_after_fail.last_committed_line, 3)
            self.assertFalse(cp_after_fail.completed)
            self.assertLessEqual(cp_after_fail.last_committed_line, sink_after_fail.max_committed_line())
            self.assertEqual(sink_after_fail.max_committed_line(), 3)

            # Resume and complete
            sink_resume = ImportSink(sink_path)
            p2 = ImportPipeline(
                BatchReader(src, batch_size=3),
                RecordValidator(),
                sink_resume,
                CheckpointStore(cp_path),
            )
            resumed_summary = p2.run()
            self.assertEqual(resumed_summary, base_summary)
            self.assertEqual(sink_resume.load_records(), base_records)
            self.assertEqual(sink_resume.load_invalid_lines(), base_invalid)

    def test_bad_lines_in_failed_batch_are_counted_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "bad_mix.csv"
            src.write_text(
                "r1,cat,10\ncorrupt_1\ncorrupt_2\nr2,cat,20\nr3,cat,30\n",
                encoding="utf-8",
            )
            sink_path = root / "sink.json"
            cp_path = root / "cp.json"

            # All 5 lines in one batch; fail on r2 after bad lines were validated
            with self.assertRaises(SinkWriteError):
                ImportPipeline(
                    BatchReader(src, batch_size=5),
                    RecordValidator(),
                    ImportSink(sink_path, fail_on_record_id="r2"),
                    CheckpointStore(cp_path),
                ).run()

            sink_ok = ImportSink(sink_path)
            summary = ImportPipeline(
                BatchReader(src, batch_size=5),
                RecordValidator(),
                sink_ok,
                CheckpointStore(cp_path),
            ).run()

            self.assertEqual(summary.imported_count, 3)
            self.assertEqual(summary.invalid_count, 2)
            self.assertEqual(summary.total_amount, 60)
            self.assertEqual([b.line_no for b in sink_ok.load_invalid_lines()], [2, 3])

    def test_commit_flush_failure_does_not_advance_checkpoint_past_committed_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "flush_fail.csv"
            src.write_text("r1,a,10\nr2,a,20\nr3,b,30\nr4,b,40\n", encoding="utf-8")
            sink_path = root / "sink.json"
            cp_path = root / "cp.json"

            with self.assertRaises(SinkWriteError):
                ImportPipeline(
                    BatchReader(src, batch_size=2),
                    RecordValidator(),
                    ImportSink(sink_path, fail_on_commit=True),
                    CheckpointStore(cp_path),
                ).run()

            cp_state = CheckpointStore(cp_path).load()
            sink_state = ImportSink(sink_path)
            self.assertEqual(cp_state.last_committed_line, 0)
            self.assertEqual(sink_state.max_committed_line(), 0)
            self.assertLessEqual(cp_state.last_committed_line, sink_state.max_committed_line())

            # Resume cleanly
            summary = ImportPipeline(
                BatchReader(src, batch_size=2),
                RecordValidator(),
                ImportSink(sink_path),
                CheckpointStore(cp_path),
            ).run()
            self.assertEqual(summary.imported_count, 4)
            self.assertEqual(summary.total_amount, 100)
            self.assertEqual(summary.last_committed_line, 4)

    def test_crash_between_sink_commit_and_checkpoint_save_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "lagging_cp.csv"
            src.write_text("r1,a,5\nbad\nr2,a,7\nr3,b,8\n", encoding="utf-8")
            sink_path = root / "sink.json"
            cp_path = root / "cp.json"

            # First run succeeds completely
            sink = ImportSink(sink_path)
            cp_store = CheckpointStore(cp_path)
            full_summary = ImportPipeline(
                BatchReader(src, batch_size=2),
                RecordValidator(),
                sink,
                cp_store,
            ).run()

            # Simulate crash where checkpoint fell behind already committed batch 2
            cp_store.save(Checkpoint(last_committed_line=2, completed=False))
            replayed_summary = ImportPipeline(
                BatchReader(src, batch_size=2),
                RecordValidator(),
                ImportSink(sink_path),
                cp_store,
            ).run()

            self.assertEqual(replayed_summary, full_summary)
            self.assertEqual(len(ImportSink(sink_path).load_records()), 3)
            self.assertEqual(len(ImportSink(sink_path).load_invalid_lines()), 1)

    def test_repeated_starts_after_completion_are_strictly_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "repeat.csv"
            src.write_text("r1,x,1\nbad\nr2,y,2\n", encoding="utf-8")
            sink_path = root / "sink.json"
            cp_path = root / "cp.json"

            summaries = []
            for _ in range(3):
                p = ImportPipeline(
                    BatchReader(src, batch_size=2),
                    RecordValidator(),
                    ImportSink(sink_path),
                    CheckpointStore(cp_path),
                )
                summaries.append(p.run())

            self.assertEqual(summaries[0], summaries[1])
            self.assertEqual(summaries[1], summaries[2])
            self.assertEqual(summaries[0].imported_count, 2)
            self.assertEqual(summaries[0].invalid_count, 1)

    def test_empty_source_file_completes_cleanly_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "empty.csv"
            src.write_text("", encoding="utf-8")
            p = ImportPipeline(
                BatchReader(src, batch_size=2),
                RecordValidator(),
                ImportSink(root / "sink.json"),
                CheckpointStore(root / "cp.json"),
            )
            s1 = p.run()
            s2 = p.run()
            self.assertEqual(s1, s2)
            self.assertEqual(s1.imported_count, 0)
            self.assertEqual(s1.invalid_count, 0)
            self.assertEqual(s1.last_committed_line, 0)
            self.assertTrue(s1.completed)

    def test_multiple_sequential_failures_before_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_summary, _, _ = self._run_clean_baseline(root, batch_size=2)

            src = root / "multi.csv"
            src.write_text(SAMPLE_CONTENT, encoding="utf-8")
            sink_path = root / "sink.json"
            cp_path = root / "cp.json"

            for target_id in ("r2", "r5", "r7"):
                with self.assertRaises(SinkWriteError):
                    ImportPipeline(
                        BatchReader(src, batch_size=2),
                        RecordValidator(),
                        ImportSink(sink_path, fail_on_record_id=target_id),
                        CheckpointStore(cp_path),
                    ).run()

            final_summary = ImportPipeline(
                BatchReader(src, batch_size=2),
                RecordValidator(),
                ImportSink(sink_path),
                CheckpointStore(cp_path),
            ).run()
            self.assertEqual(final_summary, base_summary)


if __name__ == "__main__":
    unittest.main()
