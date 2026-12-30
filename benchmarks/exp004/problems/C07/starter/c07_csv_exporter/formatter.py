"""In-memory CSV formatter."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any


def render_csv(headers: Sequence[str], rows: Iterable[Mapping[str, Any]]) -> str:
    """Render headers and rows into an RFC-4180 CSV string with '\\n' line endings."""
    raise NotImplementedError("render_csv must be implemented")
