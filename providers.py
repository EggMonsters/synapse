"""API configuration. Only public metadata is returned over HTTP."""

import base64
import ctypes
import ipaddress
import json
import os
import re
import uuid
from urllib.parse import urlsplit

import models


def is_loopback_url(url):
    host = (urlsplit(url or "").hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def protect(value, decrypt=False):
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


STRATEGY_MODES = ("LOCAL_FIRST", "BALANCED", "FAST")
SCHEDULING_MODES = ("async", "sync", "rules", "jev_only", "direct")


def init(db):
    db.execute("CREATE TABLE IF NOT EXISTS configuration (id INTEGER PRIMARY KEY, data TEXT)")
    db.execute("INSERT OR IGNORE INTO configuration VALUES(1, ?)", (json.dumps({
        "worker": "local", "judge": "jev", "mode": "rules", "endpoint_version": 2,
        "pool_mode": "single", "strategy_mode": "LOCAL_FIRST",
        "local_only_projects": [], "high_end_daily_budget": 0,
        "lookahead": 4, "timeout": 5, "custom": {}, "limits": {},
    }),))


def load(db):
    config = json.loads(db.execute("SELECT data FROM configuration WHERE id=1").fetchone()[0])
    config.setdefault("pool_mode", "single")
    config.setdefault("strategy_mode", "LOCAL_FIRST")
    config.setdefault("local_only_projects", [])
    config.setdefault("high_end_daily_budget", 0)
    config.setdefault("limits", {})
    return config


def default_limits(entry):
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


def clean_limits(raw, base):
    merged = dict(base)
    if not isinstance(raw, dict):
        return merged
    if "enabled" in raw:
        merged["enabled"] = bool(raw["enabled"])
    for prop, lo, hi in (("concurrency", 1, 16), ("timeout", 10, 600),
                         ("daily_budget", 0, 100_000_000), ("context_limit", 0, 2_000_000)):
        if prop in raw and raw[prop] is not None:
            val = raw[prop]
            if type(val) is not int or not lo <= val <= hi:
                raise ValueError(f"{prop} 需为 {lo} 至 {hi} 的整数")
            merged[prop] = val
    return merged


def builtin_endpoints(config):
    # Old installations had implicit endpoints not persisted in configuration.
    # Explicit environment overrides, including an empty URL, always win.
    legacy = "endpoint_version" not in config
    url, model, judge = models.BASE, models.MODEL, models.JEV
    if legacy:
        if "SYNAPSE_MODEL_URL" not in os.environ and not url:
            url = "http://127.0.0.1:8765/v1"
            if "SYNAPSE_MODEL" not in os.environ and not model:
                model = "neutrino-2"
        if "SYNAPSE_JEV_URL" not in os.environ and not judge:
            judge = "http://127.0.0.1:8792"
    effort = os.getenv("SYNAPSE_REASONING_EFFORT", "1" if legacy else "0") == "1"
    return url, model, judge, effort


def available(config):
    url, model, judge, effort = builtin_endpoints(config)
    raw_items = {
        "local": dict(name="本机生成模型", protocol="chat", url=url, model=model,
                      effort=effort, builtin=True, project_memory=True, revision="local"),
        "jev": dict(name="Jev 决策端点", protocol="jev", url=judge, model="", effort=False,
                    builtin=True, revision="jev"),
        **config["custom"],
    }
    limits_map = config.get("limits") or {}
    out = {}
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


def public(config):
    items = []
    for key, entry in available(config).items():
        item = dict(entry, id=key, builtin=entry.get("builtin", False))
        item["has_key"] = bool(item.pop("secret", "") or item.get("key_env"))
        items.append(item)
    out = {**{k: v for k, v in config.items() if k not in ("custom", "limits")}, "providers": items}
    out.setdefault("strategy_mode", "LOCAL_FIRST")
    out.setdefault("local_only_projects", [])
    out.setdefault("high_end_daily_budget", 0)
    return out


def clean(data, old=None, *, listing=False):
    def text(name, maximum):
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
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or "\\" in url or " " in url or parsed.port == 0):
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
    elif secret and old["url"] != url:
        raise ValueError("修改 API 地址时请重新输入或清除原密钥")
    if key_env:
        env_secret(key_env, url)
    memory = data.get("project_memory", (old or {}).get("project_memory", False))
    return dict(name=name, url=url, protocol=protocol, model=model, secret=secret, key_env=key_env,
                project_memory=memory is True and protocol == "chat" and is_loopback_url(url),
                effort=protocol == "chat" and data.get("effort") is True,
                revision=uuid.uuid4().hex)


def env_secret(name, url):
    # A UI request cannot redirect a server-side credential to another host.
    if not re.fullmatch(r"SYNAPSE_KEY_[A-Z0-9_]+", name) or name.endswith("_URL"):
        raise ValueError("环境变量名无效")
    if not url or os.getenv(name + "_URL", "").rstrip("/") != url:
        raise ValueError(f"请在服务端将 {name}_URL 绑定到此端点的完整 Base URL")
    value = os.getenv(name, "")
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError(f"未设置有效的 {name}")
    return value


def with_key(item):
    item = dict(item)
    secret = item.pop("secret", "")
    name = item.get("key_env")
    item["key"] = env_secret(name, item["url"]) if name else protect(secret, decrypt=True)
    return item


def list_models(config, data):
    old = available(config).get(str(data.get("id") or ""))
    item = clean({**(old or {}), **data}, old, listing=True)
    if item["protocol"] != "chat":
        raise ValueError("只有 Chat 端点支持模型列表")
    try:
        return {"models": list(models.model_catalog(with_key(item)))}
    except (OSError, RuntimeError, KeyError, TypeError) as exc:
        raise ValueError(f"获取模型列表失败：{exc}") from exc


def resolve(config, key):
    if key not in available(config):
        raise ValueError("模型配置不存在")
    return with_key(available(config)[key])


def change(db, action, data):
    config = load(db)
    items = available(config)
    if action == "select":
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
            raw_projects = data["local_only_projects"]
            if not isinstance(raw_projects, list) or len(raw_projects) > 100:
                raise ValueError("local_only_projects 需为最多 100 项的项目名称列表")
            cleaned_projects = []
            seen_projects = set()
            for entry in raw_projects:
                if not isinstance(entry, str) or len(entry) > 120 or any(ord(c) < 32 for c in entry):
                    raise ValueError("local_only_projects 包含无效项目名称")
                name = entry.strip()
                if name and name not in seen_projects:
                    seen_projects.add(name)
                    cleaned_projects.append(name)
            config["local_only_projects"] = cleaned_projects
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
    elif action in ("save", "delete"):
        key = str(data.get("id") or "")
        if key and key not in config["custom"]:
            raise ValueError("内置配置只读，或指定配置已删除")
        if key and db.execute("""SELECT 1 FROM tasks WHERE status IN ('queued','running')
                                AND (worker=? OR judge=?)""", (key, key)).fetchone():
            raise ValueError("此配置仍有未完成任务，请稍后修改")
        if action == "delete":
            active_judge = config["judge"] if config["mode"] not in ("rules", "direct") else ""
            if not key or key in (config["worker"], active_judge):
                raise ValueError("请先切换到其他模型")
            if key == config["judge"]:
                config["judge"] = "jev"
            del config["custom"][key]
            config.get("limits", {}).pop(key, None)
        else:
            item = clean(data, items.get(key))
            if key == config["worker"] and item["protocol"] != "chat":
                raise ValueError("当前生成模型必须支持聊天接口")
            pid = key or uuid.uuid4().hex
            config["custom"][pid] = item
            if item["protocol"] == "chat":
                existing_limits = (config.get("limits") or {}).get(pid) or default_limits(item)
                lim_patch = {k: data[k] for k in ("enabled", "concurrency", "timeout", "daily_budget", "context_limit") if k in data}
                if lim_patch or pid not in (config.get("limits") or {}):
                    config.setdefault("limits", {})[pid] = clean_limits(lim_patch, existing_limits)
            else:
                config.get("limits", {}).pop(pid, None)
    else:
        raise ValueError("未知配置操作")
    db.execute("UPDATE configuration SET data=? WHERE id=1", (json.dumps(config),))
    return public(config)


def test(config, data):
    key = str(data.get("id") or "")
    old = available(config).get(key)
    if old and old.get("builtin"):
        item = with_key(old)
    else:
        item = with_key(clean({**(old or {}), **data}, old))
    try:
        if item["protocol"] == "jev":
            models.decision("Fix a parser bug", 20, item)
        else:
            response = models.chat(item, [{"role": "user", "content": "Reply with OK only."}],
                                   "low", 256, 45)
            if not response["choices"][0]["message"].get("content"):
                raise ValueError("模型未返回文本")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise ValueError(f"连接测试失败：{exc}") from exc
    return {"message": "连接成功，已收到推理结果"}
