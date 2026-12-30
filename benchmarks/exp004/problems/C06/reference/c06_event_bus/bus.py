"""EventBus facade for topic-scoped pub/sub broadcasting."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from c06_event_bus.models import DeliveryError, PublishReport, validate_topic
from c06_event_bus.registry import SubscriptionRegistry


class EventBus:
    """Synchronous topic-based message bus."""

    def __init__(self, registry: SubscriptionRegistry | None = None) -> None:
        self._registry = registry if registry is not None else SubscriptionRegistry()

    def subscribe(
        self,
        topic: str,
        subscriber_id: str,
        callback: Callable[[Any], Any],
    ) -> bool:
        """Subscribe a callback under a topic and subscriber_id."""
        return self._registry.subscribe(topic, subscriber_id, callback)

    def unsubscribe(self, topic: str, subscriber_id: str) -> bool:
        """Unsubscribe a subscriber_id from a topic."""
        return self._registry.unsubscribe(topic, subscriber_id)

    def subscribers(self, topic: str) -> list[str]:
        """Return active subscriber IDs for a topic in registration order."""
        return self._registry.list_subscribers(topic)

    def topics(self) -> list[str]:
        """Return sorted active topic names."""
        return self._registry.topics()

    def publish(self, topic: str, payload: Any) -> PublishReport:
        """Broadcast payload to a point-in-time snapshot of topic subscribers."""
        norm_topic = validate_topic(topic)
        snap = self._registry.snapshot(norm_topic)
        delivered = 0
        errors: list[DeliveryError] = []

        for sub in snap:
            try:
                sub.callback(payload)
            except Exception as exc:
                errors.append(
                    DeliveryError(
                        topic=norm_topic,
                        subscriber_id=sub.subscriber_id,
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                )
            else:
                delivered += 1

        return PublishReport(
            topic=norm_topic,
            attempted=len(snap),
            delivered=delivered,
            errors=tuple(errors),
        )
