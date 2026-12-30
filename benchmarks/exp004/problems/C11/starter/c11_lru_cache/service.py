"""External cache service facade with hit/miss tracking."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .store import LRUCache


class CacheService:
    """High-level cache interface exposing lazy loading and metrics."""

    def __init__(self, capacity: int) -> None:
        self._cache = LRUCache(capacity)
        self._hits = 0
        self._misses = 0

    def set(self, key: Any, value: Any) -> None:
        self._cache.put(key, value)

    def get_or_default(self, key: Any, default: Any = None) -> Any:
        value = self._cache.get(key)
        if value is not None:
            self._hits += 1
            return value
        self._misses += 1
        return default

    def fetch(self, key: Any, loader: Callable[[], Any] | None = None) -> Any:
        value = self._cache.get(key)
        if value is not None:
            self._hits += 1
            return value
        self._misses += 1
        if loader is None:
            raise KeyError(key)
        loaded = loader()
        self._cache.put(key, loaded)
        return loaded

    def delete(self, key: Any) -> bool:
        return self._cache.delete(key)

    def snapshot(self) -> dict[str, Any]:
        return {
            "capacity": self._cache.capacity,
            "size": len(self._cache),
            "keys": self._cache.keys(),
            "hits": self._hits,
            "misses": self._misses,
        }
