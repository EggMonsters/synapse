"""Cooperative cancellation token."""

from __future__ import annotations

import threading
from collections.abc import Callable


class CancellationToken:
    """Tracks cooperative cancellation state for a running job."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._reason: str | None = None

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        return self._reason

    def cancel(self, reason: str = "cancelled") -> bool:
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = reason
            self._event.set()
            return True

    def wait(
        self,
        timeout: float,
        sleeper: Callable[[float], None] | None = None,
    ) -> bool:
        if self._event.is_set():
            return True
        if timeout <= 0:
            return self._event.is_set()
        if sleeper is not None:
            sleeper(timeout)
            return self._event.is_set()
        return self._event.wait(timeout)
