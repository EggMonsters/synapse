"""Solver operating modes, execution strategies, and dynamic strategy directives."""

from __future__ import annotations

from typing import Any

from synapse_core.common import truncate_text

STRATEGY_MODES: tuple[str, ...] = ("LOCAL_FIRST", "BALANCED", "FAST")
DEFAULT_STRATEGY_MODE = "LOCAL_FIRST"

MODE_LABELS: dict[str, str] = {
    "LOCAL_FIRST": "本机优先（极限省费）",
    "BALANCED": "均衡模式（局部重试+按需兜底）",
    "FAST": "极速模式（优先高能力模型）",
}

_MODE_POLICIES: dict[str, dict[str, Any]] = {
    "LOCAL_FIRST": {
        "mode": "LOCAL_FIRST",
        "max_local_attempts": 5,
        "prefer_local": True,
        "allow_remote_fallback": False,
        "high_end_budget_mode": "escalate_only",
    },
    "BALANCED": {
        "mode": "BALANCED",
        "max_local_attempts": 3,
        "prefer_local": True,
        "allow_remote_fallback": True,
        "high_end_budget_mode": "on_stall",
    },
    "FAST": {
        "mode": "FAST",
        "max_local_attempts": 1,
        "prefer_local": False,
        "allow_remote_fallback": True,
        "high_end_budget_mode": "prefer_high_end",
    },
}

STRATEGIES: tuple[str, ...] = (
    "direct",
    "plan_first",
    "test_first",
    "example_guided",
    "multi_candidate",
    "debug_loop",
    "decompose",
    "rollback_retry",
    "experience_reuse",
)

ESCALATION_LADDER: tuple[str, ...] = (
    "direct",
    "debug_loop",
    "plan_first",
    "example_guided",
    "rollback_retry",
    "decompose",
)

STRATEGY_LABELS: dict[str, str] = {
    "direct": "直接实现",
    "plan_first": "先规划再实现",
    "test_first": "测试驱动实现",
    "example_guided": "示例对照实现",
    "multi_candidate": "多方案择优",
    "debug_loop": "报错定向修复",
    "decompose": "任务拆分",
    "rollback_retry": "回滚换路重试",
    "experience_reuse": "复用历史经验",
}

_STRATEGY_DIRECTIVES: dict[str, str] = {
    "direct": (
        "【执行策略：直接实现】直接按需求与既有接口给出简洁、完整且可验证的实现或结论，"
        "严格满足全部必需检查项，避免无关改动。"
    ),
    "plan_first": (
        "【执行策略：先规划再实现】先用 3-5 行列出涉及的数据结构、边界条件与函数签名，"
        "确认无冲突后再输出完整实现或补丁。"
    ),
    "test_first": (
        "【执行策略：测试驱动】先梳理关键断言与边界用例（空输入、非法类型、临界值与异常路径），"
        "再按用例约束编写对应实现。"
    ),
    "example_guided": (
        "【执行策略：示例对照】严格参照给定源码中的命名风格、函数签名、返回值结构与异常处理模式，"
        "避免引入未声明的依赖或新协议。"
    ),
    "multi_candidate": (
        "【执行策略：多方案择优】先比较至少两种实现路径的边界风险与改动范围，"
        "仅输出最稳健、耦合最低的最终方案。"
    ),
    "debug_loop": (
        "【执行策略：报错定向修复】针对上一轮具体失败原因逐项定位根因，仅做最小精准修复并核对触发路径，"
        "禁止重复上一轮已失效的写法。"
    ),
    "decompose": (
        "【执行策略：任务拆分】当前任务单次直出风险较高。请勿强行输出大段未验证代码，"
        "改为先输出 `NEEDS_DECOMPOSITION` 并按依赖顺序列出 2-4 个可独立验证的子任务（含输入、目标文件与验收点）。"
    ),
    "rollback_retry": (
        "【执行策略：回滚换路重试】放弃上一轮可能引入偏差的思路，回到原始需求与干净基线，"
        "改用更直接、低耦合的实现路径重新作答。"
    ),
    "experience_reuse": (
        "【执行策略：复用历史经验】参考同项目同类问题的已验证解法，优先沿用成功策略与关键约束，"
        "同时核对当前上下文差异。"
    ),
}


def as_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if isinstance(obj, int):
        return {"id": obj}
    return dict(obj)


def mode_policy(mode: str | None = DEFAULT_STRATEGY_MODE) -> dict[str, Any]:
    """Return operating mode policy for ``LOCAL_FIRST``, ``BALANCED``, or ``FAST``."""
    if mode is None or (isinstance(mode, str) and not mode.strip()):
        norm = DEFAULT_STRATEGY_MODE
    elif isinstance(mode, str):
        norm = mode.strip().upper()
    else:
        raise ValueError("运行模式必须是字符串")
    if norm not in _MODE_POLICIES:
        raise ValueError(f"无效的运行模式：{mode}，仅支持 {', '.join(STRATEGY_MODES)}")
    return dict(_MODE_POLICIES[norm])


def strategy_directive(strategy: str, prior_attempt: Any = None, experience_note: str = "") -> str:
    """Return concise Chinese execution guidance appended to dynamic user prompts per attempt."""
    if not strategy:
        strategy = "direct"
    if strategy not in _STRATEGY_DIRECTIVES:
        raise ValueError(f"无效的执行策略：{strategy}")

    parts = [_STRATEGY_DIRECTIVES[strategy]]
    prior = as_dict(prior_attempt)
    if prior:
        attempt_no = prior.get("attempt_no") or 1
        prev_strategy = prior.get("strategy") or "direct"
        prev_err_type = prior.get("error_type") or "unknown"
        prev_summary = truncate_text(prior.get("summary") or prior.get("error") or "", 220)
        stats = []
        ct = int(prior.get("checks_total") or 0)
        cp = int(prior.get("checks_passed") or 0)
        tt = int(prior.get("tests_total") or 0)
        tp = int(prior.get("tests_passed") or 0)
        if ct > 0:
            stats.append(f"检查 {cp}/{ct}")
        if tt > 0:
            stats.append(f"测试 {tp}/{tt}")
        stats_str = f"（{'，'.join(stats)}）" if stats else ""
        ref = f"上一轮参考：第 {attempt_no} 次（策略 {prev_strategy}，错误类型 {prev_err_type}{stats_str}）"
        if prev_summary:
            ref += f"：{prev_summary}"
        parts.append(ref)

    note = experience_note.strip() if isinstance(experience_note, str) else ""
    if note:
        parts.append("同项目有效经验：" + truncate_text(note, 260))

    return "\n".join(parts)
