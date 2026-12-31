"""Reusable SQLite introspection and row-conversion helpers."""

from __future__ import annotations

import sqlite3
from typing import Any


def table_exists(db: sqlite3.Connection, table_name: str) -> bool:
    """Return True if ``table_name`` exists in the SQLite database."""
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def table_columns(db: sqlite3.Connection, table_name: str) -> set[str]:
    """Return the set of column names for ``table_name``, or empty set if absent."""
    if not table_exists(db, table_name):
        return set()
    return {row[1] for row in db.execute(f"PRAGMA table_info({table_name})").fetchall()}


def cursor_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    """Fetch all rows from ``cursor`` as plain ``dict`` objects."""
    cols = [col[0] for col in (cursor.description or ())]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def cursor_one_dict(cursor: sqlite3.Cursor) -> dict[str, Any] | None:
    """Fetch a single row from ``cursor`` as a plain ``dict``, or ``None``."""
    row = cursor.fetchone()
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    cols = [col[0] for col in (cursor.description or ())]
    return dict(zip(cols, row))


def fetch_dicts(db: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Execute ``sql`` and return all resulting rows as ``dict`` objects."""
    return cursor_dicts(db.execute(sql, params))
