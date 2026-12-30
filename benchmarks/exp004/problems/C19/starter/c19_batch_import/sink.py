"""Persistent sink storing imported records and invalid lines."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .validator import InvalidLine, ValidRecord


class SinkWriteError(RuntimeError):
    """Raised when persisting a batch to the import sink fails."""


class ImportSink:
    """File-backed sink storing valid records and rejected lines."""

    def __init__(
        self,
        state_path: str | Path,
        fail_on_record_id: str | None = None,
        fail_on_commit: bool = False,
    ) -> None:
        self._state_path = Path(state_path)
        self.fail_on_record_id = fail_on_record_id
        self.fail_on_commit = fail_on_commit

    def _read_state(self) -> dict[str, list[dict[str, Any]]]:
        if not self._state_path.exists():
            return {"records": [], "invalid_lines": []}
        return json.loads(self._state_path.read_text(encoding="utf-8"))

    def _save_state(self, state: dict[str, list[dict[str, Any]]]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def write_batch(
        self,
        valid_records: list[ValidRecord],
        invalid_lines: list[InvalidLine],
    ) -> None:
        """Persist validated records and invalid lines for a batch."""
        state = self._read_state()
        for bad in invalid_lines:
            state["invalid_lines"].append(asdict(bad))
        self._save_state(state)

        for rec in valid_records:
            if self.fail_on_record_id is not None and rec.record_id == self.fail_on_record_id:
                raise SinkWriteError(f"write failed on record '{rec.record_id}'")
            state["records"].append(asdict(rec))
            self._save_state(state)

    def flush(self) -> None:
        """Finalize pending sink writes."""
        if self.fail_on_commit:
            raise SinkWriteError("commit flush failed")

    def load_records(self) -> list[ValidRecord]:
        """Return all stored valid records."""
        state = self._read_state()
        return [ValidRecord(**item) for item in state["records"]]

    def load_invalid_lines(self) -> list[InvalidLine]:
        """Return all stored invalid lines."""
        state = self._read_state()
        return [InvalidLine(**item) for item in state["invalid_lines"]]

    def max_committed_line(self) -> int:
        """Return the highest line number currently stored in the sink."""
        state = self._read_state()
        line_nos = [item["line_no"] for item in state["records"]] + [
            item["line_no"] for item in state["invalid_lines"]
        ]
        return max(line_nos, default=0)
