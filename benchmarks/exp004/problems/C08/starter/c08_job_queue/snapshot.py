"""JSON snapshot serialization and validation for the priority job queue."""

from __future__ import annotations

from collections.abc import Sequence

from c08_job_queue.models import QueueEntry

SNAPSHOT_VERSION = 1


def serialize_snapshot(entries: Sequence[QueueEntry], next_seq: int) -> str:
    """Serialize queue entries and next_seq into a JSON snapshot string."""
    raise NotImplementedError("serialize_snapshot must be implemented")


def deserialize_snapshot(raw: str) -> tuple[list[QueueEntry], int]:
    """Parse and strictly validate a JSON snapshot string."""
    raise NotImplementedError("deserialize_snapshot must be implemented")
