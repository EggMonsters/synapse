"""Data models, exceptions, and validators for the priority job queue."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class QueueError(ValueError):
    """Base error for invalid job queue operations."""


class DuplicateJobError(QueueError):
    """Raised when enqueuing a job_id that is already active in the queue."""


class SnapshotError(QueueError):
    """Raised when serializing or restoring an invalid snapshot."""


@dataclass(frozen=True)
class Job:
    """Represents a queued job."""

    job_id: str
    priority: int
    payload: Any = None


@dataclass(frozen=True)
class QueueEntry:
    """Pairs a Job with its monotonic insertion sequence number."""

    job: Job
    seq: int


def validate_job_id(job_id: Any) -> str:
    """Validate that job_id is a non-empty string and return it stripped."""
    raise NotImplementedError("validate_job_id must be implemented")


def validate_priority(priority: Any) -> int:
    """Validate that priority is an integer (excluding bool)."""
    raise NotImplementedError("validate_priority must be implemented")
