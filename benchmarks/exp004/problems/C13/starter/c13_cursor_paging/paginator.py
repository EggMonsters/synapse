"""Score-ordered cursor pagination."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .cursor import decode_cursor, encode_cursor


@dataclass(frozen=True)
class ScoredItem:
    """Item with a unique identifier and numeric score."""

    item_id: str
    score: int | float
    payload: Any = None


@dataclass(frozen=True)
class PageResult:
    """Single page of paginated results."""

    items: list[ScoredItem]
    next_cursor: str | None
    has_more: bool


def paginate(
    items: Sequence[ScoredItem],
    limit: int,
    cursor: str | None = None,
) -> PageResult:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise TypeError("limit must be an integer")
    if limit <= 0:
        raise ValueError("limit must be positive")

    if isinstance(items, list):
        items.sort(key=lambda item: item.score, reverse=True)
        ordered = items
    else:
        ordered = sorted(items, key=lambda item: item.score, reverse=True)

    if cursor is not None:
        boundary = decode_cursor(cursor)
        ordered = [item for item in ordered if item.score < boundary.score]

    page_items = ordered[:limit]
    has_more = len(page_items) == limit
    next_cursor = (
        encode_cursor(page_items[-1].score, page_items[-1].item_id)
        if has_more
        else None
    )
    return PageResult(items=page_items, next_cursor=next_cursor, has_more=has_more)
