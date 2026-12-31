"""Worker health tracking, concurrency slots, privacy/budget guards, and pool selection."""

from __future__ import annotations

import math
import threading
import time
from collections import Counter
from typing import Any, Callable

import synapse_core.cache.affinity as affinity_mod
import synapse_core.context.budget as budget_mod
import synapse_core.providers.config as provider_config
import synapse_core.providers.discovery as discovery_mod
from synapse_core.common import is_loopback_url


def _pending_worker_info(item: dict[str, Any]) -> dict[str, Any]:
    return dict(
        id=item["model"],
        url=item["url"],
        online=False,
        context=int(item.get("context_limit") or 0),
        error="检测中",
        revision=item["revision"],
        effort=item["effort"],
    )


class WorkerPool:
    """Manages heterogeneous generation workers, concurrency limits, cooldowns, and routing."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.info: dict[str, Any] = dict(
            id="", url="", online=False, context=0, error="检测中", revision="", effort=False
        )
        self.jev: bool = False
        self.workers_info: dict[str, dict[str, Any]] = {}
        self.active_by_worker: Counter[str] = Counter()
        self.worker_failures: Counter[str] = Counter()
        self.worker_until: dict[str, float] = {}
        self.last_affinity: dict[str, Any] | None = None
        self.last_affinity_by_worker: dict[str, dict[str, Any]] = {}

    def init_from_config(
        self,
        config: dict[str, Any],
        *,
        available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        items = (available_fn or provider_config.available)(config)
        primary = items[config["worker"]]
        self.info = _pending_worker_info(primary)
        for wid, item in items.items():
            if item.get("protocol") == "chat":
                self.workers_info[wid] = _pending_worker_info(item)

    def sync_providers(
        self,
        config: dict[str, Any],
        *,
        available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        items = (available_fn or provider_config.available)(config)
        worker = items[config["worker"]]
        if (
            self.info.get("revision") != worker["revision"]
            or self.info.get("id") != worker["model"]
            or self.info.get("url") != worker["url"]
        ):
            self.info = _pending_worker_info(worker)
        for wid, item in items.items():
            if item.get("protocol") != "chat":
                continue
            prev = self.workers_info.get(wid) or {}
            if (
                prev.get("revision") != item["revision"]
                or prev.get("url") != item["url"]
                or prev.get("id") != item["model"]
            ):
                self.workers_info[wid] = _pending_worker_info(item)
        for stale in list(self.workers_info):
            if stale not in items:
                self.workers_info.pop(stale, None)
        if config["mode"] == "rules":
            self.jev = False

    def probe_once(
        self,
        config: dict[str, Any],
        *,
        available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
        resolve_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        discover_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        judge_online_fn: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        avail = available_fn or provider_config.available
        resolve = resolve_fn or provider_config.resolve
        discover = discover_fn or discovery_mod.discover
        judge_check = judge_online_fn or discovery_mod.judge_online

        items = avail(config)
        worker = resolve(config, config["worker"])
        try:
            self.info = discover(worker)
        except Exception as exc:
            self.info = dict(
                id=worker["model"],
                url=worker["url"],
                online=False,
                context=int(worker.get("context_limit") or 0),
                error=str(exc),
                revision=worker["revision"],
                effort=worker["effort"],
            )
        self.workers_info[config["worker"]] = dict(self.info)

        if config.get("pool_mode") == "pool":
            for wid, item in items.items():
                if wid == config["worker"] or item.get("protocol") != "chat" or not item.get("enabled", True):
                    continue
                try:
                    resolved = resolve(config, wid)
                    self.workers_info[wid] = discover(resolved)
                except Exception as exc:
                    self.workers_info[wid] = dict(
                        id=item["model"],
                        url=item["url"],
                        online=False,
                        context=int(item.get("context_limit") or 0),
                        error=str(exc),
                        revision=item["revision"],
                        effort=item["effort"],
                    )

        if config["mode"] == "rules":
            self.jev = False
        else:
            try:
                judge = resolve(config, config["judge"])
                self.jev = bool(judge_check(judge))
            except Exception:
                self.jev = False

    def worker_context_window(self, worker_id: str, worker_cfg: dict[str, Any]) -> int:
        info = self.workers_info.get(worker_id) or (self.info if worker_id == "local" else {})
        return int(worker_cfg.get("context_limit") or info.get("context") or 0)

    def live_context_windows(self) -> dict[str, int]:
        windows: dict[str, int] = {}
        if int(self.info.get("context") or 0) > 0:
            if self.info.get("id"):
                windows[self.info["id"]] = int(self.info["context"])
            windows["local"] = int(self.info["context"])
        for wid, info in self.workers_info.items():
            ctx = int((info or {}).get("context") or 0)
            if ctx > 0:
                windows[wid] = ctx
                if info.get("id"):
                    windows[info["id"]] = ctx
        return windows

    def snapshot(
        self,
        config: dict[str, Any],
        usage_map: dict[str, dict[str, int]],
        *,
        available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> list[dict[str, Any]]:
        items = (available_fn or provider_config.available)(config)
        now_t = time.monotonic()
        with self.lock:
            active_copy = dict(self.active_by_worker)
            until_copy = dict(self.worker_until)
        result = []
        for wid, item in items.items():
            if item.get("protocol") != "chat":
                continue
            info = self.workers_info.get(wid) or (self.info if wid == config["worker"] else {})
            cooldown = max(0, math.ceil(until_copy.get(wid, 0) - now_t))
            u = usage_map.get(wid) or {"tokens": 0, "calls": 0}
            result.append(
                {
                    "id": wid,
                    "name": item["name"],
                    "model": item["model"] or info.get("id", ""),
                    "url": item["url"],
                    "is_local": is_loopback_url(item["url"]),
                    "builtin": bool(item.get("builtin", False)),
                    "effort": bool(item.get("effort", False)),
                    "enabled": bool(item.get("enabled", True)),
                    "online": bool(info.get("online", False)),
                    "context": int(info.get("context") or item.get("context_limit") or 0),
                    "error": info.get("error", ""),
                    "concurrency": int(item.get("concurrency") or 1),
                    "active": int(active_copy.get(wid, 0)),
                    "timeout": int(item.get("timeout") or 420),
                    "daily_budget": int(item.get("daily_budget") or 0),
                    "daily_tokens": u["tokens"],
                    "daily_calls": u["calls"],
                    "cooldown": cooldown,
                }
            )
        return result

    def _is_eligible_pool_worker(
        self,
        wid: str,
        worker_cfg: dict[str, Any],
        *,
        preferred: str,
        project_local_only: bool,
        high_end_blocked: bool,
        now_t: float,
        usage_map: dict[str, dict[str, int]],
    ) -> bool:
        if worker_cfg.get("protocol") != "chat" or not worker_cfg.get("url"):
            return False
        w_is_local = is_loopback_url(worker_cfg.get("url") or "")
        if (project_local_only or high_end_blocked) and not w_is_local:
            return False
        if preferred and wid != preferred:
            return False
        if not preferred and not worker_cfg.get("enabled", True):
            return False
        if self.worker_until.get(wid, 0) > now_t:
            return False
        conc = int(worker_cfg.get("concurrency") or 1)
        if int(self.active_by_worker[wid]) >= conc:
            return False
        budget = int(worker_cfg.get("daily_budget") or 0)
        if budget > 0 and usage_map.get(wid, {}).get("tokens", 0) >= budget:
            return False
        return True

    def _score_pool_worker(
        self,
        wid: str,
        worker_cfg: dict[str, Any],
        *,
        task: dict[str, Any],
        primary_worker: str,
        strategy_mode: str,
        est_tokens: int,
        local_ctx_win: int,
        profs: list[dict[str, Any]],
    ) -> float:
        score = 0.0
        w_is_local = is_loopback_url(worker_cfg.get("url") or "")
        ctx_win = self.worker_context_window(wid, worker_cfg)
        if ctx_win > 0:
            score += 50.0 if (est_tokens + 512 <= ctx_win) else -100.0
        if strategy_mode == "LOCAL_FIRST" and w_is_local:
            score += 80.0
        elif strategy_mode == "FAST" and (not w_is_local or (ctx_win >= 32768 and ctx_win > local_ctx_win)):
            score += 60.0
        last_aff = self.last_affinity_by_worker.get(wid)
        if last_aff:
            score += affinity_mod.affinity_score(task, last_aff) * 0.4
        if int(self.active_by_worker[wid]) == 0:
            score += 10.0
        matching = [
            p for p in profs if p["model"] == worker_cfg["model"] and p.get("revision") == worker_cfg["revision"]
        ]
        if matching:
            tot = sum(p["total"] for p in matching)
            pas = sum(p["passed"] for p in matching)
            score += 20.0 * ((pas + 1) / (tot + 2))
        if wid == primary_worker:
            score += 1.0
        return score

    def select_worker_for_task(
        self,
        config: dict[str, Any],
        task: dict[str, Any],
        usage_map: dict[str, dict[str, int]],
        profs: list[dict[str, Any]],
        *,
        available_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> str | None:
        """Select the highest-scoring eligible worker under privacy, budget, and concurrency guards."""
        items = (available_fn or provider_config.available)(config)
        now_t = time.monotonic()
        project_local_only = (task.get("project") or "") in set(config.get("local_only_projects") or ())
        high_end_budget = int(config.get("high_end_daily_budget") or 0)
        high_end_calls_today = sum(
            int((usage_map.get(k) or {}).get("calls", 0))
            for k, cfg in items.items()
            if cfg.get("protocol") == "chat" and not is_loopback_url(cfg.get("url") or "")
        )
        high_end_blocked = high_end_budget > 0 and high_end_calls_today >= high_end_budget

        if config.get("pool_mode", "single") != "pool":
            wid = task.get("preferred_worker") or task["worker"]
            w = items.get(wid)
            if not w or w.get("protocol") != "chat":
                return None
            w_is_local = is_loopback_url(w.get("url") or "")
            if (project_local_only or high_end_blocked) and not w_is_local:
                return None
            budget = int(w.get("daily_budget") or 0)
            if budget > 0 and usage_map.get(wid, {}).get("tokens", 0) >= budget:
                return None
            return wid

        preferred = task.get("preferred_worker") or ""
        strategy_mode = config.get("strategy_mode") or "LOCAL_FIRST"
        est_tokens = budget_mod.estimate_tokens((task.get("context") or "") + "\n" + (task.get("prompt") or "")) + 200
        local_ctx_win = self.worker_context_window("local", items.get("local") or {}) if "local" in items else 0
        best_wid: str | None = None
        best_score = -10**9

        for wid, w in items.items():
            if not self._is_eligible_pool_worker(
                wid,
                w,
                preferred=preferred,
                project_local_only=project_local_only,
                high_end_blocked=high_end_blocked,
                now_t=now_t,
                usage_map=usage_map,
            ):
                continue
            score = self._score_pool_worker(
                wid,
                w,
                task=task,
                primary_worker=config["worker"],
                strategy_mode=strategy_mode,
                est_tokens=est_tokens,
                local_ctx_win=local_ctx_win,
                profs=profs,
            )
            if score > best_score:
                best_score = score
                best_wid = wid
        return best_wid

    def release_slot(self, worker_id: str) -> None:
        with self.lock:
            if self.active_by_worker[worker_id] > 0:
                self.active_by_worker[worker_id] -= 1

    def record_success(self, worker_id: str, task: dict[str, Any]) -> None:
        with self.lock:
            self.worker_failures[worker_id] = 0
            if not task.get("lab"):
                aff = affinity_mod.task_affinity(task)
                self.last_affinity = aff
                self.last_affinity_by_worker[worker_id] = aff

    def record_failure(self, worker_id: str) -> None:
        with self.lock:
            self.worker_failures[worker_id] += 1
            if self.worker_failures[worker_id] >= 3:
                self.worker_until[worker_id] = time.monotonic() + 60
                self.worker_failures[worker_id] = 0
