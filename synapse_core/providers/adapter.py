"""Chat completions invocation and task-level generation adapter."""

from __future__ import annotations

import time
from typing import Any, Callable

from synapse_core.context.budget import fit_to_context_window
from synapse_core.context.prompt_builder import GUIDES, compose_messages
import synapse_core.providers.discovery as discovery_mod
import synapse_core.providers.http as http_mod
from synapse_core.providers.usage import extract_usage


def chat(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    effort: str,
    cap: int,
    timeout: float,
    temperature: float | None = None,
    *,
    request_fn: Callable[..., Any] | None = None,
    discover_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Call an OpenAI-compatible ``/chat/completions`` endpoint."""
    req = request_fn or http_mod.request_json
    disc = discover_fn or (lambda p: discovery_mod.discover(p, request_fn=req))
    if not provider["model"]:
        info = disc(provider)
        if not info["online"]:
            raise ValueError(info["error"])
        provider = dict(provider, model=info["id"])
    body: dict[str, Any] = dict(
        model=provider["model"],
        messages=messages,
        stream=False,
        max_tokens=cap,
    )
    if provider["effort"]:
        body["reasoning_effort"] = effort
    if temperature is not None and not isinstance(temperature, bool):
        body["temperature"] = float(temperature)
    elif provider.get("builtin"):
        body["temperature"] = 0
    return req(provider["url"] + "/chat/completions", body, timeout, provider["key"])


def systemone_choice(
    provider: dict[str, Any],
    state: str,
    instructions: str,
    criteria: dict[str, str],
    timeout: float,
    *,
    request_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Call a Jev ``/v1/systemone`` choice endpoint directly."""
    if not provider.get("url"):
        raise ValueError("尚未配置决策端点")
    req = request_fn or http_mod.request_json
    question = dict(type="choice", instructions=instructions, criteria=criteria)
    return req(
        provider["url"] + "/v1/systemone",
        {"state": state[:1600], "questions": {"kind": question}},
        timeout=timeout,
        key=provider["key"],
    )


def build_task_messages(task: dict[str, Any], parent_feedback: str = "") -> list[dict[str, str]]:
    """Build chat messages for either raw direct mode or Synapse layered prompt mode."""
    if task.get("_raw_direct"):
        parts = [task["prompt"]]
        if task.get("context"):
            parts.append(task["context"])
        if parent_feedback:
            parts.append(parent_feedback)
        return [{"role": "user", "content": "\n\n".join(p for p in parts if p)}]
    return compose_messages(
        task,
        GUIDES,
        memory=task.get("_memory") or "",
        parent_feedback=parent_feedback or "",
        layered=task.get("_layered", True),
    )


def generate(
    task: dict[str, Any],
    context: str,
    provider: dict[str, Any],
    *,
    output_cap: int | None = None,
    chat_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one generation call with context-window fitting and normalized usage output."""
    effort = task["selected"]
    messages = build_task_messages(task, parent_feedback=context)
    cap = 1536 if task["lab"] else 4096
    if output_cap is not None:
        if type(output_cap) is not int or not 1 <= output_cap <= 8192:
            raise ValueError("Invalid experiment output cap")
        cap = output_cap

    ctx_window = int(task.get("_context_window") or provider.get("context_limit") or 0)
    messages, cap, budget_note = fit_to_context_window(messages, cap, ctx_window)
    timeout = int(provider.get("timeout") or 420)
    temperature = task.get("_temperature")
    caller = chat_fn or chat

    start = time.monotonic()
    if temperature is not None:
        result = caller(provider, messages, effort, cap, timeout, temperature=temperature)
    else:
        result = caller(provider, messages, effort, cap, timeout)
    elapsed = round((time.monotonic() - start) * 1000)

    choice = result["choices"][0]
    output = (choice["message"]["content"] or "").strip()
    usage_info = extract_usage(result)
    finish_reason = choice.get("finish_reason") or ""

    error = ""
    if finish_reason == "length":
        error = "输出达到 token 上限，请拆分任务后重试"
    elif not output:
        error = "模型没有返回正文"

    raw_completion = (result.get("usage") or {}).get("completion_tokens")
    return dict(
        output=output,
        tokens=usage_info.total_tokens,
        ms=elapsed,
        error=error,
        prompt_tokens=usage_info.prompt_tokens,
        cached_tokens=usage_info.cached_tokens,
        budget_note=budget_note,
        finish_reason=finish_reason,
        completion_tokens=raw_completion,
        reasoning_tokens=usage_info.reasoning_tokens,
    )
