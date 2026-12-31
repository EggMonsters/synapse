"""Compatibility facade delegating to ``synapse_core.context.memory``."""

from synapse_core.context.memory import (
    HEADER,
    MAX_EXCERPT,
    MAX_ITEMS,
    MAX_TITLE,
    recall,
    tokenize_text as _tokens,
)

__all__ = ["HEADER", "MAX_EXCERPT", "MAX_ITEMS", "MAX_TITLE", "_tokens", "recall"]
