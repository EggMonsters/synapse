"""Explicit endpoint selection for experiments without mutating live Synapse settings."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

import synapse_core.providers.config as provider_config
import synapse_core.providers.discovery as discovery_mod
from synapse_core.common import get_data_dir, is_loopback_url

DATA = get_data_dir()
LIVE_DB = DATA / "tasks.sqlite3"


def saved_config() -> dict[str, Any]:
    """Read saved provider configuration from ``LIVE_DB`` in read-only mode (or fresh default)."""
    if LIVE_DB.is_file():
        with closing(sqlite3.connect(LIVE_DB.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='configuration'").fetchone():
                return provider_config.load(db)
    with closing(sqlite3.connect(":memory:")) as db:
        provider_config.init(db)
        return provider_config.load(db)


def selected(
    config: dict[str, Any],
    pid: str,
    *,
    local: bool = False,
    judge: bool = False,
) -> dict[str, Any]:
    """Resolve an explicitly chosen experiment endpoint with optional loopback-only enforcement."""
    if not pid:
        raise ValueError("请显式选择实验端点 ID")
    item = provider_config.resolve(config, pid)
    if not judge and item["protocol"] != "chat":
        raise ValueError("生成端点必须支持 Chat Completions")
    if not item["url"]:
        raise ValueError(f"端点 {pid} 尚未配置，请先设置地址或选择其他端点")
    if local and not is_loopback_url(item["url"]):
        raise ValueError(f"本机实验只允许回环地址，已拒绝端点 {pid}")
    if item["protocol"] == "chat" and not item["model"]:
        info = discovery_mod.discover(item)
        if not info["online"]:
            raise ValueError(info["error"])
        item["model"] = info["id"]
    return item


def local_run(worker: str = "local", judge: str | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Use only the requested loopback worker and optional judge in a temporary engine."""
    cfg = saved_config()
    generation = selected(cfg, worker, local=True)
    decision = selected(cfg, judge, local=True, judge=True) if judge else None
    return cfg, generation, decision


def configure_engine(
    db: sqlite3.Connection,
    source: dict[str, Any],
    worker: str,
    judge: str | None,
    mode: str,
) -> None:
    """Copy only the selected endpoint definitions (never resolved keys) into an isolated DB."""
    cfg = provider_config.load(db)
    keys = {worker, judge}
    cfg["custom"] = {k: v for k, v in source["custom"].items() if k in keys}
    cfg["limits"] = {k: v for k, v in source.get("limits", {}).items() if k in keys}
    if "endpoint_version" not in source:
        cfg.pop("endpoint_version", None)
    db.execute("UPDATE configuration SET data=? WHERE id=1", (json.dumps(cfg),))
    provider_config.change(
        db,
        "select",
        {
            "worker": worker,
            "judge": judge or "rules",
            "mode": mode,
            "pool_mode": "single",
            "strategy_mode": "LOCAL_FIRST",
        },
    )
