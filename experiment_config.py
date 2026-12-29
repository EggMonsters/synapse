"""Explicit endpoint selection for experiments, without changing live settings."""
import json
import os
from pathlib import Path
import sqlite3

import models
import providers


DATA = Path(os.getenv("SYNAPSE_DATA", Path(__file__).resolve().parent / ".synapse"))
LIVE_DB = DATA / "tasks.sqlite3"


def saved_config():
    if LIVE_DB.is_file():
        with sqlite3.connect(LIVE_DB.resolve().as_uri() + "?mode=ro", uri=True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='configuration'").fetchone():
                return providers.load(db)
    with sqlite3.connect(":memory:") as db:
        providers.init(db)
        return providers.load(db)


def selected(config, pid, *, local=False, judge=False):
    if not pid:
        raise ValueError("请显式选择实验端点 ID")
    item = providers.resolve(config, pid)
    if not judge and item["protocol"] != "chat":
        raise ValueError("生成端点必须支持 Chat Completions")
    if not item["url"]:
        raise ValueError(f"端点 {pid} 尚未配置，请先设置地址或选择其他端点")
    if local and not providers.is_loopback_url(item["url"]):
        raise ValueError(f"本机实验只允许回环地址，已拒绝端点 {pid}")
    if item["protocol"] == "chat" and not item["model"]:
        info = models.discover(item)
        if not info["online"]:
            raise ValueError(info["error"])
        item["model"] = info["id"]
    return item


def local_run(worker="local", judge=None):
    """Use only the requested loopback worker and optional judge in a temporary engine."""
    cfg = saved_config()
    generation = selected(cfg, worker, local=True)
    decision = selected(cfg, judge, local=True, judge=True) if judge else None
    return cfg, generation, decision


def configure_engine(db, source, worker, judge, mode):
    # Copy only the selected endpoint definitions, never the resolved keys.
    cfg = providers.load(db)
    keys = {worker, judge}
    cfg["custom"] = {k: v for k, v in source["custom"].items() if k in keys}
    cfg["limits"] = {k: v for k, v in source.get("limits", {}).items() if k in keys}
    if "endpoint_version" not in source:
        cfg.pop("endpoint_version", None)
    db.execute("UPDATE configuration SET data=? WHERE id=1", (json.dumps(cfg),))
    providers.change(db, "select", {"worker": worker, "judge": judge or "rules",
                                   "mode": mode, "pool_mode": "single", "strategy_mode": "LOCAL_FIRST"})
