"""Retry policy configuration and execution records."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .token import CancellationToken


@dataclass(frozen=True)
class AttemptRecord:
    """Outcome of a single task execution attempt."""

    attempt: int
    status: str
    error: str | None = None


@dataclass
class ScheduleRecord:
    """Mutable schedule tracking entry for a submitted job."""

    job_id: str
    status: str
    attempts: int = 0
    error: str | None = None
    cancel_reason: str | None = None
    attempt_records: list[AttemptRecord] = field(default_factory=list)


@dataclass(frozen=True)
class ExecutionReceipt:
    """Final immutable receipt returned when a job finishes."""

    job_id: str
    status: str
    attempts: int
    result: Any = None
    error: str | None = None
    cancel_reason: str | None = None
    attempt_records: tuple[AttemptRecord, ...] = ()


class RetryPolicy:
    """Configures retry limits, delays, and retryable error types."""

    def __init__(
        self,
        max_attempts: int = 3,
        base_delay: float = 0.1,
        backoff_factor: float = 2.0,
        retryable_exceptions: tuple[type[BaseException], ...] = (
            RuntimeError,
            TimeoutError,
            ConnectionError,
        ),
    ) -> None:
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        if base_delay < 0:
            raise ValueError("base_delay must be non-negative")
        if backoff_factor < 1.0:
            raise ValueError("backoff_factor must be at least 1.0")
        self.max_attempts = max_attempts
        self.base_delay = float(base_delay)
        self.backoff_factor = float(backoff_factor)
        self.retryable_exceptions = tuple(retryable_exceptions)

    def is_retryable(self, exc: BaseException) -> bool:
        return isinstance(exc, self.retryable_exceptions)

    def delay_for_attempt(self, attempt: int) -> float:
        if attempt < 1:
            raise ValueError("attempt must be >= 1")
        return self.base_delay * (self.backoff_factor ** (attempt - 1))

    def should_retry(
        self,
        attempt: int,
        exc: BaseException,
        token: CancellationToken | None = None,
    ) -> bool:
        if token is not None and token.cancelled:
            return False
        if attempt >= self.max_attempts:
            return False
        return self.is_retryable(exc)
