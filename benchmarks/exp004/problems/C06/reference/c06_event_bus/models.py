"""Models and validators for the event bus."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Subscription:
    """Represents a single subscriber registration on a topic."""

    topic: str
    subscriber_id: str
    callback: Callable[[Any], Any]


@dataclass(frozen=True)
class DeliveryError:
    """Captures an exception raised by a subscriber callback during broadcast."""

    topic: str
    subscriber_id: str
    error_type: str
    message: str


@dataclass(frozen=True)
class PublishReport:
    """Summarizes the outcome of broadcasting a payload to a topic."""

    topic: str
    attempted: int
    delivered: int
    errors: tuple[DeliveryError, ...]


def validate_topic(topic: str) -> str:
    """Validate and normalize a topic name."""
    if not isinstance(topic, str):
        raise TypeError("topic must be a str")
    normalized = topic.strip()
    if not normalized:
        raise ValueError("topic must be a non-empty string")
    return normalized


def validate_subscriber_id(subscriber_id: str) -> str:
    """Validate and normalize a subscriber identifier."""
    if not isinstance(subscriber_id, str):
        raise TypeError("subscriber_id must be a str")
    normalized = subscriber_id.strip()
    if not normalized:
        raise ValueError("subscriber_id must be a non-empty string")
    return normalized


def validate_callback(callback: Any) -> Callable[[Any], Any]:
    """Validate that callback is callable."""
    if not callable(callback):
        raise TypeError("callback must be callable")
    return callback
