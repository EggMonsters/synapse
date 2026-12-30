"""Cursor token serialization and parsing."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass


class InvalidCursorError(ValueError):
    """Raised when a pagination cursor token is malformed."""


@dataclass(frozen=True)
class Cursor:
    """Decoded pagination boundary marker."""

    score: int | float
    item_id: str


def encode_cursor(score: int | float, item_id: str = "") -> str:
    payload = json.dumps({"score": score}).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def decode_cursor(token: str) -> Cursor:
    if not isinstance(token, str) or not token:
        raise InvalidCursorError("cursor must be a non-empty string")
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    data = json.loads(raw.decode("utf-8"))
    return Cursor(score=data["score"], item_id=data.get("item_id", ""))
