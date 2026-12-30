"""Re-entrant batch import pipeline orchestration and summary generation."""

from __future__ import annotations

from dataclasses import dataclass

from .checkpoint import Checkpoint, CheckpointStore
from .reader import BatchReader
from .sink import ImportSink
from .validator import RecordValidator


@dataclass(frozen=True)
class ImportSummary:
    """Aggregated summary of the batch import state."""

    imported_count: int
    invalid_count: int
    total_amount: int
    by_category: dict[str, int]
    last_committed_line: int
    completed: bool


class ImportPipeline:
    """Coordinates reading, validating, atomic sink commit, and checkpointing."""

    def __init__(
        self,
        reader: BatchReader,
        validator: RecordValidator,
        sink: ImportSink,
        checkpoint_store: CheckpointStore,
    ) -> None:
        self._reader = reader
        self._validator = validator
        self._sink = sink
        self._checkpoint_store = checkpoint_store

    def run(self) -> ImportSummary:
        """Execute or resume the batch import idempotently and return the summary."""
        checkpoint = self._checkpoint_store.load()
        if checkpoint.completed:
            return self.summary()

        start_line = checkpoint.last_committed_line + 1
        last_line = checkpoint.last_committed_line

        for batch in self._reader.iter_batches(start_line=start_line):
            valid_records, invalid_lines = self._validator.validate_batch(batch)
            self._sink.write_batch(valid_records, invalid_lines)
            self._sink.flush()
            last_line = batch[-1].line_no
            self._checkpoint_store.save(
                Checkpoint(last_committed_line=last_line, completed=False)
            )

        self._checkpoint_store.save(
            Checkpoint(last_committed_line=last_line, completed=True)
        )
        return self.summary()

    def summary(self) -> ImportSummary:
        """Build an ImportSummary from the committed sink and checkpoint state."""
        records = self._sink.load_records()
        invalid_lines = self._sink.load_invalid_lines()
        checkpoint = self._checkpoint_store.load()

        by_category: dict[str, int] = {}
        total_amount = 0
        for rec in records:
            by_category[rec.category] = by_category.get(rec.category, 0) + rec.amount
            total_amount += rec.amount

        return ImportSummary(
            imported_count=len(records),
            invalid_count=len(invalid_lines),
            total_amount=total_amount,
            by_category=dict(sorted(by_category.items())),
            last_committed_line=checkpoint.last_committed_line,
            completed=checkpoint.completed,
        )
