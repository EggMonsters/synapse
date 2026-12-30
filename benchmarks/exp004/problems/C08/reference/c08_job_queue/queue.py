"""Public PriorityJobQueue facade."""

from __future__ import annotations

from typing import Any

from c08_job_queue.models import Job, validate_job_id, validate_priority
from c08_job_queue.snapshot import deserialize_snapshot, serialize_snapshot
from c08_job_queue.storage import PriorityStorage


class PriorityJobQueue:
    """Priority job queue supporting enqueue, cancel, dequeue, and snapshot restore."""

    def __init__(self) -> None:
        self._storage = PriorityStorage()

    def enqueue(self, job_id: str, priority: int, payload: Any = None) -> Job:
        """Enqueue a new job; raises DuplicateJobError if job_id is already active."""
        norm_id = validate_job_id(job_id)
        norm_prio = validate_priority(priority)
        job = Job(job_id=norm_id, priority=norm_prio, payload=payload)
        self._storage.add(job)
        return job

    def cancel(self, job_id: str) -> bool:
        """Cancel an active job by job_id; returns False if not active."""
        return self._storage.cancel(job_id)

    def dequeue(self) -> Job | None:
        """Dequeue and return the highest-priority job (FIFO on ties), or None."""
        return self._storage.pop()

    def peek(self) -> Job | None:
        """Return the next job without removing it, or None if empty."""
        return self._storage.peek()

    def is_active(self, job_id: str) -> bool:
        """Return True if job_id is currently active in the queue."""
        return self._storage.contains(job_id)

    def list_jobs(self) -> list[Job]:
        """Return active jobs in dequeue order without mutating the queue."""
        return [entry.job for entry in self._storage.active_entries()]

    def __len__(self) -> int:
        return self._storage.size()

    def save_snapshot(self) -> str:
        """Serialize the current queue state to a JSON snapshot string."""
        return serialize_snapshot(self._storage.active_entries(), self._storage.next_seq)

    def load_snapshot(self, raw: str) -> None:
        """Validate and atomically restore queue state from a JSON snapshot string."""
        entries, next_seq = deserialize_snapshot(raw)
        self._storage.replace_state(entries, next_seq)
