"""Compatibility facade delegating to ``synapse_core.context``."""

from synapse_core.context import (
    AstParseCache,
    assemble_files,
    clear_parse_cache,
    compact_python_block,
    estimate_messages_tokens,
    estimate_output_tokens,
    estimate_tokens,
    fit_to_context_window,
)

__all__ = [
    "AstParseCache",
    "assemble_files",
    "clear_parse_cache",
    "compact_python_block",
    "estimate_messages_tokens",
    "estimate_output_tokens",
    "estimate_tokens",
    "fit_to_context_window",
]
