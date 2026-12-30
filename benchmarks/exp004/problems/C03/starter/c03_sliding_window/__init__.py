"""Millisecond sliding-window counter and CLI package."""

from __future__ import annotations

from .counter import SlidingWindowCounter

__all__ = [
    "SlidingWindowCounter",
    "main",
    "run_cli",
]


def __getattr__(name: str) -> object:
    if name in ("main", "run_cli"):
        from . import cli

        return getattr(cli, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
