"""Persistent TTL key-value store with injectable clock."""

from .clock import Clock, ManualClock, SystemClock, is_expired
from .storage import StoredRecord, load_records, save_records
from .store import TTLStore

__all__ = [
    "Clock",
    "ManualClock",
    "StoredRecord",
    "SystemClock",
    "TTLStore",
    "is_expired",
    "load_records",
    "save_records",
]
