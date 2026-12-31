"""Provider configuration persistence, DPAPI/env-bound credential handling, and validation."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import sqlite3
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

import synapse_core.providers.adapter as adapter_mod
import synapse_core.providers.discovery as discovery_mod
from synapse_core.common import is_loopback_url

STRATEGY_MODES: tuple[str, ...] = ("LOCAL_FIRST", "BALANCED", "FAST")
SCHEDULING_MODES: tuple[str, ...] = ("async", "sync", "rules", "jev_only", "direct")

# Legacy V1 implicit loopback defaults (used ONLY when existing DB lacks `endpoint_version`).
LEGACY_DEFAULT_MODEL_URL = "http://127.0.0.1:8765/v1"
LEGACY_DEFAULT_MODEL_ID = "neutrino-2"
LEGACY_DEFAULT_JEV_URL = "http://127.0.0.1:8792"


def protect(value: str, decrypt: bool = False) -> str:
    """Encrypt or decrypt an API key using current-user Windows DPAPI."""
    if not value:
        return ""
    if os.name != "nt":
        raise ValueError("当前平台请填写密钥环境变量名，并在服务端设置对应的 SYNAPSE_KEY_* 和配套 _URL")

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    raw = base64.b64decode(value) if decrypt else value.encode()
    buffer = ctypes.create_string_buffer(raw)
    src = Blob(len(raw), ctypes.addressof(buffer))
    dst = Blob()
    api = ctypes.windll.crypt32
    transform = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not transform(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ValueError("Windows 用户密钥不可用，请重新配置 API Key")
    try:
        result = ctypes.string_at(dst.data, dst.size)
        return result.decode() if decrypt else base64.b64encode(result).decode()
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def init(db: sqlite3.Connection) -> None:
    """Initialize the single-row provider configuration table (idempotent)."""
    db.execute("CREATE TABLE IF NOT EXISTS configuration (id INTEGER PRIMARY KEY, data TEXT)")
    db.execute(
        "INSERT OR IGNORE INTO configuration VALUES(1, ?)",
        (
            json.dumps(
                {
                    "worker": "local",
                    "judge": "jev",
                    "mode": "rules",
                    "endpoint_version": 2,
                    "pool_mode": "single",
                    "strategy_mode": "LOCAL_FIRST",
                    "local_only_projects": [],
                    "high_end_daily_budget": 0,
                    "lookahead": 4,
                    "timeout": 5,
                    "custom": {},
                    "limits": {},
                }
            ),
        ),
    )


def load(db: sqlite3.Connection) -> dict[str, Any]:
    """Load provider configuration with backward-compatible defaults for legacy DBs."""
    config = json.loads(db.execute("SELECT data FROM configuration WHERE id=1").fetchone()[0])
    config.setdefault("pool_mode", "single")
    config.setdefault("strategy_mode", "LOCAL_FIRST")
    config.setdefault("local_only_projects", [])
    config.setdefault("high_end_daily_budget", 0)
    config.setdefault("limits", {})
    return config


def default_limits(entry: dict[str, Any]) -> dict[str, Any]:
    """Default per-worker concurrency, timeout, budget, and context limit."""
    if entry.get("protocol") != "chat":
        return {}
    is_local = is_loopback_url(entry.get("url", ""))
    return {
        "enabled": True,
        "concurrency": 1 if is_local else 2,
        "timeout": 420,
        "daily_budget": 0,
        "context_limit": 0,
    }


def clean_limits(raw: Any, base: dict[str, Any]) -> dict[str, Any]:
    """Validate and merge a worker limits patch onto ``base``."""
    merged = dict(base)
    if not isinstance(raw, dict):
        return merged
    if "enabled" in raw:
        merged["enabled"] = bool(raw["enabled"])
    for prop, lo, hi in (
        ("concurrency", 1, 16),
        ("timeout", 10, 600),
        ("daily_budget", 0, 100_000_000),
        ("context_limit", 0, 2_000_000),
    ):
        if prop in raw and raw[prop] is not None:
            val = raw[prop]
            if type(val) is not int or not lo <= val <= hi:
                raise ValueError(f"{prop} 需为 {lo} 至 {hi} 的整数")
            merged[prop] = val
    return merged


def builtin_endpoints(
    config: dict[str, Any],
    *,
    env_base: str | None = None,
    env_model: str | None = None,
    env_jev: str | None = None,
) -> tuple[str, str, str, bool]:
    """Resolve built-in local and Jev endpoint settings with legacy DB compatibility."""
    legacy = "endpoint_version" not in config
    url = os.getenv("SYNAPSE_MODEL_URL", "").rstrip("/") if env_base is None else env_base.rstrip("/")
    model = os.getenv("SYNAPSE_MODEL", "") if env_model is None else env_model
    judge = os.getenv("SYNAPSE_JEV_URL", "").rstrip("/") if env_jev is None else env_jev.rstrip("/")
    if legacy:
        if "SYNAPSE_MODEL_URL" not in os.environ and not url:
            url = LEGACY_DEFAULT_MODEL_URL
            if "SYNAPSE_MODEL" not in os.environ and not model:
                model = LEGACY_DEFAULT_MODEL_ID
        if "SYNAPSE_JEV_URL" not in os.environ and not judge:
            judge = LEGACY_DEFAULT_JEV_URL
    effort = os.getenv("SYNAPSE_REASONING_EFFORT", "1" if legacy else "0") == "1"
    return url, model, judge, effort


def available(
    config: dict[str, Any],
    *,
    env_base: str | None = None,
    env_model: str | None = None,
    env_jev: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return full map of built-in + custom endpoints with effective limits applied."""
    url, model, judge, effort = builtin_endpoints(
        config,
        env_base=env_base,
        env_model=env_model,
        env_jev=env_jev,
    )
    raw_items: dict[str, dict[str, Any]] = {
        "local": dict(
            name="本机生成模型",
            protocol="chat",
            url=url,
            model=model,
            effort=effort,
            builtin=True,
            project_memory=True,
            revision="local",
        ),
        "jev": dict(
            name="Jev 决策端点",
            protocol="jev",
            url=judge,
            model="",
            effort=False,
            builtin=True,
            revision="jev",
        ),
        **config["custom"],
    }
    limits_map = config.get("limits") or {}
    out: dict[str, dict[str, Any]] = {}
    for key, entry in raw_items.items():
        item = dict(entry)
        if item.get("protocol") == "chat":
            eff = dict(default_limits(item))
            if isinstance(limits_map.get(key), dict):
                eff.update(limits_map[key])
            item.update(eff)
            if not item.get("url"):
                item["enabled"] = False
        out[key] = item
    return out


def public(
    config: dict[str, Any],
    *,
    available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Return HTTP-safe configuration metadata with secrets replaced by ``has_key``."""
    avail = available_fn or available
    items = []
    for key, entry in avail(config).items():
        item = dict(entry, id=key, builtin=entry.get("builtin", False))
        item["has_key"] = bool(item.pop("secret", "") or item.get("key_env"))
        items.append(item)
    out = {**{k: v for k, v in config.items() if k not in ("custom", "limits")}, "providers": items}
    out.setdefault("strategy_mode", "LOCAL_FIRST")
    out.setdefault("local_only_projects", [])
    out.setdefault("high_end_daily_budget", 0)
    return out


def env_secret(name: str, url: str) -> str:
    """Resolve an environment-bound ``SYNAPSE_KEY_*`` secret only for its bound ``_URL``."""
    if not re.fullmatch(r"SYNAPSE_KEY_[A-Z0-9_]+", name) or name.endswith("_URL"):
        raise ValueError("环境变量名无效")
    if not url or os.getenv(name + "_URL", "").rstrip("/") != url:
        raise ValueError(f"请在服务端将 {name}_URL 绑定到此端点的完整 Base URL")
    value = os.getenv(name, "")
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError(f"未设置有效的 {name}")
    return value


def clean(data: dict[str, Any], old: dict[str, Any] | None = None, *, listing: bool = False) -> dict[str, Any]:
    """Validate and sanitize a provider entry before persistence or model probing."""
    def text(name: str, maximum: int) -> str:
        value = data.get(name, "")
        if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 for c in value):
            raise ValueError(f"请检查 {name} 的格式或长度")
        return value.strip()

    name = text("name", 80)
    protocol = text("protocol", 16)
    model = text("model", 200)
    if not name or protocol not in ("chat", "jev") or (protocol == "chat" and not model and not listing):
        raise ValueError("请填写名称、协议和模型 ID")
    url = text("url", 1024).rstrip("/")
    suffix = "/chat/completions" if protocol == "chat" else "/v1/systemone"
    url = url.removesuffix(suffix).rstrip("/")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or "\\" in url
        or " " in url
        or parsed.port == 0
    ):
        raise ValueError("请填写有效的 HTTP(S) API 地址，密钥应单独填写")

    key = text("key", 8192)
    if key and (not key.isascii() or " " in key):
        raise ValueError("请检查 API Key 格式")
    clear = data.get("clear_key")
    key_env = "" if clear else text("key_env", 100)
    if not (clear or key or "key_env" in data):
        key_env = (old or {}).get("key_env", "")
    if key_env and (key or not re.fullmatch(r"SYNAPSE_KEY_[A-Z0-9_]+", key_env)):
        raise ValueError("请单独指定 SYNAPSE_KEY_ 开头的大写环境变量名")
    secret = "" if clear or key_env else (old or {}).get("secret", "")
    if key:
        secret = protect(key)
    elif secret and old and old["url"] != url:
        raise ValueError("修改 API 地址时请重新输入或清除原密钥")
    if key_env:
        env_secret(key_env, url)
    memory = data.get("project_memory", (old or {}).get("project_memory", False))
    return dict(
        name=name,
        url=url,
        protocol=protocol,
        model=model,
        secret=secret,
        key_env=key_env,
        project_memory=memory is True and protocol == "chat" and is_loopback_url(url),
        effort=protocol == "chat" and data.get("effort") is True,
        revision=uuid.uuid4().hex,
    )


def with_key(item: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``item`` with decrypted/env-resolved ``key`` and ``secret`` stripped."""
    copy_item = dict(item)
    secret = copy_item.pop("secret", "")
    name = copy_item.get("key_env")
    copy_item["key"] = env_secret(name, copy_item["url"]) if name else protect(secret, decrypt=True)
    return copy_item


def list_models(
    config: dict[str, Any],
    data: dict[str, Any],
    *,
    available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    catalog_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Query available models from a candidate or saved Chat endpoint."""
    avail = available_fn or available
    cat = catalog_fn or discovery_mod.model_catalog
    old = avail(config).get(str(data.get("id") or ""))
    item = clean({**(old or {}), **data}, old, listing=True)
    if item["protocol"] != "chat":
        raise ValueError("只有 Chat 端点支持模型列表")
    try:
        return {"models": list(cat(with_key(item)))}
    except (OSError, RuntimeError, KeyError, TypeError) as exc:
        raise ValueError(f"获取模型列表失败：{exc}") from exc


def resolve(
    config: dict[str, Any],
    key: str,
    *,
    available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Resolve a provider ID to its runtime dict including decrypted/env API key."""
    avail = (available_fn or available)(config)
    if key not in avail:
        raise ValueError("模型配置不存在")
    return with_key(avail[key])


def _clean_local_only_projects(raw_projects: Any) -> list[str]:
    if not isinstance(raw_projects, list) or len(raw_projects) > 100:
        raise ValueError("local_only_projects 需为最多 100 项的项目名称列表")
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in raw_projects:
        if not isinstance(entry, str) or len(entry) > 120 or any(ord(c) < 32 for c in entry):
            raise ValueError("local_only_projects 包含无效项目名称")
        name = entry.strip()
        if name and name not in seen:
            seen.add(name)
            cleaned.append(name)
    return cleaned


def _apply_select(config: dict[str, Any], items: dict[str, dict[str, Any]], data: dict[str, Any]) -> None:
    for prop in ("mode", "pool_mode", "strategy_mode", "worker", "judge", "lookahead", "timeout", "high_end_daily_budget"):
        if prop in data:
            config[prop] = data[prop]
    if config["mode"] not in SCHEDULING_MODES:
        raise ValueError("调度模式无效，仅支持 async、sync、rules、jev_only 或 direct")
    if config["pool_mode"] not in ("single", "pool"):
        raise ValueError("Worker 模式无效，仅支持 single 或 pool")
    if not isinstance(config["strategy_mode"], str) or config["strategy_mode"] not in STRATEGY_MODES:
        raise ValueError("策略模式无效，仅支持 LOCAL_FIRST、BALANCED 或 FAST")
    if type(config["high_end_daily_budget"]) is not int or not 0 <= config["high_end_daily_budget"] <= 10000:
        raise ValueError("high_end_daily_budget 需为 0 至 10000 的整数")
    if "local_only_projects" in data:
        config["local_only_projects"] = _clean_local_only_projects(data["local_only_projects"])
    for prop, maximum in (("lookahead", 8), ("timeout", 60)):
        if type(config[prop]) is not int or not 1 <= config[prop] <= maximum:
            raise ValueError(f"{prop} 需为 1 至 {maximum} 的整数")
    if str(config["worker"]) not in items or items[str(config["worker"])]["protocol"] != "chat":
        raise ValueError("生成模型需使用 Chat Completions 协议")
    if config["judge"] == "rules":
        config.update(judge="jev", mode="rules")
    if str(config["judge"]) not in items:
        raise ValueError("请选择可用的决策模型")
    if isinstance(data.get("worker_limits"), dict):
        limits_map = dict(config.get("limits") or {})
        for wid, patch in data["worker_limits"].items():
            if wid not in items or items[wid]["protocol"] != "chat":
                raise ValueError(f"Worker 配置不存在或不支持生成：{wid}")
            base = {k: items[wid][k] for k in ("enabled", "concurrency", "timeout", "daily_budget", "context_limit")}
            limits_map[wid] = clean_limits(patch, base)
        config["limits"] = limits_map


def _apply_save_or_delete(
    db: sqlite3.Connection,
    config: dict[str, Any],
    items: dict[str, dict[str, Any]],
    action: str,
    data: dict[str, Any],
) -> None:
    key = str(data.get("id") or "")
    if key and key not in config["custom"]:
        raise ValueError("内置配置只读，或指定配置已删除")
    if (
        key
        and db.execute(
            "SELECT 1 FROM tasks WHERE status IN ('queued','running') AND (worker=? OR judge=?)",
            (key, key),
        ).fetchone()
    ):
        raise ValueError("此配置仍有未完成任务，请稍后修改")
    if action == "delete":
        active_judge = config["judge"] if config["mode"] not in ("rules", "direct") else ""
        if not key or key in (config["worker"], active_judge):
            raise ValueError("请先切换到其他模型")
        if key == config["judge"]:
            config["judge"] = "jev"
        del config["custom"][key]
        config.get("limits", {}).pop(key, None)
        return

    item = clean(data, items.get(key))
    if key == config["worker"] and item["protocol"] != "chat":
        raise ValueError("当前生成模型必须支持聊天接口")
    pid = key or uuid.uuid4().hex
    config["custom"][pid] = item
    if item["protocol"] == "chat":
        existing_limits = (config.get("limits") or {}).get(pid) or default_limits(item)
        lim_patch = {
            k: data[k]
            for k in ("enabled", "concurrency", "timeout", "daily_budget", "context_limit")
            if k in data
        }
        if lim_patch or pid not in (config.get("limits") or {}):
            config.setdefault("limits", {})[pid] = clean_limits(lim_patch, existing_limits)
    else:
        config.get("limits", {}).pop(pid, None)


def change(
    db: sqlite3.Connection,
    action: str,
    data: dict[str, Any],
    *,
    available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Mutate provider configuration (``select`` / ``save`` / ``delete``) and return public view."""
    avail = available_fn or available
    config = load(db)
    items = avail(config)
    if action == "select":
        _apply_select(config, items, data)
    elif action in ("save", "delete"):
        _apply_save_or_delete(db, config, items, action, data)
    else:
        raise ValueError("未知配置操作")
    db.execute("UPDATE configuration SET data=? WHERE id=1", (json.dumps(config),))
    return public(config, available_fn=avail)


def test(
    config: dict[str, Any],
    data: dict[str, Any],
    *,
    available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    decision_fn: Callable[..., Any] | None = None,
    chat_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Verify live connectivity to a Chat or Jev endpoint."""
    avail = available_fn or available
    caller = chat_fn or adapter_mod.chat
    key = str(data.get("id") or "")
    old = avail(config).get(key)
    item = with_key(old) if (old and old.get("builtin")) else with_key(clean({**(old or {}), **data}, old))
    try:
        if item["protocol"] == "jev":
            if decision_fn is not None:
                decision_fn("Fix a parser bug", 20, item)
            else:
                res = adapter_mod.systemone_choice(
                    item,
                    "Fix a parser bug",
                    "这个软件工程任务的主要目标是什么？",
                    {"plan": "plan", "code": "code", "fix": "fix", "review": "review", "docs": "docs"},
                    20,
                )
                ans = res["answers"]["kind"]
                if ans["choice"] not in ("plan", "code", "fix", "review", "docs") or not 0 <= float(ans["confidence"]) <= 1:
                    raise ValueError("Jev 分类无效")
        else:
            response = caller(item, [{"role": "user", "content": "Reply with OK only."}], "low", 256, 45)
            if not response["choices"][0]["message"].get("content"):
                raise ValueError("模型未返回文本")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise ValueError(f"连接测试失败：{exc}") from exc
    return {"message": "连接成功，已收到推理结果"}
