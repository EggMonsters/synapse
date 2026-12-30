"""Internal heap-backed storage for active jobs."""

from __future__ import annotations

import heapq

from c08_job_queue.models import DuplicateJobError, Job, QueueEntry, validate_job_id
from c08_job_queue.ordering import heap_key, sort_entries


class PriorityStorage:
    """Stores active jobs with heap ordering, lazy cancellation, and sequence tracking."""

    def __init__(self) -> None:
        self._heap: list[tuple[int, int, str]] = []
        self._active: dict[str, QueueEntry] = {}
        self._next_seq: int = 0

    @property
    def next_seq(self) -> int:
        """Return the next sequence number to be assigned."""
        return self._next_seq

    def add(self, job: Job) -> QueueEntry:
        """Insert an active job, raising DuplicateJobError if job_id is active."""
        if job.job_id in self._active:
            raise DuplicateJobError(f"job_id {job.job_id!r} is already active")
        entry = QueueEntry(job=job, seq=self._next_seq)
        self._next_seq += 1
        self._active[job.job_id] = entry
        neg_prio, seq = heap_key(entry)
        heapq.heappush(self._heap, (neg_prio, seq, job.job_id))
        return entry

    def cancel(self, job_id: str) -> bool:
        """Cancel an active job by ID; returns False if not active."""
        norm_id = validate_job_id(job_id)
        if norm_id not in self._active:
            return False
        del self._active[norm_id]
        return True

    def _discard_stale_top(self) -> None:
        while self._heap:
            _, seq, job_id = self._heap[0]
            current = self._active.get(job_id)
            if current is not None and current.seq == seq:
                return
            heapq.heappop(self._heap)

    def pop(self) -> Job | None:
        """Remove and return the highest-priority active job, or None if empty."""
        self._discard_stale_top()
        if not self._heap:
            return None
        _, _, job_id = heapq.heappop(self._heap)
        entry = self._active.pop(job_id)
        return entry.job

    def peek(self) -> Job | None:
        """Return the highest-priority active job without removing it, or None."""
        self._discard_stale_top()
        if not self._heap:
            return None
        _, _, job_id = self._heap[0]
        return self._active[job_id].job

    def contains(self, job_id: str) -> bool:
        """Return True if job_id is currently active."""
        norm_id = validate_job_id(job_id)
        return norm_id in self._active

    def active_entries(self) -> list[QueueEntry]:
        """Return active QueueEntry items in dequeue order."""
        return sort_entries(self._active.values())

    def size(self) -> int:
        """Return the count of active jobs."""
        return len(self._active)

    def replace_state(self, entries: list[QueueEntry], next_seq: int) -> None:
        """Atomically replace storage contents with validated entries and next_seq."""
        new_active: dict[str, QueueEntry] = {}
        new_heap: list[tuple[int, int, str]] = []
        for entry in entries:
            new_active[entry.job.job_id] = entry
            neg_prio, seq = heap_key(entry)
            new_heap.append((neg_prio, seq, entry.job.job_id))
        heapq.heapify(new_heap)
        self._active = new_active
        self._heap = new_heap
        self._next_seq = next_seq
