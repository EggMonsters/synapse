"""EXP-003-DS: Direct vs Planner + Worker (Synapse).

Controlled same-model experiment on an explicitly selected Chat endpoint (`max_tokens=16384`):
  Group A (Control): Direct — monolithic coding + multi-turn L5 repair
    on the full 5-module `mini_taskflow` repository (up to 3 rounds).
  Group B (Experiment): Planner + atomic workers — 1 planning
    call + 5 atomic DAG tasks (`T1`..`T5`) sharing an identical immutable system
    prefix (maximizing prefix cache hits) with isolated Git worktrees
    and L1/L2 unit-test gates.

Measures exact API usage (prompt_tokens, cache_hit_tokens, cache_miss_tokens,
completion_tokens, total_tokens), prefix cache hit rate, estimated
cost at user-supplied rates (Peak & Off-Peak USD), wall time,
and L5 protected test pass rate (18 tests).

Persists results to:
  - .synapse/exp003_deepseek_report.json
  - .synapse/tasks.sqlite3 (`experiments` table, name='EXP-003-DS')
"""

from __future__ import annotations

import hashlib
import argparse
import math
import itertools
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import experiments_exp001_exp002 as exp12
from experiment_config import DATA, LIVE_DB
import models
import pilot_level1
import planner
import quality_gates
import solver
import telemetry
import workspace_iso

ROOT = Path(__file__).resolve().parent
OUT_JSON = DATA / "exp003_deepseek_report.json"

MAX_TOKENS_CLOUD = 16384
_WT_SEQ = itertools.count(3001)

def load_pricing(path, model):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ValueError(f"无法读取计价配置: {e}") from e

    if not isinstance(data, dict):
        raise ValueError("根对象必须是 JSON 对象")

    if "model" not in data:
        raise ValueError("缺少 model 字段")
    if data["model"] != model:
        raise ValueError("model 字段与实参不匹配")

    source = data.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source 必须是非空字符串")

    for section in ("peak_usd_per_1m", "offpeak_usd_per_1m"):
        obj = data.get(section)
        if not isinstance(obj, dict):
            raise ValueError(f"{section} 必须是 JSON 对象")
        for field in ("cache_hit", "cache_miss", "output"):
            if field not in obj:
                raise ValueError(f"{section}.{field} 缺失")
            value = obj[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{section}.{field} 必须是数字")
            if value > 1e300 or not math.isfinite(value):
                raise ValueError(f"{section}.{field} 必须是有限数字")
            if value < 0:
                raise ValueError(f"{section}.{field} 不能为负数")

    return {"model": model, "source": source, **{
        period: {k: data[period][k] for k in ("cache_hit", "cache_miss", "output")}
        for period in ("peak_usd_per_1m", "offpeak_usd_per_1m")
    }}


MODULE_FILES = [
    "taskflow/schema.py",
    "taskflow/dag.py",
    "taskflow/retry.py",
    "taskflow/store.py",
    "taskflow/runner.py",
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def chat_resilient(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    effort: str,
    max_tokens: int,
    timeout: int,
) -> dict[str, Any]:
    """Retry transient cloud HTTP 5xx/429/network errors without counting them as logic failures."""
    last_exc: Exception | None = None
    for tries in range(1, 5):
        try:
            return models.chat(provider, messages, effort, max_tokens, timeout)
        except (RuntimeError, OSError, TimeoutError) as exc:
            msg = str(exc)
            last_exc = exc
            if tries < 4 and any(code in msg for code in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "HTTP 429", "timed out", "timeout", "Connection")):
                time.sleep(3 * tries)
                continue
            raise
    raise last_exc  # pragma: no cover


def extract_usage(resp: dict[str, Any]) -> dict[str, int]:
    usage = resp.get("usage") or {}
    if not isinstance(usage, dict) or any(type(usage.get(k)) is not int or usage[k] < 0
                                          for k in ("prompt_tokens", "completion_tokens")):
        raise ValueError("端点缺少有效的输入或输出用量，无法核算费用")
    pt = usage["prompt_tokens"]
    ct = int(usage.get("completion_tokens") or 0)
    tt = int(usage.get("total_tokens") or (pt + ct))
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is None:
        hit = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    hit_int = int(hit or 0)
    miss = usage.get("prompt_cache_miss_tokens")
    miss_int = int(miss) if miss is not None else max(0, pt - hit_int)
    if min(hit_int, miss_int) < 0 or hit_int + miss_int != pt:
        raise ValueError("端点返回的缓存用量与输入总量不符")
    reasoning = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
    return {
        "prompt_tokens": pt,
        "cache_hit_tokens": hit_int,
        "cache_miss_tokens": miss_int,
        "completion_tokens": ct,
        "reasoning_tokens": reasoning,
        "total_tokens": tt,
    }


def compute_cost(totals: dict[str, int], pricing) -> dict[str, Any]:
    hit = totals["cache_hit_tokens"]
    miss = totals["cache_miss_tokens"]
    pt = totals["prompt_tokens"]
    out = totals["completion_tokens"]

    def _usd(rates: dict[str, float], *, use_cache: bool) -> float:
        in_cost = (hit * rates["cache_hit"] + miss * rates["cache_miss"]) if use_cache else (pt * rates["cache_miss"])
        return round((in_cost + out * rates["output"]) / 1_000_000.0, 6)

    peak = pricing["peak_usd_per_1m"]
    off = pricing["offpeak_usd_per_1m"]
    peak_actual = _usd(peak, use_cache=True)
    peak_no_cache = _usd(peak, use_cache=False)
    off_actual = _usd(off, use_cache=True)
    off_no_cache = _usd(off, use_cache=False)
    return {
        "pricing_source": pricing["source"],
        "peak_usd": peak_actual,
        "peak_usd_without_cache": peak_no_cache,
        "peak_cache_savings_usd": round(peak_no_cache - peak_actual, 6),
        "offpeak_usd": off_actual,
        "offpeak_usd_without_cache": off_no_cache,
        "offpeak_cache_savings_usd": round(off_no_cache - off_actual, 6),
    }


def aggregate_calls(calls: list[dict[str, Any]], pricing) -> dict[str, Any]:
    keys = (
        "prompt_tokens",
        "cache_hit_tokens",
        "cache_miss_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "total_tokens",
    )
    totals = {k: sum(int(c.get(k) or 0) for c in calls) for k in keys}
    pt = totals["prompt_tokens"]
    hit_rate = round(totals["cache_hit_tokens"] / pt, 4) if pt > 0 else 0.0
    return {
        "api_calls": len(calls),
        **totals,
        "cache_hit_rate": hit_rate,
        "cost": compute_cost(totals, pricing),
    }


def build_shared_project_prefix(repo_dir: Path) -> str:
    """Stable immutable system prefix shared by Planner and all Atomic Workers (maximizes KV cache reuse)."""
    sections = [
        "你是 Synapse 工程系统中的资深 Python 工程师与架构师。严格遵守以下全局工程规范：",
        "1. 仅使用 Python 3.12 标准库，禁止引入第三方依赖。",
        "2. 严格保持所有公开类、函数签名、参数默认值与返回值结构与规格完全一致。",
        "3. 所有数值校验必须显式排除 bool（因为 Python 中 isinstance(True, int) 为 True）。",
        "4. 禁止修改受保护验收测试 tests/test_taskflow.py。",
        "5. 只输出要求的格式，代码完整可运行，不省略实现，不留 TODO/NotImplementedError。",
        "",
        "=== 项目完整接口契约与模块脚手架（只读基线） ===",
    ]
    for rel in MODULE_FILES:
        content = (repo_dir / rel).read_text(encoding="utf-8")
        sections.append(f"\n--- FILE: {rel} ---\n```python\n{content}\n```")
    return "\n".join(sections)


def parse_multi_file_output(text: str) -> dict[str, str]:
    """Extract multiple `=== FILE: path ===` python code blocks from monolithic model output."""
    found: dict[str, str] = {}
    pattern = re.compile(
        r"(?:===|#+\s*)\s*FILE\s*:\s*([A-Za-z0-9_./\\-]+)\s*(?:===)?\s*\n+```(?:python|py)?\s*\n(.*?)```",
        re.IGNORECASE | re.DOTALL,
    )
    for match in pattern.finditer(text):
        rel = match.group(1).strip().replace("\\", "/")
        code = match.group(2).strip() + "\n"
        if rel in MODULE_FILES:
            found[rel] = code
    return found


def run_group_a_direct(cloud_provider: dict[str, Any], pricing) -> dict[str, Any]:
    """Group A: Direct monolithic coding + multi-turn L5 repair (max 3 rounds)."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="synapse-exp003-A-direct-"))
    repo_dir = tmp_dir / "repo"
    try:
        _, baseline_test_sha = exp12.init_taskflow_repo(repo_dir)
        stubs_blob = "\n\n".join(
            f"=== FILE: {rel} ===\n```python\n{(repo_dir / rel).read_text(encoding='utf-8')}\n```"
            for rel in MODULE_FILES
        )
        messages: list[dict[str, str]] = [
            {
                "role": "system",
                "content": (
                    "你是资深 Python 工程师。请仅使用 Python 标准库一次性完整实现所有 5 个模块文件，"
                    "严格遵守每个文件的 docstring 要求（特别注意拒绝 bool 当作 int/float）。\n"
                    "每个文件必须严格按以下格式输出：\n"
                    "=== FILE: taskflow/<name>.py ===\n```python\n<完整源码>\n```"
                ),
            },
            {
                "role": "user",
                "content": (
                    "请一次性完整实现 mini_taskflow 的全部 5 个模块（schema.py, dag.py, retry.py, store.py, runner.py），"
                    "确保所有边界条件和模块协作完全正确：\n\n" + stubs_blob
                ),
            },
        ]

        wall_t0 = time.monotonic()
        calls: list[dict[str, Any]] = []
        l5: dict[str, Any] = {"ok": False, "passed_count": 0, "failed_count": 18, "ms": 0}

        for round_no in range(1, 4):
            t0 = time.monotonic()
            resp = chat_resilient(cloud_provider, messages, "default", MAX_TOKENS_CLOUD, 240)
            gen_ms = round((time.monotonic() - t0) * 1000)
            usage = extract_usage(resp)
            choice = resp["choices"][0]
            out = (choice["message"].get("content") or "").strip()
            finish_reason = choice.get("finish_reason") or ""

            parsed = parse_multi_file_output(out)
            syntax_errs = []
            for rel, code in parsed.items():
                try:
                    compile(code, rel, "exec")
                except SyntaxError as exc:
                    syntax_errs.append(f"{rel}: SyntaxError line {exc.lineno}: {exc.msg}")
                (repo_dir / rel).write_text(code, encoding="utf-8")

            missing = [rel for rel in MODULE_FILES if rel not in parsed] if round_no == 1 else []
            l5 = quality_gates.run_test_gate("L5", repo_dir, "python -m unittest discover -s tests -v", timeout=45)

            calls.append({
                "round": round_no,
                "role": "direct_monolith",
                "gen_ms": gen_ms,
                "finish_reason": finish_reason,
                "files_written": sorted(parsed.keys()),
                "missing_files": missing,
                "syntax_errors": syntax_errs,
                "l5_passed": l5["passed_count"],
                "l5_failed": l5["failed_count"],
                "l5_ok": l5["ok"],
                **usage,
            })

            if l5["ok"]:
                break

            # Multi-turn repair feedback (keep conversation prefix intact so prefix caching can also help Group A fairly!)
            messages.append({"role": "assistant", "content": out})
            fb_parts = []
            if missing:
                fb_parts.append(f"缺少以下文件输出：{missing}")
            if syntax_errs:
                fb_parts.append("语法错误：\n" + "\n".join(syntax_errs))
            fb_parts.append(
                f"单元测试失败（{l5['passed_count']} passed, {l5['failed_count']} failed）：\n"
                + (l5.get("stderr") or l5.get("stdout") or l5.get("summary") or "")[-2500:]
            )
            fb_parts.append(
                "请仅输出需要修复的文件（使用相同的 `=== FILE: taskflow/<name>.py ===` + ```python 代码块格式），输出完整文件内容。"
            )
            messages.append({"role": "user", "content": "\n\n".join(fb_parts)})

        wall_s = round(time.monotonic() - wall_t0, 2)
        final_test_sha = hashlib.sha256((repo_dir / "tests/test_taskflow.py").read_bytes()).hexdigest()
        agg = aggregate_calls(calls, pricing)

        # Check per-module test suites for apples-to-apples module count
        per_module = {}
        for ref, cls_name in (
            ("T1", "TestSchema"),
            ("T2", "TestDag"),
            ("T3", "TestRetry"),
            ("T4", "TestStore"),
            ("T5", "TestRunner"),
        ):
            r = quality_gates.run_test_gate("L2", repo_dir, f"python -m unittest tests.test_taskflow.{cls_name} -v", timeout=30)
            per_module[ref] = {"ok": r["ok"], "passed": r["passed_count"], "failed": r["failed_count"]}

        return {
            "group": "A_direct",
            "label": "A 组：直接执行（整包单代理 + 多轮修复）",
            "model": cloud_provider["model"],
            "max_tokens": MAX_TOKENS_CLOUD,
            "wall_s": wall_s,
            "rounds_used": len(calls),
            "modules_passed": sum(1 for v in per_module.values() if v["ok"]),
            "modules_total": 5,
            "per_module": per_module,
            "l5_regression": {
                "ok": l5["ok"],
                "passed": l5["passed_count"],
                "failed": l5["failed_count"],
                "ms": l5["ms"],
                "protected_tests_intact": final_test_sha == baseline_test_sha,
            },
            "totals": agg,
            "calls": calls,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_group_b_plan_plus_worker(cloud_provider: dict[str, Any], pricing) -> dict[str, Any]:
    """Group B: Planner + atomic workers sharing immutable system prefix."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="synapse-exp003-B-plan-worker-"))
    repo_dir = tmp_dir / "repo"
    try:
        _, baseline_test_sha = exp12.init_taskflow_repo(repo_dir)
        shared_system_prefix = build_shared_project_prefix(repo_dir)

        wall_t0 = time.monotonic()
        all_calls: list[dict[str, Any]] = []

        # Step 1: Planner (shares the exact immutable system prefix to warm KV cache!)
        t_plan = time.monotonic()
        plan_resp = chat_resilient(
            cloud_provider,
            [
                {"role": "system", "content": shared_system_prefix},
                {
                    "role": "user",
                    "content": (
                        "【角色：规划架构师】请针对上述 5 个模块（T1 schema, T2 dag, T3 retry, T4 store, T5 runner）"
                        "输出简明施工核对清单（不超过 250 字）：逐模块指出最易出错的 1-2 个边界条件与类型校验要点，"
                        "供后续原子 Worker 直接执行。不要输出完整源码。"
                    ),
                },
            ],
            "default",
            2048,
            120,
        )
        plan_ms = round((time.monotonic() - t_plan) * 1000)
        plan_usage = extract_usage(plan_resp)
        plan_text = (plan_resp["choices"][0]["message"].get("content") or "").strip()
        all_calls.append({
            "role": "planner",
            "ref": "PLAN",
            "attempt_no": 1,
            "gen_ms": plan_ms,
            "finish_reason": plan_resp["choices"][0].get("finish_reason") or "",
            **plan_usage,
        })

        bp = exp12.taskflow_blueprint(plan_text)
        bp_val = planner.validate_blueprint(bp)
        assert bp_val["ok"], bp_val
        order_map = {t["ref"]: t for t in bp["tasks"]}
        ordered_tasks = [order_map[ref] for ref in bp_val["order"]]

        # Step 2: Atomic workers (each task reuses the EXACT same `shared_system_prefix`!)
        per_module: dict[str, Any] = {}
        passed_refs: set[str] = set()
        strategy_seq = ("direct", "debug_loop", "rollback_retry")

        for spec in ordered_tasks:
            ref = spec["ref"]
            deps = list(spec.get("depends_on_refs") or [])
            if any(d not in passed_refs for d in deps):
                per_module[ref] = {"ok": False, "blocked": True, "passed": 0, "failed": 0, "attempts": 0}
                continue

            write_files = list(spec["write_files"])
            expected_syms = exp12.TASKFLOW_EXPECTED_SYMBOLS.get(ref, ())
            test_cmd = spec["test_command"]
            last_feedback = ""
            passed = False
            task_attempts = 0
            last_l2: dict[str, Any] = {}

            for attempt_no in range(1, 4):
                task_attempts = attempt_no
                strat = strategy_seq[attempt_no - 1]
                user_parts = [
                    f"【角色：原子 Worker · 任务 {ref}】目标文件：{write_files[0]}",
                    spec["prompt"],
                ]
                if last_feedback:
                    directive = solver.strategy_directive(
                        strat, prior_attempt={"error_type": "assertion", "summary": last_feedback[:800]}
                    )
                    user_parts.append(f"上次测试失败反馈：\n{last_feedback}\n\n{directive}")

                t0 = time.monotonic()
                resp = chat_resilient(
                    cloud_provider,
                    [
                        {"role": "system", "content": shared_system_prefix},
                        {"role": "user", "content": "\n\n".join(user_parts)},
                    ],
                    "default",
                    MAX_TOKENS_CLOUD,
                    240,
                )
                gen_ms = round((time.monotonic() - t0) * 1000)
                usage = extract_usage(resp)
                choice = resp["choices"][0]
                raw_out = (choice["message"].get("content") or "").strip()

                wt_id = next(_WT_SEQ)
                wt_info = workspace_iso.create_worktree(repo_dir, wt_id)
                wt_path = Path(wt_info["path"])
                l2 = None
                err_type = ""
                try:
                    code, extract_err = pilot_level1.extract_python_code(raw_out, expected_syms)
                    if extract_err:
                        err_type = "syntax"
                        last_feedback = f"源码提取失败：{extract_err}"
                    else:
                        pilot_level1.apply_code_to_worktree(wt_path, write_files, code)
                        l1 = quality_gates.run_l1_gate(
                            wt_path,
                            write_files=write_files,
                            protected_tests=["tests/test_taskflow.py"],
                            changed_files=write_files,
                        )
                        if not l1["ok"]:
                            err_type = "syntax"
                            last_feedback = pilot_level1.format_gate_failure_evidence(l1, None)
                        else:
                            l2 = quality_gates.run_test_gate("L2", wt_path, test_cmd, timeout=45)
                            last_l2 = l2
                            if l2["ok"]:
                                mres = workspace_iso.merge_worktree(repo_dir, wt_id, commit_message=f"feat({ref}): ds-worker")
                                if mres.get("ok"):
                                    passed = True
                                    passed_refs.add(ref)
                                else:
                                    err_type = "merge_conflict"
                                    last_feedback = f"合并失败：{mres}"
                            else:
                                err_type = l2.get("error_type") or "assertion"
                                last_feedback = pilot_level1.format_gate_failure_evidence(l1, l2)
                finally:
                    try:
                        workspace_iso.cleanup_worktree(repo_dir, wt_id)
                    except Exception:
                        pass

                all_calls.append({
                    "role": "worker",
                    "ref": ref,
                    "attempt_no": attempt_no,
                    "strategy": strat,
                    "passed": passed,
                    "error_type": err_type,
                    "gen_ms": gen_ms,
                    "finish_reason": choice.get("finish_reason") or "",
                    "l2_passed": (l2 or {}).get("passed_count"),
                    "l2_failed": (l2 or {}).get("failed_count"),
                    **usage,
                })
                if passed:
                    break

            per_module[ref] = {
                "ok": passed,
                "blocked": False,
                "attempts": task_attempts,
                "passed": last_l2.get("passed_count", 0),
                "failed": last_l2.get("failed_count", 0),
            }

        l5 = quality_gates.run_test_gate("L5", repo_dir, "python -m unittest discover -s tests -v", timeout=45)
        wall_s = round(time.monotonic() - wall_t0, 2)
        final_test_sha = hashlib.sha256((repo_dir / "tests/test_taskflow.py").read_bytes()).hexdigest()

        planner_calls = [c for c in all_calls if c["role"] == "planner"]
        worker_calls = [c for c in all_calls if c["role"] == "worker"]
        return {
            "group": "B_plan_worker",
            "label": "B 组：一次规划 + 原子 Worker（稳定前缀缓存 + Worktree + L1/L2 门禁）",
            "model": cloud_provider["model"],
            "max_tokens": MAX_TOKENS_CLOUD,
            "shared_prefix_chars": len(shared_system_prefix),
            "wall_s": wall_s,
            "modules_passed": sum(1 for v in per_module.values() if v["ok"]),
            "modules_total": 5,
            "per_module": per_module,
            "l5_regression": {
                "ok": l5["ok"],
                "passed": l5["passed_count"],
                "failed": l5["failed_count"],
                "ms": l5["ms"],
                "protected_tests_intact": final_test_sha == baseline_test_sha,
            },
            "totals": aggregate_calls(all_calls, pricing),
            "planner_totals": aggregate_calls(planner_calls, pricing),
            "worker_totals": aggregate_calls(worker_calls, pricing),
            "calls": all_calls,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_exp003(provider_id, pricing_file) -> dict[str, Any]:
    _, cloud_provider = exp12.load_cloud_provider(provider_id)
    pricing = load_pricing(pricing_file, cloud_provider["model"])
    group_a = run_group_a_direct(cloud_provider, pricing)
    group_b = run_group_b_plan_plus_worker(cloud_provider, pricing)

    ta = group_a["totals"]
    tb = group_b["totals"]

    def pct(a_val: float, b_val: float) -> float | None:
        return round((b_val - a_val) / a_val * 100.0, 2) if a_val > 0 else None

    comparison = {
        "l5_passed_a": group_a["l5_regression"]["passed"],
        "l5_passed_b": group_b["l5_regression"]["passed"],
        "modules_passed_a": group_a["modules_passed"],
        "modules_passed_b": group_b["modules_passed"],
        "api_calls_a": ta["api_calls"],
        "api_calls_b": tb["api_calls"],
        "prompt_tokens_a": ta["prompt_tokens"],
        "prompt_tokens_b": tb["prompt_tokens"],
        "cache_hit_tokens_a": ta["cache_hit_tokens"],
        "cache_hit_tokens_b": tb["cache_hit_tokens"],
        "cache_hit_rate_a": ta["cache_hit_rate"],
        "cache_hit_rate_b": tb["cache_hit_rate"],
        "completion_tokens_a": ta["completion_tokens"],
        "completion_tokens_b": tb["completion_tokens"],
        "total_tokens_a": ta["total_tokens"],
        "total_tokens_b": tb["total_tokens"],
        "total_tokens_delta_pct": pct(ta["total_tokens"], tb["total_tokens"]),
        "peak_usd_a": ta["cost"]["peak_usd"],
        "peak_usd_b": tb["cost"]["peak_usd"],
        "peak_usd_delta_pct": pct(ta["cost"]["peak_usd"], tb["cost"]["peak_usd"]),
        "offpeak_usd_a": ta["cost"]["offpeak_usd"],
        "offpeak_usd_b": tb["cost"]["offpeak_usd"],
        "peak_cache_savings_usd_a": ta["cost"]["peak_cache_savings_usd"],
        "peak_cache_savings_usd_b": tb["cost"]["peak_cache_savings_usd"],
        "wall_s_a": group_a["wall_s"],
        "wall_s_b": group_b["wall_s"],
    }

    report = {
        "experiment_id": "EXP-003-DS",
        "title": "同模型架构对照：整包执行与规划后分工执行",
        "timestamp": utc_now(),
        "pricing_reference": pricing,
        "controlled_variables": {
            "model": cloud_provider["model"],
            "max_tokens": MAX_TOKENS_CLOUD,
            "project": "mini_taskflow (5 modules, 18 protected L5 tests)",
        },
        "comparison": comparison,
        "groups": {
            "A_direct": group_a,
            "B_plan_worker": group_b,
        },
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="同模型整包与拆分对照，会请求所选端点并可能产生费用")
    parser.add_argument("--provider", required=True, help="已配置的 Chat 端点 ID")
    parser.add_argument("--pricing", required=True, help="与所选模型匹配的 JSON 价格文件")
    args = parser.parse_args()
    try:
        report = run_exp003(args.provider, args.pricing)
    except ValueError as exc:
        parser.error(str(exc))
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    with sqlite3.connect(str(LIVE_DB), timeout=10) as db:
        db.row_factory = sqlite3.Row
        telemetry.init(db)
        row = telemetry.save_experiment(
            db,
            "EXP-003-DS",
            "same_model_direct_vs_plan_worker",
            {
                "timestamp": report["timestamp"],
                "controlled_variables": report["controlled_variables"],
                "pricing_reference": report["pricing_reference"],
                "comparison": report["comparison"],
                "group_a": {k: v for k, v in report["groups"]["A_direct"].items() if k != "calls"},
                "group_b": {k: v for k, v in report["groups"]["B_plan_worker"].items() if k != "calls"},
            },
        )
        db.commit()
        db_id = int(row["id"])

    print(json.dumps({
        "db_experiment_id": db_id,
        "report": str(OUT_JSON),
        "comparison": report["comparison"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    raise SystemExit(main())
