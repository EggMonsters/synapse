"""EventBus facade for topic-scoped pub/sub broadcasting."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from c06_event_bus.models import PublishReport
from c06_event_bus.registry import SubscriptionRegistry


class EventBus:
    """Synchronous topic-based message bus."""

    def __init__(self, registry: SubscriptionRegistry | None = None) -> None:
        raise NotImplementedError("EventBus.__init__ must be implemented")

    def subscribe(
        self,
        topic: str,
        subscriber_id: str,
        callback: Callable[[Any], Any],
    ) -> bool:
        """Subscribe a callback under a topic and subscriber_id."""
        raise NotImplementedError("EventBus.subscribe must be implemented")

    def unsubscribe(self, topic: str, subscriber_id: str) -> bool:
        """Unsubscribe a subscriber_id from a topic."""
        raise NotImplementedError("EventBus.unsubscribe must be implemented")

    def subscribers(self, topic: str) -> list[str]:
        """Return active subscriber IDs for a topic in registration order."""
        raise NotImplementedError("EventBus.subscribers must be implemented")

    def topics(self) -> list[str]:
        """Return sorted active topic names."""
        raise NotImplementedError("EventBus.topics must be implemented")

    def publish(self, topic: str, payload: Any) -> PublishReport:
        """Broadcast payload to a point-in-time snapshot of topic subscribers."""
        raise NotImplementedError("EventBus.publish must be implemented")
