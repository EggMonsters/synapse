"""Published build snapshot storage."""

from __future__ import annotations

import copy
from typing import Any

from .model import BuildSnapshot


class SnapshotStore:
    """Holds the latest published BuildSnapshot."""

    def __init__(self) -> None:
        self._snapshot = BuildSnapshot()

    def current(self) -> BuildSnapshot:
        """Return an isolated copy of the active published snapshot."""
        return BuildSnapshot(
            version=self._snapshot.version,
            input_fingerprints=dict(self._snapshot.input_fingerprints),
            dep_signatures=dict(self._snapshot.dep_signatures),
            outputs=copy.deepcopy(self._snapshot.outputs),
        )

    def commit(
        self,
        input_fingerprints: dict[str, str],
        dep_signatures: dict[str, tuple[str, ...]],
        outputs: dict[str, Any],
    ) -> BuildSnapshot:
        """Publish a new snapshot version."""
        self._snapshot = BuildSnapshot(
            version=self._snapshot.version + 1,
            input_fingerprints=dict(input_fingerprints),
            dep_signatures=dict(dep_signatures),
            outputs=copy.deepcopy(outputs),
        )
        return self.current()
