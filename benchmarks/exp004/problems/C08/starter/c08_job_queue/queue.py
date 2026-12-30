"""Public PriorityJobQueue facade."""

from __future__ import annotations

from typing import Any

from c08_job_queue.models import Job


class PriorityJobQueue:
    """Priority job queue supporting enqueue, cancel, dequeue, and snapshot restore."""

    def __init__(self) -> None:
        raise NotImplementedError("PriorityJobQueue.__init__ must be implemented")

    def enqueue(self, job_id: str, priority: int, payload: Any = None) -> Job:
        """Enqueue a new job; raises DuplicateJobError if job_id is already active."""
        raise NotImplementedError("PriorityJobQueue.enqueue must be implemented")

    def cancel(self, job_id: str) -> bool:
        """Cancel an active job by job_id; returns False if not active."""
        raise NotImplementedError("PriorityJobQueue.cancel must be implemented")

    def dequeue(self) -> Job | None:
        """Dequeue and return the highest-priority job (FIFO on ties), or None."""
        raise NotImplementedError("PriorityJobQueue.dequeue must be implemented")

    def peek(self) -> Job | None:
        """Return the next job without removing it, or None if empty."""
        raise NotImplementedError("PriorityJobQueue.peek must be implemented")

    def is_active(self, job_id: str) -> bool:
        """Return True if job_id is currently active in the queue."""
        raise NotImplementedError("PriorityJobQueue.is_active must be implemented")

    def list_jobs(self) -> list[Job]:
        """Return active jobs in dequeue order without mutating the queue."""
        raise NotImplementedError("PriorityJobQueue.list_jobs must be implemented")

    def __len__(self) -> int:
        raise NotImplementedError("PriorityJobQueue.__len__ must be implemented")

    def save_snapshot(self) -> str:
        """Serialize the current queue state to a JSON snapshot string."""
        raise NotImplementedError("PriorityJobQueue.save_snapshot must be implemented")

    def load_snapshot(self, raw: str) -> None:
        """Validate and atomically restore queue state from a JSON snapshot string."""
        raise NotImplementedError("PriorityJobQueue.load_snapshot must be implemented")
