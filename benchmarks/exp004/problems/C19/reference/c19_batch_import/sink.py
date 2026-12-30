"""Atomic, idempotent persistent sink storing imported records and invalid lines."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .validator import InvalidLine, ValidRecord


class SinkWriteError(RuntimeError):
    """Raised when persisting a batch to the import sink fails."""


class ImportSink:
    """File-backed sink with transactional batch staging and line_no deduplication."""

    def __init__(
        self,
        state_path: str | Path,
        fail_on_record_id: str | None = None,
        fail_on_commit: bool = False,
    ) -> None:
        self._state_path = Path(state_path)
        self.fail_on_record_id = fail_on_record_id
        self.fail_on_commit = fail_on_commit
        self._staged_state: dict[str, list[dict[str, Any]]] | None = None

    def _read_state(self) -> dict[str, list[dict[str, Any]]]:
        if not self._state_path.exists():
            return {"records": [], "invalid_lines": []}
        return json.loads(self._state_path.read_text(encoding="utf-8"))

    def _atomic_write_state(self, state: dict[str, list[dict[str, Any]]]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self._state_path)

    def write_batch(
        self,
        valid_records: list[ValidRecord],
        invalid_lines: list[InvalidLine],
    ) -> None:
        """Stage a validated batch with line_no deduplication without mutating committed state."""
        state = self._read_state()
        records_by_line: dict[int, dict[str, Any]] = {
            int(item["line_no"]): item for item in state["records"]
        }
        invalid_by_line: dict[int, dict[str, Any]] = {
            int(item["line_no"]): item for item in state["invalid_lines"]
        }

        for rec in valid_records:
            if self.fail_on_record_id is not None and rec.record_id == self.fail_on_record_id:
                self._staged_state = None
                raise SinkWriteError(f"write failed on record '{rec.record_id}'")
            if rec.line_no not in records_by_line:
                records_by_line[rec.line_no] = asdict(rec)

        for bad in invalid_lines:
            if bad.line_no not in invalid_by_line:
                invalid_by_line[bad.line_no] = asdict(bad)

        self._staged_state = {
            "records": [records_by_line[k] for k in sorted(records_by_line)],
            "invalid_lines": [invalid_by_line[k] for k in sorted(invalid_by_line)],
        }

    def flush(self) -> None:
        """Atomically commit any staged batch to disk."""
        if self.fail_on_commit:
            self._staged_state = None
            raise SinkWriteError("commit flush failed")
        if self._staged_state is not None:
            self._atomic_write_state(self._staged_state)
            self._staged_state = None

    def load_records(self) -> list[ValidRecord]:
        """Return all committed valid records ordered by line_no."""
        state = self._read_state()
        return [ValidRecord(**item) for item in state["records"]]

    def load_invalid_lines(self) -> list[InvalidLine]:
        """Return all committed invalid lines ordered by line_no."""
        state = self._read_state()
        return [InvalidLine(**item) for item in state["invalid_lines"]]

    def max_committed_line(self) -> int:
        """Return the highest line number currently committed in the sink."""
        state = self._read_state()
        line_nos = [int(item["line_no"]) for item in state["records"]] + [
            int(item["line_no"]) for item in state["invalid_lines"]
        ]
        return max(line_nos, default=0)
