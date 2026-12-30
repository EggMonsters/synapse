"""Atomic checkpoint persistence for tracking batch import progress."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class Checkpoint:
    """Represents the import progress persisted on disk."""

    last_committed_line: int = 0
    completed: bool = False


class CheckpointStore:
    """Reads and atomically writes import checkpoints as UTF-8 JSON."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def load(self) -> Checkpoint:
        """Load the saved checkpoint, or return an initial checkpoint."""
        if not self._path.exists():
            return Checkpoint()
        payload = json.loads(self._path.read_text(encoding="utf-8"))
        return Checkpoint(
            last_committed_line=int(payload.get("last_committed_line", 0)),
            completed=bool(payload.get("completed", False)),
        )

    def save(self, checkpoint: Checkpoint) -> None:
        """Atomically persist the checkpoint to disk."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(asdict(checkpoint), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self._path)
