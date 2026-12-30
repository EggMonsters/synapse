"""Cancellable retry runner with synchronized schedule tracking."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .policy import AttemptRecord, ExecutionReceipt, RetryPolicy, ScheduleRecord
from .token import CancellationToken


class RetryRunner:
    """Executes tasks with cancellable retries and synchronized records."""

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

    @staticmethod
    def _finalize(
        record: ScheduleRecord,
        status: str,
        result: Any = None,
        error: str | None = None,
        cancel_reason: str | None = None,
    ) -> ExecutionReceipt:
        record.status = status
        record.error = error
        record.cancel_reason = cancel_reason
        return ExecutionReceipt(
            job_id=record.job_id,
            status=status,
            attempts=record.attempts,
            result=result,
            error=error,
            cancel_reason=cancel_reason,
            attempt_records=tuple(record.attempt_records),
        )

    def run(
        self,
        job_id: str,
        task: Callable[[int], Any],
        token: CancellationToken | None = None,
    ) -> ExecutionReceipt:
        tok = token if token is not None else CancellationToken()
        record = ScheduleRecord(job_id=job_id, status="running", attempts=0)
        self._records[job_id] = record

        if tok.cancelled:
            return self._finalize(record, status="cancelled", cancel_reason=tok.reason)

        last_error: str | None = None
        for attempt in range(1, self._policy.max_attempts + 1):
            if tok.cancelled:
                return self._finalize(
                    record,
                    status="cancelled",
                    error=last_error,
                    cancel_reason=tok.reason,
                )

            record.attempts = attempt
            try:
                value = task(attempt)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                record.attempt_records.append(
                    AttemptRecord(attempt=attempt, status="failed", error=last_error)
                )
                if tok.cancelled:
                    return self._finalize(
                        record,
                        status="cancelled",
                        error=last_error,
                        cancel_reason=tok.reason,
                    )
                if not self._policy.should_retry(attempt, exc, tok):
                    return self._finalize(record, status="failed", error=last_error)

                delay = self._policy.delay_for_attempt(attempt)
                if self._on_retry is not None:
                    self._on_retry(attempt, exc, delay)
                    if tok.cancelled:
                        return self._finalize(
                            record,
                            status="cancelled",
                            error=last_error,
                            cancel_reason=tok.reason,
                        )
                if tok.wait(delay, sleeper=self._sleeper) or tok.cancelled:
                    return self._finalize(
                        record,
                        status="cancelled",
                        error=last_error,
                        cancel_reason=tok.reason,
                    )
                continue

            if tok.cancelled:
                record.attempt_records.append(
                    AttemptRecord(attempt=attempt, status="cancelled")
                )
                return self._finalize(
                    record,
                    status="cancelled",
                    cancel_reason=tok.reason,
                )

            record.attempt_records.append(
                AttemptRecord(attempt=attempt, status="succeeded")
            )
            return self._finalize(record, status="succeeded", result=value)

        return self._finalize(record, status="failed", error=last_error)
