"""Unified model usage parsing across OpenAI-compatible, DeepSeek, and local endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class UsageInfo:
    """Normalized token usage returned by a chat completion provider."""

    total_tokens: int = 0
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None


def extract_usage(raw_response: dict[str, Any] | None) -> UsageInfo:
    """Parse and validate token/cache/reasoning usage without fabricating missing values."""
    usage = (raw_response or {}).get("usage") or {}
    if not isinstance(usage, dict):
        return UsageInfo()

    total_tokens = int(usage.get("total_tokens") or 0)
    prompt_tokens = usage.get("prompt_tokens")
    if type(prompt_tokens) is not int or prompt_tokens <= 0:
        prompt_tokens = None

    cached_tokens = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    if cached_tokens is None and "prompt_cache_hit_tokens" in usage:
        cached_tokens = usage.get("prompt_cache_hit_tokens")
    if type(cached_tokens) is not int or not prompt_tokens or not 0 <= cached_tokens <= prompt_tokens:
        cached_tokens = None

    completion_tokens = usage.get("completion_tokens")
    if type(completion_tokens) is not int or completion_tokens < 0:
        completion_tokens = None

    reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if type(reasoning_tokens) is not int or reasoning_tokens < 0:
        reasoning_tokens = None

    return UsageInfo(
        total_tokens=total_tokens,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
    )
