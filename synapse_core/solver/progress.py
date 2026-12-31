"""Progress Detector, Loop Guard, and deterministic next-step strategy policy."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from synapse_core.solver.errors import classify_error, parse_worker_signal
from synapse_core.solver.store import list_attempts, lookup_experience
from synapse_core.solver.strategies import (
    DEFAULT_STRATEGY_MODE,
    ESCALATION_LADDER,
    STRATEGIES,
    as_dict,
    mode_policy,
    strategy_directive,
)

_EARLY_ERROR_STAGE = frozenset({"syntax", "import_error"})
_LATER_ERROR_STAGE = frozenset({"assertion", "runtime"})
_NON_PROGRESS_ERROR_TYPES = frozenset({"empty_output", "timeout", "context_overflow", "needs_decomposition"})
_TEMP_TAG_RE = re.compile(r"\[temp\s*=\s*([0-9]+(?:\.[0-9]+)?)\]", re.IGNORECASE)


def _is_attempt_clean_pass(attempt: dict[str, Any]) -> bool:
    return (
        attempt.get("status") in ("passed", "review")
        and not attempt.get("error_type")
        and not attempt.get("error_hash")
    )


def _step_progress(curr: dict[str, Any], prev: dict[str, Any], prior_attempts: list[dict[str, Any]]) -> tuple[bool, str]:
    if _is_attempt_clean_pass(curr):
        return True, "当前尝试已消除错误并进入验收/通过"

    best_tests = max((int(a.get("tests_passed") or 0) for a in prior_attempts), default=0)
    best_checks = max((int(a.get("checks_passed") or 0) for a in prior_attempts), default=0)
    curr_tests = int(curr.get("tests_passed") or 0)
    curr_checks = int(curr.get("checks_passed") or 0)

    if curr_tests > best_tests:
        return True, f"通过测试数提升（{best_tests}→{curr_tests}）"
    if curr_checks > best_checks:
        return True, f"通过检查项提升（{best_checks}→{curr_checks}）"

    prev_etype = prev.get("error_type") or ""
    curr_etype = curr.get("error_type") or ""
    if prev_etype in _EARLY_ERROR_STAGE and curr_etype in _LATER_ERROR_STAGE:
        return True, f"错误阶段推进（{prev_etype}→{curr_etype}）"

    curr_err_hash = curr.get("error_hash") or ""
    curr_out_hash = curr.get("output_hash") or ""
    seen_err_hashes = {a.get("error_hash") for a in prior_attempts if a.get("error_hash")}
    seen_out_hashes = {a.get("output_hash") for a in prior_attempts if a.get("output_hash")}

    duplicate_output = bool(curr_out_hash) and curr_out_hash in seen_out_hashes
    if (
        curr_err_hash
        and curr_err_hash not in seen_err_hashes
        and not duplicate_output
        and curr_etype not in _NON_PROGRESS_ERROR_TYPES
    ):
        return True, f"出现新错误焦点（{curr_etype or 'unknown'}），输出有实质变化"

    if duplicate_output:
        return False, "输出内容与历史尝试重复，未产生有效进展"
    if curr_err_hash and curr_err_hash in seen_err_hashes:
        return False, f"仍停留在相同错误（{curr_etype or 'unknown'}），无实质进展"
    return False, f"本轮未产生可量化进展（{curr_etype or 'unknown'}）"


def evaluate_progress(db: sqlite3.Connection, task_id: int) -> dict[str, Any]:
    """Compare latest attempt against prior attempts and apply Loop Guard."""
    attempts = list_attempts(db, task_id)
    count = len(attempts)
    if count == 0:
        return {
            "progressed": False,
            "loop_detected": False,
            "reason": "尚无执行记录",
            "attempts_count": 0,
            "no_progress_streak": 0,
        }
    if count == 1:
        if _is_attempt_clean_pass(attempts[0]):
            return {
                "progressed": True,
                "loop_detected": False,
                "reason": "首次尝试已达成目标",
                "attempts_count": 1,
                "no_progress_streak": 0,
            }
        return {
            "progressed": False,
            "loop_detected": False,
            "reason": "首次尝试失败，已建立基线",
            "attempts_count": 1,
            "no_progress_streak": 0,
        }

    streak = 0
    last_progressed = False
    last_reason = ""
    for idx in range(1, count):
        prog, reason = _step_progress(attempts[idx], attempts[idx - 1], attempts[:idx])
        streak = 0 if prog else streak + 1
        last_progressed = prog
        last_reason = reason

    latest = attempts[-1]
    prev = attempts[-2]
    prior = attempts[:-1]

    if _is_attempt_clean_pass(latest):
        return {
            "progressed": True,
            "loop_detected": False,
            "reason": last_reason,
            "attempts_count": count,
            "no_progress_streak": 0,
        }

    same_strategy_error = bool(latest.get("error_hash")) and any(
        a.get("strategy") == latest.get("strategy") and a.get("error_hash") == latest.get("error_hash")
        for a in prior
    )
    same_output_twice = (
        bool(latest.get("output_hash")) and latest.get("output_hash") == prev.get("output_hash")
    ) or (
        not latest.get("output_hash")
        and not prev.get("output_hash")
        and latest.get("error_type") == "empty_output"
        and prev.get("error_type") == "empty_output"
    )

    triggers = []
    if same_strategy_error:
        triggers.append(f"相同策略（{latest.get('strategy')}）重复触发相同错误")
    if same_output_twice:
        triggers.append("连续两次输出完全重复")
    if streak >= 2:
        triggers.append(f"连续 {streak} 次尝试无实质进展")

    loop_detected = bool(triggers)
    final_reason = f"触发循环保护：{'；'.join(triggers)}" if loop_detected else last_reason
    return {
        "progressed": bool(last_progressed and not loop_detected),
        "loop_detected": loop_detected,
        "reason": final_reason,
        "attempts_count": count,
        "no_progress_streak": streak,
    }


def _normalize_hint(jev_hint: Any) -> str:
    raw = jev_hint.get("strategy") if isinstance(jev_hint, dict) else jev_hint
    if not isinstance(raw, str):
        return ""
    hint = raw.strip()
    return hint if hint in STRATEGIES else ""


def _has_temp_retry(attempts: list[dict[str, Any]]) -> bool:
    for attempt in attempts or ():
        summary = str(attempt.get("summary") or "")
        match = _TEMP_TAG_RE.search(summary)
        if match:
            try:
                if float(match.group(1)) > 0:
                    return True
            except ValueError:
                return True
        if "非零温度" in summary:
            return True
        strat = str(attempt.get("strategy") or "")
        if strat.endswith(":temp") or "[temp=" in strat.lower():
            return True
    return False


def _decision_payload(
    action: str,
    strategy: str,
    reason: str,
    *,
    temperature: float | None = None,
    directive: str = "",
) -> dict[str, Any]:
    return {
        "action": action,
        "strategy": strategy,
        "temperature": temperature,
        "reason": reason,
        "directive": directive,
    }


def choose_next_step(
    db: sqlite3.Connection,
    task: Any,
    strategy_mode: str = DEFAULT_STRATEGY_MODE,
    jev_hint: Any = None,
    can_decompose: bool = True,
    allow_temp_fallback: bool = True,
) -> dict[str, Any]:
    """Decide whether to retry (with a changed strategy), decompose, or escalate."""
    policy = mode_policy(strategy_mode)
    t = as_dict(task)
    if "id" not in t or t["id"] is None:
        raise ValueError("task 必须包含有效的 id")
    task_id = int(t["id"])

    attempts = list_attempts(db, task_id)
    tried = {a["strategy"] for a in attempts if a.get("strategy")}
    latest = attempts[-1] if attempts else None
    progress = evaluate_progress(db, task_id)
    max_attempts = int(policy["max_local_attempts"])

    output_text = t.get("output") or ""
    sig = parse_worker_signal(output_text)
    finish_reason = str(t.get("finish_reason") or "").strip().lower()
    if latest and latest.get("error_type"):
        latest_error_type = latest["error_type"]
    elif t.get("error") or sig["needs_decomposition"]:
        latest_error_type = classify_error(t.get("error") or "", output_text)
    else:
        latest_error_type = ""

    decompose_available = bool(can_decompose) and ("decompose" not in tried)
    temp_fallback_ready = (
        bool(allow_temp_fallback)
        and (not decompose_available)
        and (not _has_temp_retry(attempts))
        and (len(attempts) < max_attempts)
    )

    is_truncated = latest_error_type == "context_overflow" or finish_reason == "length"
    is_decomp_signal = latest_error_type == "needs_decomposition" or sig["needs_decomposition"]
    if is_truncated or is_decomp_signal:
        if decompose_available and len(attempts) < max_attempts:
            why = (
                "输出或上下文达到 token 上限（截断），优先拆分子任务打破确定性截断锁死"
                if is_truncated
                else "检测到任务拆分信号，转为拆分子任务"
            )
            return _decision_payload(
                "decompose", "decompose", why, directive=strategy_directive("decompose", prior_attempt=latest)
            )
        return _decision_payload(
            "escalate", latest["strategy"] if latest else "decompose", "拆分后或达到尝试上限仍无法收敛，升级处理"
        )

    if len(attempts) >= max_attempts:
        return _decision_payload(
            "escalate",
            latest["strategy"] if latest else "direct",
            f"已达 {policy['mode']} 模式本机最大尝试次数（{len(attempts)}/{max_attempts}），升级处理",
        )

    if progress["loop_detected"]:
        if temp_fallback_ready:
            return _decision_payload(
                "retry",
                "rollback_retry",
                "拆分策略不可用，启用非零温度(0.3)换路评估",
                temperature=0.3,
                directive=strategy_directive("rollback_retry", prior_attempt=latest),
            )
        return _decision_payload(
            "escalate",
            latest["strategy"] if latest else "direct",
            f"{progress['reason']}，停止重复试错并升级处理",
        )

    if sig["blocked"]:
        return _decision_payload(
            "escalate",
            latest["strategy"] if latest else "direct",
            f"执行器报告阻塞（{sig['reason'] or '缺少必要前提条件'}），升级处理",
        )

    if latest_error_type:
        excluded = set(tried)
        if not can_decompose:
            excluded.add("decompose")
        exp = lookup_experience(
            db,
            project=t.get("project") or "默认项目",
            kind=t.get("kind") or "code",
            error_type=latest_error_type,
            exclude_strategies=excluded,
            model=t.get("model") or "",
            revision=t.get("revision") or "",
        )
        if exp is not None:
            strat = exp["strategy"]
            return _decision_payload(
                "decompose" if strat == "decompose" else "retry",
                strat,
                f"命中同项目历史经验（成功 {exp['successes']} 次），优先采用策略 {strat}",
                directive=strategy_directive(strat, prior_attempt=latest, experience_note=exp.get("note") or ""),
            )

    hint = _normalize_hint(jev_hint)
    if hint and hint not in tried and (can_decompose or hint != "decompose"):
        return _decision_payload(
            "decompose" if hint == "decompose" else "retry",
            hint,
            f"采纳决策建议策略 {hint}",
            directive=strategy_directive(hint, prior_attempt=latest),
        )

    for strat in ESCALATION_LADDER:
        if strat == "decompose" and not can_decompose:
            continue
        if strat not in tried:
            reason = (
                f"初始执行策略 {strat}"
                if len(attempts) == 0
                else f"按策略阶梯切换至 {strat}（第 {len(attempts) + 1}/{max_attempts} 次）"
            )
            return _decision_payload(
                "decompose" if strat == "decompose" else "retry",
                strat,
                reason,
                directive=strategy_directive(strat, prior_attempt=latest),
            )

    if temp_fallback_ready:
        return _decision_payload(
            "retry",
            "rollback_retry",
            "拆分策略不可用，启用非零温度(0.3)换路评估",
            temperature=0.3,
            directive=strategy_directive("rollback_retry", prior_attempt=latest),
        )

    return _decision_payload(
        "escalate", latest["strategy"] if latest else "decompose", "所有本地策略阶梯均已尝试，升级处理"
    )
