"""Model endpoint discovery (/models and /health) for Chat and Jev providers."""

from __future__ import annotations

from typing import Any, Callable

import synapse_core.providers.http as http_mod


def model_catalog(
    provider: dict[str, Any],
    *,
    request_fn: Callable[..., Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch and validate the model list from an OpenAI-compatible ``/models`` endpoint."""
    if not provider.get("url"):
        raise ValueError("请在「模型与 API」新增生成端点，或配置 SYNAPSE_MODEL_URL")
    req = request_fn or http_mod.request_json
    data = req(provider["url"] + "/models", timeout=5, key=provider["key"])["data"]
    if not isinstance(data, list):
        raise ValueError("模型列表格式无效")
    catalog: dict[str, dict[str, Any]] = {}
    for item in data:
        mid = item.get("id") if isinstance(item, dict) else None
        if isinstance(mid, str) and mid.strip() and len(mid) <= 200 and mid.isprintable():
            catalog[mid] = item
    if not catalog:
        raise ValueError("端点没有返回可用的模型 ID")
    return catalog


def discover(
    provider: dict[str, Any],
    *,
    request_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Probe a generation endpoint and resolve its active model ID and context window."""
    explicit_ctx = int(provider.get("context_limit") or 0)
    info: dict[str, Any] = dict(
        id=provider["model"],
        url=provider["url"],
        online=False,
        context=explicit_ctx,
        error="",
        revision=provider["revision"],
        effort=provider["effort"],
    )
    try:
        catalog = model_catalog(provider, request_fn=request_fn)
        if not info["id"]:
            if len(catalog) != 1:
                choices = "、".join(list(catalog)[:10])
                raise ValueError(f"有多个模型，请在「模型与 API」选择或设置 SYNAPSE_MODEL：{choices}")
            info["id"] = next(iter(catalog))
        match = catalog.get(info["id"])
        if match is None:
            raise ValueError(f"模型列表中未找到 {info['id']}")
        detected = int(
            match.get("context_window")
            or match.get("context_length")
            or match.get("max_model_len")
            or 0
        )
        info.update(online=True, context=explicit_ctx or detected)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        info["error"] = str(exc)
    return info


def judge_online(
    provider: dict[str, Any],
    *,
    request_fn: Callable[..., Any] | None = None,
) -> bool:
    """Check whether a decision endpoint (Chat or Jev ``/health``) is reachable."""
    if not provider["url"]:
        return False
    if provider["protocol"] == "chat":
        return bool(discover(provider, request_fn=request_fn)["online"])
    req = request_fn or http_mod.request_json
    try:
        return req(provider["url"] + "/health", timeout=2, key=provider["key"]).get("ok") is True
    except (OSError, RuntimeError, ValueError, AttributeError):
        return False
