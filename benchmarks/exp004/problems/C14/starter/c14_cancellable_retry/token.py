"""Cooperative cancellation token."""

from __future__ import annotations

import threading
from collections.abc import Callable


class CancellationToken:
    """Tracks cooperative cancellation state for a running job."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason: str | None = None

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        return self._reason

    def cancel(self, reason: str = "cancelled") -> bool:
        already_cancelled = self._event.is_set()
        self._reason = reason
        self._event.set()
        return not already_cancelled

    def wait(
        self,
        timeout: float,
        sleeper: Callable[[float], None] | None = None,
    ) -> bool:
        if timeout <= 0:
            return self.cancelled
        if sleeper is not None:
            sleeper(timeout)
            return self.cancelled
        return self._event.wait(timeout)
