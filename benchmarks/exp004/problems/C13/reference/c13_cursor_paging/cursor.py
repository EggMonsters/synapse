"""Dual-key cursor token serialization and validation."""

from __future__ import annotations

import base64
import binascii
import json
import math
from dataclasses import dataclass


class InvalidCursorError(ValueError):
    """Raised when a pagination cursor token is malformed."""


@dataclass(frozen=True)
class Cursor:
    """Decoded pagination boundary marker with score and item identifier."""

    score: int | float
    item_id: str


def _validate_score(score: object) -> int | float:
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError("score must be a finite int or float")
    if not math.isfinite(score):
        raise ValueError("score must be finite")
    return score


def encode_cursor(score: int | float, item_id: str) -> str:
    valid_score = _validate_score(score)
    if not isinstance(item_id, str):
        raise TypeError("item_id must be a string")
    payload = json.dumps(
        {"score": valid_score, "item_id": item_id},
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def decode_cursor(token: str) -> Cursor:
    if not isinstance(token, str) or not token:
        raise InvalidCursorError("cursor must be a non-empty string")
    try:
        token_bytes = token.encode("ascii")
        raw = base64.urlsafe_b64decode(token_bytes)
        if base64.urlsafe_b64encode(raw) != token_bytes:
            raise InvalidCursorError("cursor has invalid base64 encoding")
        data = json.loads(raw.decode("utf-8"))
    except InvalidCursorError:
        raise
    except (UnicodeError, binascii.Error, json.JSONDecodeError, ValueError) as exc:
        raise InvalidCursorError("cursor token is malformed") from exc

    if not isinstance(data, dict) or set(data.keys()) != {"score", "item_id"}:
        raise InvalidCursorError("cursor payload must contain exact keys 'score' and 'item_id'")

    raw_score = data["score"]
    raw_id = data["item_id"]
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)) or not math.isfinite(raw_score):
        raise InvalidCursorError("cursor score must be a finite number")
    if not isinstance(raw_id, str):
        raise InvalidCursorError("cursor item_id must be a string")

    return Cursor(score=raw_score, item_id=raw_id)
