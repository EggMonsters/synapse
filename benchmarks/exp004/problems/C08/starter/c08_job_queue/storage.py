"""Internal heap-backed storage for active jobs."""

from __future__ import annotations

from c08_job_queue.models import Job, QueueEntry


class PriorityStorage:
    """Stores active jobs with heap ordering, lazy cancellation, and sequence tracking."""

    def __init__(self) -> None:
        raise NotImplementedError("PriorityStorage.__init__ must be implemented")

    @property
    def next_seq(self) -> int:
        """Return the next sequence number to be assigned."""
        raise NotImplementedError("PriorityStorage.next_seq must be implemented")

    def add(self, job: Job) -> QueueEntry:
        """Insert an active job, raising DuplicateJobError if job_id is active."""
        raise NotImplementedError("PriorityStorage.add must be implemented")

    def cancel(self, job_id: str) -> bool:
        """Cancel an active job by ID; returns False if not active."""
        raise NotImplementedError("PriorityStorage.cancel must be implemented")

    def pop(self) -> Job | None:
        """Remove and return the highest-priority active job, or None if empty."""
        raise NotImplementedError("PriorityStorage.pop must be implemented")

    def peek(self) -> Job | None:
        """Return the highest-priority active job without removing it, or None."""
        raise NotImplementedError("PriorityStorage.peek must be implemented")

    def contains(self, job_id: str) -> bool:
        """Return True if job_id is currently active."""
        raise NotImplementedError("PriorityStorage.contains must be implemented")

    def active_entries(self) -> list[QueueEntry]:
        """Return active QueueEntry items in dequeue order."""
        raise NotImplementedError("PriorityStorage.active_entries must be implemented")

    def size(self) -> int:
        """Return the count of active jobs."""
        raise NotImplementedError("PriorityStorage.size must be implemented")

    def replace_state(self, entries: list[QueueEntry], next_seq: int) -> None:
        """Atomically replace storage contents with validated entries and next_seq."""
        raise NotImplementedError("PriorityStorage.replace_state must be implemented")
