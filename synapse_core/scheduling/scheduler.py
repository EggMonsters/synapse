"""One CPU-side classifier. No model I/O under the queue's SQLite transaction."""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections import Counter
from typing import Any, Callable

import synapse_core.cache.affinity as affinity_mod
import synapse_core.cache.decision_cache as decision_cache_mod
import synapse_core.providers.config as provider_config
import synapse_core.scheduling.judge as judge_mod
import synapse_core.scheduling.rules as rules_mod


def shortcut(db: sqlite3.Connection, task: dict[str, Any]) -> tuple[str, str] | None:
    """Fast-path deterministic classification without invoking external classifier."""
    if task["mode"] == "direct":
        kind = task["kind"] if task["kind"] != "auto" else "code"
        return kind, "无中间层直连（跳过 Python/Jev）"
    if task["kind"] != "auto":
        return task["kind"], "指定类型"
    if task["mode"] == "jev_only":
        return None
    cached = decision_cache_mod.lookup_decision_cache(db, task)
    if cached:
        return cached
    if task["mode"] == "rules":
        return rules_mod.rule_kind(task["prompt"]), "Python 规则"
    return None


class Scheduler:
    """Async lookahead and synchronous task classifier with 3-failure / 60s breaker."""

    def __init__(
        self,
        engine: Any,
        *,
        decision_fn: Callable[..., tuple[str, float | None, int]] | None = None,
        resolve_provider_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        available_providers_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.engine = engine
        self._decision_fn = decision_fn
        self._resolve_provider_fn = resolve_provider_fn
        self._available_providers_fn = available_providers_fn
        self.event = threading.Event()
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.stats: Counter[str] = Counter()
        self.lock = threading.Lock()
        self.active: int | None = None
        self.failures: Counter[str] = Counter()
        self.until: Counter[str] = Counter()

    def _call_decision(self, prompt: str, deadline: float, judge: dict[str, Any]) -> tuple[str, float | None, int]:
        fn = self._decision_fn or judge_mod.decision
        return fn(prompt, deadline, judge)

    def _available_providers(self, config: dict[str, Any]) -> dict[str, dict[str, Any]]:
        fn = self._available_providers_fn or provider_config.available
        return fn(config)

    def _resolve_provider(self, config: dict[str, Any], key: str) -> dict[str, Any]:
        fn = self._resolve_provider_fn or provider_config.resolve
        return fn(config, key)

    def snapshot(self, db: sqlite3.Connection, config: dict[str, Any]) -> dict[str, Any]:
        judge = self._available_providers(config)[config["judge"]]
        ready = db.execute("SELECT count(*) FROM tasks WHERE status='queued' AND planned!=''").fetchone()[0]
        artifacts = db.execute("SELECT count(*) FROM artifact_cache").fetchone()[0]
        with self.lock:
            stats = {
                key: self.stats[key]
                for key in (
                    "calls",
                    "hits",
                    "fallback",
                    "failures",
                    "cached_tokens",
                    "prompt_tokens",
                    "cache_samples",
                    "decision_tokens",
                    "used",
                    "decision_ms",
                    "artifact_hits",
                    "cache_reorders",
                )
            }
            cooldown = max(0, math.ceil(self.until[judge["revision"]] - time.monotonic()))
            return dict(
                stats,
                ready=ready,
                active=self.active,
                cooldown=cooldown,
                artifacts=artifacts,
                judge="Python 规则" if config["mode"] == "rules" else judge["name"],
                mode=config["mode"],
                lookahead=config["lookahead"],
                timeout=config["timeout"],
            )

    def record(self, **counts: int) -> None:
        with self.lock:
            self.stats.update(counts)

    def ask(self, task: dict[str, Any], judge: dict[str, Any]) -> tuple[str, str]:
        key = judge["revision"]
        start = time.monotonic()
        with self.lock:
            if self.until[key] > start:
                return "", "决策暂时熔断"
            if self.active is not None:
                return "", "决策模型忙"
            self.active = task["id"]
            self.stats["calls"] += 1
        try:
            judge_mod.clear_decision_margin()
            kind, confidence, tokens = self._call_decision(task["prompt"], task["deadline"], judge)
            margin = judge_mod.pop_decision_margin()
            self.record(decision_tokens=tokens)
            if time.monotonic() - start > task["deadline"]:
                raise TimeoutError()
            with self.lock:
                self.failures[key] = 0
            if task["mode"] == "jev_only":
                conf_txt = f" ({confidence:.0%})" if confidence is not None else ""
                return kind, f"{judge['name']} 独立决策{conf_txt}"
            if confidence is not None and not judge_mod.jev_accept(confidence, margin):
                return "", f"置信度不足 {confidence:.0%}"
            source = "预分析" if task["mode"] == "async" else "同步分类"
            return kind, f"{judge['name']} {source}"
        except (
            TimeoutError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
            OverflowError,
        ) as exc:
            with self.lock:
                self.stats["failures"] += 1
                self.failures[key] += 1
                if self.failures[key] >= 3:
                    self.until[key] = time.monotonic() + 60
                    self.failures[key] = 0
            return "", "决策超时" if isinstance(exc, TimeoutError) else "决策接口异常"
        finally:
            judge_mod.clear_decision_margin()
            with self.lock:
                self.stats["decision_ms"] += round((time.monotonic() - start) * 1000)
                self.active = None

    def prepare(self, task: dict[str, Any]) -> tuple[str, str]:
        with self.engine.connect() as db:
            known = shortcut(db, task)
            if known:
                return known
            judge = self._resolve_provider(provider_config.load(db), task["judge"])
        start = time.monotonic()
        kind, reason = self.ask(task, judge)
        ms = round((time.monotonic() - start) * 1000)
        if not kind:
            if task["mode"] == "jev_only":
                return "code", f"{reason} {ms}ms（仅 Jev 模式，不回退 Python）"
            return rules_mod.rule_kind(task["prompt"]), f"{reason} {ms}ms，回退 Python"
        return kind, f"{reason} {ms}ms"

    def classify(self, task: dict[str, Any]) -> tuple[str, str]:
        if task["mode"] == "direct":
            with self.engine.connect() as db:
                return shortcut(db, task)  # type: ignore[return-value]
        if task["mode"] == "jev_only":
            kind, reason = self.prepare(task)
            if "不回退 Python" in reason:
                self.record(fallback=1)
            elif task["kind"] == "auto":
                self.record(used=1)
            return kind, reason
        if task["planned"]:
            kind, reason = task["planned"], task["reason"]
        elif task["mode"] == "async":
            with self.engine.connect() as db:
                known = shortcut(db, task)
            kind, reason = known or (rules_mod.rule_kind(task["prompt"]), "预分析未就绪，回退 Python")
        else:
            kind, reason = self.prepare(task)
        if reason.startswith(("已验收分类缓存", "相似任务决策缓存")):
            self.record(hits=1)
        elif "回退 Python" in reason:
            self.record(fallback=1)
        elif task["kind"] == "auto" and task["mode"] != "rules":
            self.record(used=1)
        return kind, reason

    def next_task(self) -> dict[str, Any] | None:
        with self.engine.connect() as db:
            if not db.execute("SELECT 1 FROM tasks WHERE status='running'").fetchone():
                return None
            config = provider_config.load(db)
            limit = config["lookahead"]
            rows = [
                dict(t)
                for t in db.execute(
                    "SELECT * FROM tasks WHERE status='queued' ORDER BY lab ASC, priority DESC, id ASC LIMIT ?",
                    (limit,),
                )
            ]
            if getattr(self.engine, "cache_aware", False) and getattr(self.engine, "last_affinity", None):
                last = self.engine.last_affinity
                rows.sort(
                    key=lambda t: (
                        t.get("lab", 0),
                        -int(t.get("priority") or 0),
                        -affinity_mod.affinity_score(t, last),
                        t["id"],
                    )
                )
            for t in rows:
                if t["mode"] != "async" or t["kind"] != "auto" or t["planned"]:
                    continue
                if hasattr(self.engine, "deps_ready") and not self.engine.deps_ready(db, t):
                    continue
                return t
            return None

    def run(self) -> None:
        while not self.engine.stopping.is_set():
            self.event.clear()
            task = self.next_task()
            if not task:
                self.event.wait(2)
                continue
            try:
                kind, reason = self.prepare(task)
            except ValueError:
                kind, reason = rules_mod.rule_kind(task["prompt"]), "配置不可用，回退 Python"
            if self.engine.stopping.is_set():
                return
            with self.engine.connect(True) as db:
                db.execute(
                    "UPDATE tasks SET planned=?,reason=? WHERE id=? AND status='queued'",
                    (kind, reason, task["id"]),
                )
