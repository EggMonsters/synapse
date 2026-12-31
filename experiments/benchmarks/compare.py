"""Reproducible 3-mode (rules / sync / async) benchmark for Synapse."""

if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)

import argparse
import ctypes
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import synapse_core.context.assembler as context_assembler
import synapse_core.core.engine as engine
import synapse_core.providers.config as providers
import synapse_core.providers.discovery as discovery_mod
import synapse_core.providers.http as http_mod
import synapse_core.scheduling.rules as rules_mod
import synapse_core.verification.lab as lab
from experiments.common.config import DATA
from synapse_core.common import get_repo_root, is_loopback_url

BASE = os.getenv("SYNAPSE_MODEL_URL", "").rstrip("/")
MODEL = os.getenv("SYNAPSE_MODEL", "")
JEV = os.getenv("SYNAPSE_JEV_URL", "").rstrip("/")

MODES = ("rules", "sync", "async")
ABLATION_MODES = ("direct", "rules", "jev_only", "async")
ABLATION_LABELS = {
    "direct": "无中间层直连模型 (direct)",
    "rules": "单独 Python 中间层 (rules)",
    "jev_only": "单独 Jev 决策 (jev_only)",
    "async": "完整混合版 Python + Jev (async)",
}
POLL_INTERVAL = 0.15
MODE_TIMEOUT = 2400

PROMPT_PREFIX = {
    "plan": "请规划并拆分以下任务，严格按题目要求的精确格式输出结果，不要使用任何 Markdown 代码围栏或多余文字：\n",
    "code": "请编写代码实现以下需求，严格按题目要求的精确格式输出结果，不要使用任何 Markdown 代码围栏或多余文字：\n",
    "fix": "请修复以下代码缺陷，严格按题目要求的精确格式输出结果，不要使用任何 Markdown 代码围栏或多余文字：\n",
    "review": "请审查以下代码并定位问题，严格按题目要求的精确格式输出结果，不要使用任何 Markdown 代码围栏或多余文字：\n",
    "docs": "请整理以下接口文档，严格按题目要求的精确格式输出结果，不要使用任何 Markdown 代码围栏或多余文字：\n",
}


def ensure_loopback(name, url):
    if not url:
        raise SystemExit(f"{name} 未配置，必须指向本机回环地址")
    if is_loopback_url(url):
        return
    raise SystemExit(f"{name} 必须指向本机回环地址，当前为：{url}")


def build_cases():
    cases = []
    for expected_kind, (title, raw_prompt) in lab.CASES.items():
        cases.append({
            "expected_kind": expected_kind,
            "title": title,
            "prompt": PROMPT_PREFIX[expected_kind] + raw_prompt,
        })
    return cases


def cpu_sample():
    if not hasattr(ctypes, "windll"):
        return None
    idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
    if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return idle.value, kernel.value + user.value


def cpu_percent(before):
    after = cpu_sample()
    if before and after and after[1] > before[1]:
        return round(100 * (1 - (after[0] - before[0]) / (after[1] - before[1])), 1)


def stop_engine(eng):
    eng.stopping.set()
    eng.wake.set()
    if hasattr(eng, "scheduler") and hasattr(eng.scheduler, "event"):
        eng.scheduler.event.set()
    if hasattr(eng, "refresh"):
        eng.refresh.set()
    if hasattr(eng, "join_inflight"):
        eng.join_inflight(timeout=15)
    threads = [getattr(eng, "worker", None)]
    if hasattr(eng, "scheduler"):
        threads.append(getattr(eng.scheduler, "worker", None))
    for attr in ("monitor_thread", "poller", "watcher"):
        threads.append(getattr(eng, attr, None))
    for thread in threads:
        if isinstance(thread, threading.Thread) and thread.is_alive():
            thread.join(timeout=15)


def run_mode(mode, cases):
    tempdir = Path(tempfile.mkdtemp(prefix=f"synapse-compare-{mode}-"))
    eng = None
    try:
        eng = engine.Engine(tempdir / "tasks.sqlite3")
        with eng.connect(True) as db:
            providers.change(db, "select", {"mode": mode})
        eng.start()

        submitted = []
        graded = set()
        cpu_start = cpu_sample()
        wall_start = time.monotonic()

        for case in cases:
            task = eng.submit({
                "title": case["title"],
                "prompt": case["prompt"],
                "kind": "auto",
                "effort": "low",
                "project": "默认项目",
            })
            submitted.append((task["id"], case["expected_kind"]))

        deadline = wall_start + MODE_TIMEOUT
        while True:
            state = eng.state()
            by_id = {t["id"]: t for t in state["tasks"]}
            all_done = True
            for task_id, expected_kind in submitted:
                t = by_id[task_id]
                status = t["status"]
                if status == "review" and task_id not in graded:
                    err = lab.grade(expected_kind, t["output"])
                    if err:
                        eng.action(task_id, "reject", {"evidence": err})
                    else:
                        eng.action(task_id, "approve", {"evidence": "lab.grade passed"})
                    graded.add(task_id)
                    all_done = False
                elif status not in ("passed", "failed", "cancelled"):
                    all_done = False
            if all_done:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"mode={mode} exceeded {MODE_TIMEOUT}s timeout")
            time.sleep(POLL_INTERVAL)

        wall_s = time.monotonic() - wall_start
        system_cpu = cpu_percent(cpu_start)
        final_state = eng.state()
        by_id = {t["id"]: t for t in final_state["tasks"]}
        sched = final_state.get("scheduler") or {}

        records = []
        for task_id, expected_kind in submitted:
            t = by_id[task_id]
            records.append({
                "id": task_id,
                "expected_kind": expected_kind,
                "actual_kind": t["kind"],
                "kind_correct": t["kind"] == expected_kind,
                "status": t["status"],
                "quality_pass": t["status"] == "passed",
                "ms": t["ms"],
                "tokens": t["tokens"],
                "reason": t["reason"],
                "error": t["error"],
                "evidence": t["evidence"],
            })

        total = len(records)
        kind_correct = sum(1 for r in records if r["kind_correct"])
        quality_passed = sum(1 for r in records if r["quality_pass"])
        gen_tokens = sum(r["tokens"] for r in records)
        decision_tokens = int(sched.get("decision_tokens") or 0)
        prompt_tokens = int(sched.get("prompt_tokens") or 0)
        cached_tokens = int(sched.get("cached_tokens") or 0)
        cache_samples = int(sched.get("cache_samples") or 0)
        cache_fraction = (
            round(cached_tokens / prompt_tokens, 4)
            if prompt_tokens > 0 and cache_samples > 0
            else None
        )

        return {
            "mode": mode,
            "tasks_total": total,
            "kind_accuracy": {
                "correct": kind_correct,
                "total": total,
                "rate": round(kind_correct / total, 4) if total else 0.0,
            },
            "quality_pass": {
                "passed": quality_passed,
                "total": total,
                "rate": round(quality_passed / total, 4) if total else 0.0,
            },
            "wall_ms": round(wall_s * 1000),
            "wall_s": round(wall_s, 3),
            "task_ms_sum": sum(r["ms"] for r in records),
            "tokens": {
                "generation_tokens": gen_tokens,
                "decision_tokens": decision_tokens,
                "total_tokens": gen_tokens + decision_tokens,
            },
            "cache": {
                "fraction": cache_fraction,
                "cached_tokens": cached_tokens,
                "prompt_tokens": prompt_tokens,
                "samples": cache_samples,
            },
            "scheduler": {
                "calls": int(sched.get("calls") or 0),
                "used": int(sched.get("used") or 0),
                "fallback": int(sched.get("fallback") or 0),
                "failures": int(sched.get("failures") or 0),
                "hits": int(sched.get("hits") or 0),
                "decision_ms": int(sched.get("decision_ms") or 0),
                "judge": sched.get("judge", ""),
            },
            "system_cpu_pct": system_cpu,
            "tasks": records,
        }
    finally:
        if eng is not None:
            stop_engine(eng)
        shutil.rmtree(tempdir)


def build_cache_cases():
    """Interleaved 2-module workload (A1, B1, A2, B2, plus read-only repeat A1) using real repo files."""
    root = get_repo_root()
    mod_a = "--- 文件: synapse_core/scheduling/scheduler.py ---\n" + (root / "synapse_core" / "scheduling" / "scheduler.py").read_text(encoding="utf-8")
    mod_b = "--- 文件: synapse_core/providers/config.py ---\n" + (root / "synapse_core" / "providers" / "config.py").read_text(encoding="utf-8")
    return [
        {
            "label": "A1-scheduler-docs",
            "title": "整理调度器公开方法",
            "kind": "docs",
            "prompt": "仅用 3 行以内列出 scheduler.py 中 Scheduler 类的公开方法名及其一句话职责，不要输出代码块。",
            "context": mod_a,
        },
        {
            "label": "B1-providers-docs",
            "title": "整理接口配置公开函数",
            "kind": "docs",
            "prompt": "仅用 3 行以内列出 providers.py 中主要公开函数名及其一句话职责，不要输出代码块。",
            "context": mod_b,
        },
        {
            "label": "A2-scheduler-review",
            "title": "审查调度器熔断与回退",
            "kind": "review",
            "prompt": "仅用 3 行以内指出 scheduler.py 在熔断与回退逻辑中可能存在的 1 个边界注意点，不要输出代码块。",
            "context": mod_a,
        },
        {
            "label": "B2-providers-review",
            "title": "审查接口密钥安全边界",
            "kind": "review",
            "prompt": "仅用 3 行以内指出 providers.py 在密钥保护或 URL 校验中的 1 个安全边界点，不要输出代码块。",
            "context": mod_b,
        },
        {
            "label": "A3-scheduler-plan",
            "title": "规划调度器观测指标",
            "kind": "plan",
            "prompt": "仅用 3 行以内说明 scheduler.py 的 snapshot 返回字段如何覆盖调度状态与熔断冷却，不要输出代码块。",
            "context": mod_a,
        },
        {
            "label": "A1-repeat-docs",
            "title": "重复查询调度器公开方法",
            "kind": "docs",
            "prompt": "仅用 3 行以内列出 scheduler.py 中 Scheduler 类的公开方法名及其一句话职责，不要输出代码块。",
            "context": mod_a,
        },
    ]


def run_cache_variant(name, cases, *, layered, cache_aware, artifact_cache):
    tempdir = Path(tempfile.mkdtemp(prefix=f"synapse-cache-{name}-"))
    eng = None
    try:
        eng = engine.Engine(tempdir / "tasks.sqlite3")
        eng.layered_prompt = layered
        eng.cache_aware = cache_aware
        eng.artifact_cache_enabled = artifact_cache
        with eng.connect(True) as db:
            providers.change(db, "select", {"mode": "async" if JEV else "rules"})

        # Submit the first 5 interleaved tasks BEFORE starting worker so cache-aware queue sees all of them!
        submitted = []
        for case in cases[:-1]:
            task = eng.submit({
                "title": case["title"],
                "prompt": case["prompt"],
                "context": case["context"],
                "kind": case["kind"],
                "effort": "low",
                "project": "CacheBench",
            })
            submitted.append((task["id"], case["label"]))

        cpu_start = cpu_sample()
        wall_start = time.monotonic()
        eng.start()

        approved = set()
        repeat_submitted = False
        execution_order = []
        deadline = wall_start + MODE_TIMEOUT

        while True:
            state = eng.state()
            by_id = {t["id"]: t for t in state["tasks"]}
            all_done = True
            for task_id, label in list(submitted):
                t = by_id[task_id]
                st = t["status"]
                if st == "review" and task_id not in approved:
                    execution_order.append(label)
                    eng.action(task_id, "approve", {"evidence": "cache benchmark auto-approve"})
                    approved.add(task_id)
                    all_done = False
                elif st not in ("passed", "failed", "cancelled"):
                    all_done = False
            if all_done and not repeat_submitted:
                repeat = cases[-1]
                task = eng.submit({
                    "title": repeat["title"],
                    "prompt": repeat["prompt"],
                    "context": repeat["context"],
                    "kind": repeat["kind"],
                    "effort": "low",
                    "project": "CacheBench",
                })
                submitted.append((task["id"], repeat["label"]))
                repeat_submitted = True
                all_done = False
            if all_done:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"cache variant={name} exceeded timeout")
            time.sleep(POLL_INTERVAL)

        wall_s = time.monotonic() - wall_start
        system_cpu = cpu_percent(cpu_start)
        final_state = eng.state()
        by_id = {t["id"]: t for t in final_state["tasks"]}
        sched = final_state.get("scheduler") or {}
        records = []
        for task_id, label in submitted:
            t = by_id[task_id]
            records.append({
                "id": task_id,
                "label": label,
                "status": t["status"],
                "ms": t["ms"],
                "tokens": t["tokens"],
                "prompt_tokens": t.get("prompt_tokens"),
                "cached_tokens": t.get("cached_tokens"),
                "cache_hit": bool(t.get("cache_hit")),
                "reason": t["reason"],
            })
        prompt_tokens = int(sched.get("prompt_tokens") or 0)
        cached_tokens = int(sched.get("cached_tokens") or 0)
        cache_samples = int(sched.get("cache_samples") or 0)
        return {
            "variant": name,
            "execution_order": execution_order,
            "wall_ms": round(wall_s * 1000),
            "wall_s": round(wall_s, 3),
            "task_ms_sum": sum(r["ms"] for r in records),
            "generation_tokens": sum(r["tokens"] for r in records),
            "system_cpu_pct": system_cpu,
            "kv_cache": {
                "fraction": round(cached_tokens / prompt_tokens, 4) if prompt_tokens > 0 and cache_samples > 0 else None,
                "cached_tokens": cached_tokens,
                "prompt_tokens": prompt_tokens,
                "samples": cache_samples,
            },
            "cache_reorders": int(sched.get("cache_reorders") or 0),
            "artifact_hits": int(sched.get("artifact_hits") or 0),
            "tasks": records,
        }
    finally:
        if eng is not None:
            stop_engine(eng)
        shutil.rmtree(tempdir)


def run_local_stress():
    """Run a 6-task real workload on a short-context local model (e.g. 16K):
    - Tasks 1-3: AST precise extraction on large file engine.py (proves dramatic token reduction)
    - Task 4: DAG dependency (depends_on=[Task 1]) + write_files contract
    - Task 5: Oversized multi-file prompt (~20K+ raw tokens > 16K window) -> dynamic budget fitting succeeds live!
    - Task 6: Repeat of Task 1 read-only review -> engineering artifact cache hit (0ms)
    """
    root = get_repo_root()
    eng_rel = "synapse_core/core/engine.py"
    exec_rel = "synapse_core/execution/executor.py"
    pool_rel = "synapse_core/scheduling/worker_pool.py"
    raw_engine_text = (root / eng_rel).read_text(encoding="utf-8")
    raw_engine_chars = len(raw_engine_text)
    raw_engine_est_tokens = context_assembler.estimate_tokens(raw_engine_text)

    ctx_claim, meta_claim = context_assembler.assemble_files(
        [eng_rel], target_functions=["claim"], base_dir=root
    )
    ctx_select, meta_select = context_assembler.assemble_files(
        [pool_rel], target_functions=["select_worker_for_task"], base_dir=root
    )
    ctx_exec, meta_exec = context_assembler.assemble_files(
        [exec_rel], target_functions=["execute_body"], base_dir=root
    )

    # Deliberately oversized multi-file bundle (> 16,384 tokens raw) to prove real-time dynamic context fitting!
    big_files = (
        "synapse_core/core/engine.py",
        "synapse_core/cli/client.py",
        "synapse_core/providers/config.py",
        "synapse_core/cache/artifact_cache.py",
    )
    big_raw = "\n\n".join(
        f"--- 文件: {name} ---\n" + (root / name).read_text(encoding="utf-8")
        for name in big_files
    )
    # Trim just under engine's 36000-char field cap while still exceeding 16384 tokens when combined with prompt+cap=4096
    big_ctx = big_raw[:35500]
    big_raw_est_tokens = context_assembler.estimate_tokens(big_ctx)

    tempdir = Path(tempfile.mkdtemp(prefix="synapse-local-stress-"))
    eng = None
    try:
        eng = engine.Engine(tempdir / "tasks.sqlite3")
        with eng.connect(True) as db:
            providers.change(db, "select", {"mode": "async" if JEV else "rules", "pool_mode": "single"})
        eng.start()
        # Wait briefly for monitor() to discover live local context window (16384)
        for _ in range(30):
            if eng.info.get("context", 0) > 0:
                break
            time.sleep(0.1)
        live_ctx = eng.info.get("context", 0)

        cpu_start = cpu_sample()
        wall_start = time.monotonic()

        t1 = eng.submit({
            "project": "LocalStress", "kind": "review", "effort": "low",
            "title": "AST精准审查 claim",
            "prompt": "基于已提取的 Engine.claim 源码，用 2 句话说明它如何同时保证依赖就绪和文件写冲突隔离。",
            "context": ctx_claim, "read_files": [eng_rel], "target_function": "claim",
        })
        t2 = eng.submit({
            "project": "LocalStress", "kind": "review", "effort": "low",
            "title": "AST精准审查 _select_worker_for_task",
            "prompt": "基于已提取的 _select_worker_for_task 源码，用 2 句话列出它打分选择 Worker 时的主要维度。",
            "context": ctx_select, "read_files": [pool_rel], "target_function": "select_worker_for_task",
        })
        t3 = eng.submit({
            "project": "LocalStress", "kind": "docs", "effort": "low",
            "title": "AST精准总结 _execute_body",
            "prompt": "基于已提取的 _execute_body 源码，用 2 句话总结命中工程结果缓存与调用模型生成的分支区别。",
            "context": ctx_exec, "read_files": [exec_rel], "target_function": "execute_body",
        })
        t4 = eng.submit({
            "project": "LocalStress", "kind": "docs", "effort": "low",
            "title": "依赖任务汇总调度契约",
            "prompt": "用 2 句话总结 Synapse 中 depends_on 与 write_files 契约的作用，不要输出代码块。",
            "depends_on": [t1["id"]], "write_files": ["README.md"],
        })
        t5 = eng.submit({
            "project": "LocalStress", "kind": "docs", "effort": "low",
            "title": "超长多文件动态窗口适配",
            "prompt": "结合附带的多个核心模块文件，用 3 行以内列出 Synapse 核心模块的分工，不要输出代码块。",
            "context": big_ctx, "read_files": list(big_files),
        })

        tracked = [t1["id"], t2["id"], t3["id"], t4["id"], t5["id"]]
        approved = set()
        t6_id = None
        completion_order = []
        deadline = wall_start + MODE_TIMEOUT

        while True:
            st = eng.state()
            by_id = {t["id"]: t for t in st["tasks"]}
            all_done = True
            for tid in list(tracked):
                t = by_id[tid]
                if t["status"] == "review" and tid not in approved:
                    completion_order.append(tid)
                    eng.action(tid, "approve", {"evidence": "local stress test ok"})
                    approved.add(tid)
                    all_done = False
                elif t["status"] not in ("passed", "failed", "cancelled"):
                    all_done = False
            if t1["id"] in approved and t6_id is None and len(approved) >= 5:
                t6 = eng.submit({
                    "project": "LocalStress", "kind": "review", "effort": "low",
                    "title": "重复AST审查 claim（验证结果缓存）",
                    "prompt": "基于已提取的 Engine.claim 源码，用 2 句话说明它如何同时保证依赖就绪和文件写冲突隔离。",
                    "context": ctx_claim, "read_files": [eng_rel], "target_function": "claim",
                })
                t6_id = t6["id"]
                tracked.append(t6_id)
                all_done = False
            if all_done:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("local stress test exceeded timeout")
            time.sleep(POLL_INTERVAL)

        wall_s = time.monotonic() - wall_start
        sys_cpu = cpu_percent(cpu_start)
        final_st = eng.state()
        by_id = {t["id"]: t for t in final_st["tasks"]}
        rows = []
        for tid in tracked:
            t = by_id[tid]
            rows.append({
                "id": tid,
                "title": t["title"],
                "status": t["status"],
                "ms": t["ms"],
                "tokens": t["tokens"],
                "prompt_tokens": t.get("prompt_tokens"),
                "cached_tokens": t.get("cached_tokens"),
                "context_chars": t.get("context_chars"),
                "cache_hit": bool(t.get("cache_hit")),
                "depends_on": t.get("depends_on"),
                "reason": t["reason"],
                "error": t["error"],
                "output_preview": (t["output"] or "")[:160],
            })
        return {
            "model": MODEL,
            "live_context_window": live_ctx,
            "wall_s": round(wall_s, 3),
            "system_cpu_pct": sys_cpu,
            "ast_compression": {
                "raw_engine_chars": raw_engine_chars,
                "raw_engine_est_tokens": raw_engine_est_tokens,
                "claim_ast_chars": len(ctx_claim),
                "select_ast_chars": len(ctx_select),
                "execute_ast_chars": len(ctx_exec),
                "reduction_pct": round(100 * (1 - len(ctx_claim) / raw_engine_chars), 1),
            },
            "oversized_test": {
                "submitted_context_chars": len(big_ctx),
                "est_context_tokens": big_raw_est_tokens,
                "task_status": by_id[t5["id"]]["status"],
                "actual_prompt_tokens": by_id[t5["id"]].get("prompt_tokens"),
                "reason": by_id[t5["id"]]["reason"],
            },
            "dag_dependency_respected": completion_order.index(t1["id"]) < completion_order.index(t4["id"]),
            "artifact_cache_hit": bool(by_id[t6_id].get("cache_hit")),
            "all_passed": all(r["status"] == "passed" for r in rows),
            "scheduler": final_st.get("scheduler"),
            "tasks": rows,
        }
    finally:
        if eng is not None:
            stop_engine(eng)
        shutil.rmtree(tempdir)


JEV_IMPLICIT_CASES = [
    {
        "case_id": "fix-1",
        "expected_kind": "fix",
        "title": "邮箱含加号登录返回 500",
        "prompt": (
            "线上用户反馈邮箱里带 + 号时登录接口直接返回 500，普通邮箱则完全正常，"
            "日志里看到表单参数里的 + 号被转成了空格导致校验异常。"
            "请定位根因并给出最小改动和回归验证思路，控制在 4 行以内。"
        ),
    },
    {
        "case_id": "plan-1",
        "expected_kind": "plan",
        "title": "单体订单表迁往分片集群的阶段步骤",
        "prompt": (
            "我们要把现有单体 PostgreSQL 订单表平滑迁到按用户哈希分片的新集群，"
            "要求全程不停服且每阶段都能安全回滚。"
            "请按先后依赖列出 4 个可独立推进的里程碑以及各阶段完成的判定标准，控制在 5 行以内。"
        ),
    },
    {
        "case_id": "review-1",
        "expected_kind": "review",
        "title": "核查余额扣减接口的并发与越权隐患",
        "prompt": (
            "扣款接口先执行 SELECT balance 判断余额足够，再执行 UPDATE balance = balance - amount "
            "WHERE user_id = req.body.user_id。"
            "请按风险高低指出这段逻辑中的并发竞态或鉴权隐患、触发路径及改进建议，控制在 4 行以内。"
        ),
    },
    {
        "case_id": "docs-1",
        "expected_kind": "docs",
        "title": "新同学接入本地队列服务的快速上手指南",
        "prompt": (
            "团队新入职的后端同事还不熟悉本地任务队列怎么启动、提交作业和查看进度，"
            "需要一份简明的新人上手指南。"
            "请用 4 条要点写清首次启动步骤、常用 CLI 命令和待补充的环境前提。"
        ),
    },
    {
        "case_id": "code-1",
        "expected_kind": "code",
        "title": "编写固定时间窗内存限流函数",
        "prompt": (
            "请用 Python 写一个轻量函数 allow_request(bucket, key, limit, window_s, now)，"
            "用标准库字典按固定时间窗统计每个 key 的请求次数并返回布尔值决定是否放行。"
            "代码不超过 15 行，并附一条 assert 用例。"
        ),
    },
    {
        "case_id": "fix-2",
        "expected_kind": "fix",
        "title": "消费线程下游超时后内存持续上涨",
        "prompt": (
            "后台工作进程每逢上游接口偶发超时后，常驻内存就会每分钟上涨 20MB，"
            "排查发现失败的会话对象被不断追加到全局列表且从未清理，重试也没有退避上限。"
            "请定位导致泄漏与雪崩的症结并给出针对性改动与回归验证方法，控制在 4 行以内。"
        ),
    },
    {
        "case_id": "review-2",
        "expected_kind": "review",
        "title": "评估动态排序查询与静默异常捕获的隐患",
        "prompt": (
            "导出接口直接把前端传入的 sort_by 拼进 f\"ORDER BY {sort_by}\"，"
            "外层又写了 except Exception: return [] 把异常全部吞掉。"
            "请按严重程度列出这段写法隐藏的安全与排障风险、触发条件和修改建议，控制在 4 行以内。"
        ),
    },
    {
        "case_id": "plan-2",
        "expected_kind": "plan",
        "title": "多端登录改用短时令牌的落地路线",
        "prompt": (
            "准备把 Web、iOS 和后台定时任务统一从长效 Cookie 切换为短时 Access Token 加刷新机制，"
            "旧版客户端还需兼容两周。"
            "请给出分阶段落地路线，列出各阶段前置依赖、交付物和上线前核验方式，控制在 5 行以内。"
        ),
    },
    {
        "case_id": "docs-2",
        "expected_kind": "docs",
        "title": "整理支付回调接口的字段与状态码参考",
        "prompt": (
            "合作方需要接入我们的支付回调 POST /hooks/pay，请求体含必填 order_id、amount 和可选 coupon_code，"
            "处理成功返回 200，验签不通过返回 401。"
            "请写成面向外部开发者的简明接入参考，列出请求字段、状态码含义与未明确的验签细节，控制在 5 行以内。"
        ),
    },
    {
        "case_id": "code-2",
        "expected_kind": "code",
        "title": "编写命令行键值对参数解析函数",
        "prompt": (
            "请用 Python 编写纯函数 parse_kv(items)，把形如 [\"a=1\", \"b=x=y\"] 的字符串列表转为字典，"
            "遇到不含等号的项抛出 ValueError。"
            "代码控制在 12 行以内，并附上一条边界输入 assert 校验。"
        ),
    },
]

ARTIFACT_KINDS = frozenset({"plan", "review", "docs"})


def auto_baseline_effort(kind):
    return "low" if kind in ("docs", "code") else "medium"


_auto_baseline_effort = auto_baseline_effort


def check_implicit_alignment(expected_kind, output):
    text = (output or "").strip()
    lower = text.lower()
    has_code_fence = "```" in text
    if not text:
        return {"aligned": False, "signals": {}, "has_code_fence": False}

    if expected_kind == "plan":
        signals = {
            "has_steps_or_deps": any(k in text for k in ("1.", "1、", "阶段", "里程碑", "依赖", "前置")),
            "has_acceptance": any(k in text for k in ("验收", "判定", "核验", "标准", "回滚", "校验")),
        }
    elif expected_kind == "code":
        signals = {
            "has_func_def": "def " in text,
            "has_assertion": "assert" in lower,
        }
    elif expected_kind == "fix":
        signals = {
            "has_root_cause": any(k in text for k in ("根因", "原因", "症结", "导致", "空格", "未清理", "泄漏", "编码")),
            "has_patch_and_verify": any(k in text for k in ("改动", "修改", "修复", "清理", "退避", "上限", "回归", "验证", "测试")),
        }
    elif expected_kind == "review":
        signals = {
            "has_risk_severity": any(k in text for k in ("高", "严重", "危", "风险", "隐患", "注入", "竞态", "越权")),
            "has_trigger_and_fix": any(k in text for k in ("触发", "路径", "条件", "建议", "白名单", "锁", "鉴权", "记录")),
        }
    else:  # docs
        signals = {
            "has_structured_guide": any(k in text for k in ("1.", "1、", "-", "200", "401", "order_id", "启动")),
            "notes_missing_or_prereq": any(k in text for k in ("未明确", "待补充", "前提", "缺失", "确认", "签名", "验签", "环境")),
        }
    return {
        "aligned": all(signals.values()),
        "signals": signals,
        "has_code_fence": has_code_fence,
    }


def probe_jev_direct(cases):
    health = http_mod.request_json(JEV + "/health", timeout=5)
    question = dict(type="choice", instructions="这个软件工程任务的主要目标是什么？", criteria=rules_mod.KINDS)
    items = []
    for case in cases:
        t0 = time.monotonic()
        res = http_mod.request_json(JEV + "/v1/systemone", {
            "state": case["prompt"][:1600],
            "questions": {"kind": question},
        }, timeout=15)
        wall_ms = round((time.monotonic() - t0) * 1000)
        ans = res["answers"]["kind"]
        choice = ans["choice"]
        confidence = round(float(ans["confidence"]), 4)
        probs = {k: round(float(v), 4) for k, v in (ans.get("probabilities") or {}).items()}
        below_threshold = confidence < 0.55
        rule_pred = rules_mod.rule_kind(case["prompt"])
        effective_kind = rule_pred if below_threshold else choice
        items.append({
            "case_id": case["case_id"],
            "expected_kind": case["expected_kind"],
            "rule_kind": rule_pred,
            "jev_raw_choice": choice,
            "jev_confidence": confidence,
            "jev_below_055": below_threshold,
            "jev_effective_kind": effective_kind,
            "jev_raw_correct": choice == case["expected_kind"],
            "jev_effective_correct": effective_kind == case["expected_kind"],
            "probabilities": probs,
            "input_tokens": int((res.get("usage") or {}).get("input_tokens") or 0),
            "server_latency_ms": round(float(res.get("latency_ms") or wall_ms), 1),
            "wall_ms": wall_ms,
        })
    return {
        "health": health,
        "raw_correct": sum(1 for x in items if x["jev_raw_correct"]),
        "effective_correct": sum(1 for x in items if x["jev_effective_correct"]),
        "below_055_count": sum(1 for x in items if x["jev_below_055"]),
        "avg_latency_ms": round(sum(x["wall_ms"] for x in items) / len(items), 1) if items else 0.0,
        "cases": items,
    }


def run_jev_mode(mode, cases):
    tempdir = Path(tempfile.mkdtemp(prefix=f"synapse-jeval-{mode}-"))
    eng = None
    try:
        eng = engine.Engine(tempdir / "tasks.sqlite3")
        with eng.connect(True) as db:
            providers.change(db, "select", {"mode": mode, "pool_mode": "single"})

        # Submit all 10 implicit tasks before starting worker so async lookahead sees the full queue immediately.
        submitted = []
        for case in cases:
            task = eng.submit({
                "title": case["title"],
                "prompt": case["prompt"],
                "kind": "auto",
                "effort": "low",
                "project": "默认项目",
            })
            submitted.append((task["id"], case))

        cpu_start = cpu_sample()
        wall_start = time.monotonic()
        eng.start()

        approved = set()
        deadline = wall_start + MODE_TIMEOUT
        while True:
            state = eng.state()
            by_id = {t["id"]: t for t in state["tasks"]}
            all_done = True
            for task_id, _ in submitted:
                t = by_id[task_id]
                st = t["status"]
                if st == "review" and task_id not in approved:
                    eng.action(task_id, "approve", {"evidence": "jev-eval auto-approve"})
                    approved.add(task_id)
                    all_done = False
                elif st not in ("passed", "failed", "cancelled"):
                    all_done = False
            if all_done:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"jev-eval mode={mode} exceeded timeout")
            time.sleep(POLL_INTERVAL)

        wall_s = time.monotonic() - wall_start
        system_cpu = cpu_percent(cpu_start)
        final_state = eng.state()
        by_id = {t["id"]: t for t in final_state["tasks"]}
        sched = final_state.get("scheduler") or {}

        records = []
        for task_id, case in submitted:
            t = by_id[task_id]
            expected = case["expected_kind"]
            actual = t["kind"]
            out = t["output"] or ""
            align = check_implicit_alignment(expected, out)
            exp_effort = _auto_baseline_effort(expected)
            act_effort = _auto_baseline_effort(actual)
            exp_cacheable = expected in ARTIFACT_KINDS
            act_cacheable = actual in ARTIFACT_KINDS
            records.append({
                "id": task_id,
                "case_id": case["case_id"],
                "title": case["title"],
                "expected_kind": expected,
                "actual_kind": actual,
                "kind_correct": actual == expected,
                "status": t["status"],
                "ms": t["ms"],
                "tokens": t["tokens"],
                "prompt_tokens": t.get("prompt_tokens"),
                "cached_tokens": t.get("cached_tokens"),
                "reason": t["reason"],
                "error": t["error"],
                "used_jev": (mode in ("sync", "async", "jev_only") and bool(sched.get("judge"))
                             and t["reason"].startswith(sched["judge"] + " ") and "回退 Python" not in t["reason"]),
                "fell_back": "回退 Python" in t["reason"],
                "auto_effort_expected": exp_effort,
                "auto_effort_actual": act_effort,
                "auto_effort_match": exp_effort == act_effort,
                "artifact_cache_expected": exp_cacheable,
                "artifact_cache_actual": act_cacheable,
                "artifact_cache_match": exp_cacheable == act_cacheable,
                "output_aligned": align["aligned"],
                "alignment_signals": align["signals"],
                "has_code_fence": align["has_code_fence"],
                "output_chars": len(out),
                "output_preview": out[:260],
                "_full_output": out,
            })

        total = len(records)
        correct = sum(1 for r in records if r["kind_correct"])
        by_kind = {}
        for k in rules_mod.KINDS:
            sub = [r for r in records if r["expected_kind"] == k]
            by_kind[k] = {
                "correct": sum(1 for r in sub if r["kind_correct"]),
                "total": len(sub),
            }
        gen_tokens = sum(r["tokens"] for r in records)
        decision_tokens = int(sched.get("decision_tokens") or 0)
        prompt_tok = sum(r["prompt_tokens"] for r in records if isinstance(r.get("prompt_tokens"), int))
        cached_tok = sum(r["cached_tokens"] for r in records if isinstance(r.get("cached_tokens"), int))
        kv_frac = round(cached_tok / prompt_tok, 4) if prompt_tok > 0 else None
        return {
            "mode": mode,
            "tasks_total": total,
            "kind_accuracy": {
                "correct": correct,
                "total": total,
                "rate": round(correct / total, 4) if total else 0.0,
                "by_kind": by_kind,
            },
            "downstream_impact": {
                "guide_aligned": correct,
                "auto_effort_match": sum(1 for r in records if r["auto_effort_match"]),
                "artifact_cache_match": sum(1 for r in records if r["artifact_cache_match"]),
                "output_aligned": sum(1 for r in records if r["output_aligned"]),
                "non_code_with_code_fence": sum(
                    1 for r in records if r["expected_kind"] != "code" and r["has_code_fence"]
                ),
            },
            "wall_ms": round(wall_s * 1000),
            "wall_s": round(wall_s, 3),
            "task_ms_sum": sum(r["ms"] for r in records),
            "tokens": {
                "generation_tokens": gen_tokens,
                "decision_tokens": decision_tokens,
                "total_tokens": gen_tokens + decision_tokens,
                "prompt_tokens": prompt_tok,
                "cached_tokens": cached_tok,
            },
            "kv_cache": {
                "prompt_tokens": prompt_tok,
                "cached_tokens": cached_tok,
                "fraction": kv_frac,
            },
            "scheduler": {
                "calls": int(sched.get("calls") or 0),
                "used": int(sched.get("used") or 0),
                "fallback": int(sched.get("fallback") or 0),
                "failures": int(sched.get("failures") or 0),
                "hits": int(sched.get("hits") or 0),
                "artifact_hits": int(sched.get("artifact_hits") or 0),
                "cache_reorders": int(sched.get("cache_reorders") or 0),
                "decision_ms": int(sched.get("decision_ms") or 0),
                "judge": sched.get("judge", ""),
            },
            "system_cpu_pct": system_cpu,
            "tasks": records,
        }
    finally:
        if eng is not None:
            stop_engine(eng)
        shutil.rmtree(tempdir)


def check_saved_providers(api_base, provider_id):
    ensure_loopback("SYNAPSE_API_BASE", api_base)
    base = api_base.rstrip("/")
    try:
        with urllib.request.urlopen(base + "/api/providers", timeout=5) as resp:
            payload = json.load(resp)
    except (OSError, ValueError) as exc:
        return {"reachable": False, "api_base": base, "error": str(exc), "tests": []}

    tests = []
    for p in payload.get("providers") or []:
        if p["id"] != provider_id:
            continue
        t0 = time.monotonic()
        req = urllib.request.Request(
            base + "/api/providers/test",
            data=json.dumps({"id": p["id"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        entry = {
            "id": p["id"],
            "name": p["name"],
            "protocol": p["protocol"],
            "model": p.get("model", ""),
            "url": p.get("url", ""),
            "builtin": bool(p.get("builtin", False)),
            "has_key": bool(p.get("has_key", False)),
        }
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = json.load(resp)
                entry.update(
                    http_status=resp.status,
                    ok=True,
                    latency_ms=round((time.monotonic() - t0) * 1000),
                    message=body.get("message", ""),
                    error="",
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                err_msg = json.loads(raw).get("error", raw)
            except ValueError:
                err_msg = raw
            entry.update(
                http_status=exc.code,
                ok=False,
                latency_ms=round((time.monotonic() - t0) * 1000),
                message="",
                error=err_msg,
            )
        except OSError as exc:
            entry.update(
                http_status=0,
                ok=False,
                latency_ms=round((time.monotonic() - t0) * 1000),
                message="",
                error=str(exc),
            )
        tests.append(entry)
    return {
        "reachable": True,
        "api_base": base,
        "pool_mode": payload.get("pool_mode", "single"),
        "worker": payload.get("worker", "local"),
        "judge": payload.get("judge", "jev"),
        "mode": payload.get("mode", "async"),
        "tests": tests,
    }


def run_dual_worker_smoke(live_db_path, provider_id):
    """Run an isolated 2-task parallel pool test using local model + selected custom chat provider."""
    live_db = Path(live_db_path)
    if not live_db.exists():
        return {"ran": False, "reason": "live_db_not_found"}

    with sqlite3.connect(live_db, timeout=5) as src:
        row = src.execute("SELECT data FROM configuration WHERE id=1").fetchone()
    if not row:
        return {"ran": False, "reason": "no_configuration_row"}
    saved_cfg = json.loads(row[0])
    custom_chats = [
        (pid, item) for pid, item in (saved_cfg.get("custom") or {}).items()
        if item.get("protocol") == "chat" and pid == provider_id
    ]
    if not custom_chats:
        return {"ran": False, "reason": "no_custom_chat_provider"}

    (remote_id, remote_meta), = custom_chats
    saved_cfg["custom"] = {remote_id: remote_meta}
    tempdir = Path(tempfile.mkdtemp(prefix="synapse-dual-worker-"))
    eng = None
    try:
        eng = engine.Engine(tempdir / "tasks.sqlite3")
        # Preserve DPAPI-encrypted secret blobs inside isolated SQLite without printing or exposing keys.
        with eng.connect(True) as db:
            db.execute("UPDATE configuration SET data=? WHERE id=1", (json.dumps(saved_cfg),))
            providers.change(db, "select", {
                "mode": "rules",
                "pool_mode": "pool",
                "worker": "local",
                "judge": "rules",
                "worker_limits": {
                    "local": {"enabled": True, "concurrency": 1},
                    remote_id: {"enabled": True, "concurrency": 2},
                },
            })
        eng.notify_providers_changed()
        eng.start()

        # Wait briefly for monitor() to discover both workers' online status & context windows.
        for _ in range(50):
            w_local = eng.workers_info.get("local") or {}
            w_remote = eng.workers_info.get(remote_id) or {}
            if w_local.get("error") != "检测中" and w_remote.get("error") != "检测中":
                break
            time.sleep(0.1)

        wall_start = time.monotonic()
        t_local = eng.submit({
            "project": "DualWorkerSmoke",
            "title": "本机模型并发验证",
            "prompt": "仅用一行回复：LOCAL_OK 5（不要输出多余解释）",
            "kind": "code",
            "effort": "low",
            "preferred_worker": "local",
        })
        t_remote = eng.submit({
            "project": "DualWorkerSmoke",
            "title": f"{remote_meta['name']} 并发验证",
            "prompt": "仅用一行回复：REMOTE_OK 9（不要输出多余解释）",
            "kind": "code",
            "effort": "low",
            "preferred_worker": remote_id,
        })
        tracked = [t_local["id"], t_remote["id"]]
        approved = set()
        deadline = wall_start + 120
        while True:
            st = eng.state()
            by_id = {t["id"]: t for t in st["tasks"]}
            all_done = True
            for tid in tracked:
                t = by_id[tid]
                if t["status"] == "review" and tid not in approved:
                    eng.action(tid, "approve", {"evidence": "dual-worker smoke passed"})
                    approved.add(tid)
                    all_done = False
                elif t["status"] not in ("passed", "failed", "cancelled"):
                    all_done = False
            if all_done:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("dual-worker smoke test exceeded 120s timeout")
            time.sleep(POLL_INTERVAL)

        wall_ms = round((time.monotonic() - wall_start) * 1000)
        final_st = eng.state()
        by_id = {t["id"]: t for t in final_st["tasks"]}
        workers_snap = {w["id"]: w for w in final_st.get("workers") or []}
        task_results = []
        for tid in tracked:
            t = by_id[tid]
            task_results.append({
                "id": tid,
                "worker": t["worker"],
                "model": t["model"],
                "selected": t["selected"],
                "status": t["status"],
                "ms": t["ms"],
                "tokens": t["tokens"],
                "error": t["error"],
                "reason": t["reason"],
                "output_preview": (t["output"] or "")[:120],
            })
        task_ms_sum = sum(r["ms"] for r in task_results)
        return {
            "ran": True,
            "pool_mode": "pool",
            "wall_ms": wall_ms,
            "task_ms_sum": task_ms_sum,
            "parallel_overlap_ms": max(0, task_ms_sum - wall_ms),
            "all_passed": all(r["status"] == "passed" for r in task_results),
            "workers": {
                wid: {
                    "name": workers_snap[wid]["name"],
                    "model": workers_snap[wid]["model"],
                    "online": workers_snap[wid]["online"],
                    "context": workers_snap[wid]["context"],
                    "error": workers_snap[wid]["error"],
                }
                for wid in ("local", remote_id)
                if wid in workers_snap
            },
            "tasks": task_results,
        }
    finally:
        if eng is not None:
            stop_engine(eng)
        shutil.rmtree(tempdir)


def run_jev_eval(api_base="http://127.0.0.1:8787", provider_id=None):
    # Verify our implicit suite truly has zero rule_kind non-code keyword giveaways.
    for case in JEV_IMPLICIT_CASES:
        rule_pred = rules_mod.rule_kind(case["prompt"])
        if case["expected_kind"] != "code" and rule_pred == case["expected_kind"]:
            raise AssertionError(f"Case {case['case_id']} leaked rule_kind keyword -> {rule_pred}")

    provider_check = check_saved_providers(api_base, provider_id) if provider_id else {"skipped": True}
    dual_worker = (
        run_dual_worker_smoke(DATA / "tasks.sqlite3", provider_id)
        if provider_id else {"skipped": True}
    )
    direct_probe = probe_jev_direct(JEV_IMPLICIT_CASES)
    modes = {mode: run_jev_mode(mode, JEV_IMPLICIT_CASES) for mode in MODES}

    # Compare sync & async outputs against rules on the exact same prompts (deterministic local temp=0).
    rules_by_case = {t["case_id"]: t for t in modes["rules"]["tasks"]}
    per_case = []
    direct_by_case = {c["case_id"]: c for c in direct_probe["cases"]}
    for mode in ("sync", "async"):
        changed_count = 0
        changed_when_kind_differs = 0
        kind_differs_count = 0
        for rec in modes[mode]["tasks"]:
            base = rules_by_case[rec["case_id"]]
            output_changed = rec["_full_output"] != base["_full_output"]
            rec["output_changed_vs_rules"] = output_changed
            rec["output_char_delta_vs_rules"] = rec["output_chars"] - base["output_chars"]
            if output_changed:
                changed_count += 1
            if rec["actual_kind"] != base["actual_kind"]:
                kind_differs_count += 1
                if output_changed:
                    changed_when_kind_differs += 1
        modes[mode]["output_diff_vs_rules"] = {
            "total_changed": changed_count,
            "kind_differs_count": kind_differs_count,
            "changed_when_kind_differs": changed_when_kind_differs,
        }

    for case in JEV_IMPLICIT_CASES:
        cid = case["case_id"]
        d = direct_by_case[cid]
        r_rec = rules_by_case[cid]
        s_rec = next(t for t in modes["sync"]["tasks"] if t["case_id"] == cid)
        a_rec = next(t for t in modes["async"]["tasks"] if t["case_id"] == cid)
        per_case.append({
            "case_id": cid,
            "title": case["title"],
            "expected_kind": case["expected_kind"],
            "jev_raw_choice": d["jev_raw_choice"],
            "jev_confidence": d["jev_confidence"],
            "jev_below_055": d["jev_below_055"],
            "jev_latency_ms": d["wall_ms"],
            "rules_kind": r_rec["actual_kind"],
            "sync_kind": s_rec["actual_kind"],
            "async_kind": a_rec["actual_kind"],
            "sync_reason": s_rec["reason"],
            "async_reason": a_rec["reason"],
            "jev_beat_rules_sync": s_rec["kind_correct"] and not r_rec["kind_correct"],
            "jev_beat_rules_async": a_rec["kind_correct"] and not r_rec["kind_correct"],
            "sync_output_changed": s_rec["output_changed_vs_rules"],
            "rules_output_aligned": r_rec["output_aligned"],
            "sync_output_aligned": s_rec["output_aligned"],
            "async_output_aligned": a_rec["output_aligned"],
        })

    # Strip internal full output strings before emitting report JSON.
    for mdata in modes.values():
        for rec in mdata["tasks"]:
            rec.pop("_full_output", None)

    summary = {}
    for mode in MODES:
        mdata = modes[mode]
        summary[mode] = {
            "kind_accuracy": mdata["kind_accuracy"],
            "downstream_impact": mdata["downstream_impact"],
            "wall_ms": mdata["wall_ms"],
            "task_ms_sum": mdata["task_ms_sum"],
            "decision_ms": mdata["scheduler"]["decision_ms"],
            "system_cpu_pct": mdata["system_cpu_pct"],
            "total_tokens": mdata["tokens"]["total_tokens"],
            "decision_tokens": mdata["tokens"]["decision_tokens"],
            "scheduler": {
                k: mdata["scheduler"][k]
                for k in ("calls", "used", "fallback", "failures", "hits")
            },
        }
        if "output_diff_vs_rules" in mdata:
            summary[mode]["output_diff_vs_rules"] = mdata["output_diff_vs_rules"]

    return {
        "benchmark": "jev_implicit_effectiveness_eval",
        "model": MODEL,
        "endpoints": {"base": BASE, "jev": JEV},
        "provider_connectivity": provider_check,
        "dual_worker_smoke": dual_worker,
        "direct_jev_probe": direct_probe,
        "summary": summary,
        "per_case_breakdown": per_case,
        "modes": modes,
    }


def run_ablation(quick=False):
    """4-way controlled architecture ablation:
    direct (no middleware) vs rules (Python only) vs jev_only (Jev only) vs async (current hybrid).
    """
    if quick:
        seen_kinds = set()
        cases = []
        for c in JEV_IMPLICIT_CASES:
            if c["expected_kind"] not in seen_kinds:
                seen_kinds.add(c["expected_kind"])
                cases.append(c)
    else:
        cases = list(JEV_IMPLICIT_CASES)

    modes = {mode: run_jev_mode(mode, cases) for mode in ABLATION_MODES}
    summary = {}
    for mode in ABLATION_MODES:
        d = modes[mode]
        summary[mode] = {
            "label": ABLATION_LABELS[mode],
            "tasks_total": d["tasks_total"],
            "kind_accuracy": d["kind_accuracy"],
            "output_aligned": d["downstream_impact"]["output_aligned"],
            "non_code_with_code_fence": d["downstream_impact"]["non_code_with_code_fence"],
            "wall_ms": d["wall_ms"],
            "wall_s": d["wall_s"],
            "task_ms_sum": d["task_ms_sum"],
            "total_tokens": d["tokens"]["total_tokens"],
            "kv_cache": d["kv_cache"],
            "scheduler": d["scheduler"],
            "system_cpu_pct": d["system_cpu_pct"],
        }
        for r in d["tasks"]:
            r.pop("_full_output", None)
    return {
        "benchmark": "four_way_architecture_ablation",
        "quick": bool(quick),
        "cases_count": len(cases),
        "model": MODEL,
        "endpoints": {"base": BASE, "jev": JEV},
        "modes_tested": list(ABLATION_MODES),
        "summary": summary,
        "modes": modes,
    }


def main():
    parser = argparse.ArgumentParser(description="Synapse isolated benchmark")
    parser.add_argument("--cache", action="store_true", help="运行多模块分层 Prompt + 亲和调度 + 工程结果缓存 A/B 实测")
    parser.add_argument("--local-stress", action="store_true", help="在短上下文本地模型上运行 6 任务综合压力测试（AST 精准提取、DAG 依赖、超长动态窗口适配与结果缓存）")
    parser.add_argument("--jev-eval", action="store_true", help="运行 10 任务隐式工程分类评测（rules vs sync vs async）并生成决策端点有效性报告")
    parser.add_argument("--ablation", action="store_true", help="运行四架构消融对照实验：direct（无中间层直连）vs rules（仅Python）vs jev_only（仅Jev）vs async（当前完整混合版）")
    parser.add_argument("--quick", action="store_true", help="配合 --ablation 使用：每类任务各取 1 条（共 5 条）做快速四架构对比")
    parser.add_argument("--report", default="", help="将评测 JSON 写入指定路径")
    parser.add_argument("--api-base", default="http://127.0.0.1:8787", help="本机 Synapse 服务地址（用于 --jev-eval 检测已保存提供商连通性）")
    parser.add_argument("--check-provider", help="仅额外测试这个已保存的端点 ID，可能产生费用")
    parser.add_argument("--no-provider-check", action="store_true", help="--jev-eval 跳过已保存提供商连通性与双 Worker 并发验证")
    args = parser.parse_args()

    global MODEL
    ensure_loopback("SYNAPSE_MODEL_URL", BASE)
    if JEV or args.jev_eval or args.ablation or not (args.local_stress or args.cache):
        ensure_loopback("SYNAPSE_JEV_URL", JEV)
    if not MODEL:
        info = discovery_mod.discover({"url": BASE, "key": "", "model": "", "revision": "local", "effort": False})
        if not info["online"]:
            parser.error(info["error"])
        MODEL = info["id"]
    if args.ablation:
        report = run_ablation(quick=args.quick)
        out_path = Path(args.report) if args.report else (DATA / "ablation_report.json")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "report_path": str(out_path),
            "cases_count": report["cases_count"],
            "summary": report["summary"],
        }, ensure_ascii=False, indent=2))
        return
    if args.jev_eval:
        report = run_jev_eval(api_base=args.api_base, provider_id=None if args.no_provider_check else args.check_provider)
        out_path = Path(args.report) if args.report else (DATA / "jev_eval_report.json")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "report_path": str(out_path),
            "provider_connectivity": report["provider_connectivity"],
            "dual_worker_smoke": report["dual_worker_smoke"],
            "summary": report["summary"],
            "per_case_breakdown": report["per_case_breakdown"],
        }, ensure_ascii=False, indent=2))
        return
    if args.local_stress:
        print(json.dumps(run_local_stress(), ensure_ascii=False, indent=2))
        return
    if args.cache:
        cases = build_cache_cases()
        baseline = run_cache_variant("baseline", cases, layered=False, cache_aware=False, artifact_cache=False)
        optimized = run_cache_variant("optimized", cases, layered=True, cache_aware=True, artifact_cache=True)
        speedup = round(baseline["wall_ms"] / optimized["wall_ms"], 2) if optimized["wall_ms"] > 0 else None
        report = {
            "model": MODEL,
            "benchmark": "multi_module_cache_ab",
            "summary": {
                "baseline_wall_ms": baseline["wall_ms"],
                "optimized_wall_ms": optimized["wall_ms"],
                "speedup": speedup,
                "baseline_kv_fraction": baseline["kv_cache"]["fraction"],
                "optimized_kv_fraction": optimized["kv_cache"]["fraction"],
                "cache_reorders": optimized["cache_reorders"],
                "artifact_hits": optimized["artifact_hits"],
                "baseline_order": baseline["execution_order"],
                "optimized_order": optimized["execution_order"],
            },
            "variants": {"baseline": baseline, "optimized": optimized},
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    cases = build_cases()
    modes = {mode: run_mode(mode, cases) for mode in MODES}
    summary = {
        mode: {
            "kind_accuracy": data["kind_accuracy"],
            "quality_pass": data["quality_pass"],
            "wall_ms": data["wall_ms"],
            "system_cpu_pct": data["system_cpu_pct"],
            "total_tokens": data["tokens"]["total_tokens"],
            "decision_tokens": data["tokens"]["decision_tokens"],
            "cache_fraction": data["cache"]["fraction"],
            "scheduler": {
                k: data["scheduler"][k]
                for k in ("calls", "used", "fallback", "failures")
            },
        }
        for mode, data in modes.items()
    }
    report = {
        "model": MODEL,
        "endpoints": {"base": BASE, "jev": JEV},
        "summary": summary,
        "modes": modes,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
