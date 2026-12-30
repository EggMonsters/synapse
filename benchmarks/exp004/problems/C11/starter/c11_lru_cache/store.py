"""Core bounded LRU cache storage."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

MISSING: Any = object()


class LRUCache:
    """In-memory key-value store with bounded capacity."""

    def __init__(self, capacity: int) -> None:
        if not isinstance(capacity, int) or isinstance(capacity, bool):
            raise TypeError("capacity must be an integer")
        self._capacity = capacity
        self._entries: OrderedDict[Any, Any] = OrderedDict()

    @property
    def capacity(self) -> int:
        return self._capacity

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: Any) -> bool:
        return key in self._entries

    def lookup(self, key: Any) -> tuple[bool, Any]:
        if key not in self._entries:
            return False, MISSING
        return True, self._entries[key]

    def get(self, key: Any, default: Any = None) -> Any:
        if key not in self._entries:
            return default
        return self._entries[key]

    def put(self, key: Any, value: Any) -> None:
        if key in self._entries:
            self._entries[key] = value
            return
        if len(self._entries) >= self._capacity:
            self._entries.popitem(last=False)
        self._entries[key] = value

    def delete(self, key: Any) -> bool:
        if key in self._entries:
            del self._entries[key]
            return True
        return False

    def keys(self) -> list[Any]:
        return list(self._entries.keys())
