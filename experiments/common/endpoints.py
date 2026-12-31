"""Shared experiment endpoint resolution with remote-spend safety guardrails."""

from __future__ import annotations

import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import experiments.common.config as exp_config
import experiments.common.pricing as pricing_mod
import synapse_core.providers.config as provider_config
from synapse_core.common import is_loopback_url


def load_saved_config(data_dir: str | Path | None = None) -> dict[str, Any]:
    """Load saved Synapse provider configuration from ``data_dir``, ``LIVE_DB``, or ``SYNAPSE_DATA``."""
    if data_dir:
        db_path = Path(data_dir) / "tasks.sqlite3"
        if db_path.is_file():
            with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='configuration'").fetchone():
                    return provider_config.load(db)
        raise ValueError(f"在 {db_path} 未找到 Synapse 配置数据库")
    if exp_config.LIVE_DB.is_file():
        return exp_config.saved_config()
    env_dir = os.getenv("SYNAPSE_DATA", "").strip()
    if env_dir:
        return load_saved_config(env_dir)
    return exp_config.saved_config()


def resolve_experiment_endpoints(
    *,
    worker_id: str | None = None,
    judge_id: str | None = None,
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    data_dir: str | Path | None = None,
    require_worker: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, bool]:
    """Resolve worker & judge endpoints with strict remote-spend guardrails."""
    cfg = load_saved_config(data_dir=data_dir)
    worker = None
    is_remote = False
    pricing = None

    if require_worker:
        pid = worker_id or "local"
        worker = exp_config.selected(cfg, pid, local=False)
        is_remote = not is_loopback_url(worker["url"])
        if is_remote:
            if not allow_remote:
                raise ValueError(
                    f"端点 {pid} ({worker['url']}) 为非回环远端地址；"
                    "必须显式传入 --allow-remote、--pricing <file> 和 --max-usd <上限> 才允许调用"
                )
            if not pricing_path:
                raise ValueError("调用远端付费端点必须提供 --pricing <计价JSON路径>")
            if isinstance(max_usd, bool) or not isinstance(max_usd, (int, float)) or not math.isfinite(max_usd) or max_usd <= 0:
                raise ValueError("调用远端付费端点必须设置大于 0 的硬性费用上限 --max-usd")
            pricing = pricing_mod.load_pricing(pricing_path, expected_model=worker["model"])
        elif pricing_path:
            pricing = pricing_mod.load_pricing(pricing_path, expected_model=worker["model"])

    judge = None
    if judge_id:
        judge = exp_config.selected(cfg, judge_id, local=True, judge=True)

    return worker, judge, pricing, is_remote
