"""Batch line reader for UTF-8 import sources."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class RawLine:
    """Single source line paired with its 1-based line number."""

    line_no: int
    text: str


class BatchReader:
    """Reads a UTF-8 file in fixed-size batches starting from a given line."""

    def __init__(self, source_path: str | Path, batch_size: int = 100) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        self._source_path = Path(source_path)
        self._batch_size = batch_size

    @property
    def source_path(self) -> Path:
        return self._source_path

    @property
    def batch_size(self) -> int:
        return self._batch_size

    def iter_batches(self, start_line: int = 1) -> Iterator[list[RawLine]]:
        """Yield consecutive batches of RawLine with line_no >= start_line."""
        if start_line < 1:
            start_line = 1
        batch: list[RawLine] = []
        with self._source_path.open("r", encoding="utf-8") as handle:
            for line_no, raw in enumerate(handle, start=1):
                if line_no < start_line:
                    continue
                batch.append(RawLine(line_no=line_no, text=raw.rstrip("\r\n")))
                if len(batch) >= self._batch_size:
                    yield batch
                    batch = []
        if batch:
            yield batch
