"""Cancellable retry runner with schedule tracking."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .policy import AttemptRecord, ExecutionReceipt, RetryPolicy, ScheduleRecord
from .token import CancellationToken


class RetryRunner:
    """Executes tasks with retries and records execution state."""

    def __init__(
        self,
        policy: RetryPolicy,
        sleeper: Callable[[float], None] | None = None,
        on_retry: Callable[[int, BaseException, float], None] | None = None,
    ) -> None:
        self._policy = policy
        self._sleeper = sleeper
        self._on_retry = on_retry
        self._records: dict[str, ScheduleRecord] = {}

    @property
    def records(self) -> dict[str, ScheduleRecord]:
        return dict(self._records)

    def get_record(self, job_id: str) -> ScheduleRecord | None:
        return self._records.get(job_id)

    def run(
        self,
        job_id: str,
        task: Callable[[int], Any],
        token: CancellationToken | None = None,
    ) -> ExecutionReceipt:
        tok = token if token is not None else CancellationToken()
        record = ScheduleRecord(job_id=job_id, status="running", attempts=0)
        self._records[job_id] = record

        last_error: str | None = None
        for attempt in range(1, self._policy.max_attempts + 1):
            try:
                value = task(attempt)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                record.attempt_records.append(
                    AttemptRecord(attempt=attempt, status="failed", error=last_error)
                )
                if self._policy.should_retry(attempt, exc, tok):
                    delay = self._policy.delay_for_attempt(attempt)
                    if self._on_retry is not None:
                        self._on_retry(attempt, exc, delay)
                    tok.wait(delay, sleeper=self._sleeper)
                    continue
                record.status = "failed"
                record.attempts = attempt
                record.error = last_error
                return ExecutionReceipt(
                    job_id=job_id,
                    status="failed",
                    attempts=attempt,
                    error=last_error,
                    attempt_records=tuple(record.attempt_records),
                )

            record.attempt_records.append(
                AttemptRecord(attempt=attempt, status="succeeded")
            )
            record.status = "succeeded"
            record.attempts = attempt
            return ExecutionReceipt(
                job_id=job_id,
                status="succeeded",
                attempts=attempt,
                result=value,
                attempt_records=tuple(record.attempt_records),
            )

        if tok.cancelled:
            return ExecutionReceipt(
                job_id=job_id,
                status="cancelled",
                attempts=self._policy.max_attempts,
                error=last_error,
                cancel_reason=tok.reason,
                attempt_records=tuple(record.attempt_records),
            )

        record.status = "failed"
        record.attempts = self._policy.max_attempts
        record.error = last_error
        return ExecutionReceipt(
            job_id=job_id,
            status="failed",
            attempts=self._policy.max_attempts,
            error=last_error,
            attempt_records=tuple(record.attempt_records),
        )
