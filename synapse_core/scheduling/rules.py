"""Deterministic rule-based intent classification and reasoning-effort routing."""

from __future__ import annotations

from typing import Any

EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high")

KINDS: dict[str, str] = {
    "plan": "拆分需求，设计架构，制定计划和验收标准",
    "code": "实现功能，编写代码或测试",
    "fix": "诊断错误并修复已有代码",
    "review": "审查代码，识别缺陷和回归风险",
    "docs": "整理文档，解释或总结已有内容",
}

_RULE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("review", ("审查", "审阅", "review")),
    ("fix", ("修复", "报错", "bug", "fix")),
    ("plan", ("计划", "规划", "拆分", "架构", "plan")),
    ("docs", ("文档", "说明", "总结", "docs", "readme")),
)


def rule_kind(prompt: str) -> str:
    """Classify task intent using deterministic keyword heuristics."""
    prefix = (prompt or "")[:300].lower()
    for kind, words in _RULE_KEYWORDS:
        if any(word in prefix for word in words):
            return kind
    return "code"


def route(task: dict[str, Any], profiles: list[dict[str, Any]]) -> tuple[str, str]:
    """Choose reasoning effort using Laplace-smoothed empirical pass reliability."""
    if task["effort"] != "auto":
        return task["effort"], "指定推理强度"
    kind = task["kind"]
    baseline = "low" if kind in ("docs", "code") else "medium"
    samples = [
        p
        for p in profiles
        if p["kind"] == kind
        and p["model"] == task["model"]
        and p.get("revision") == task.get("revision")
    ]
    if not samples:
        return baseline, "暂无同类样本，采用初始配置"

    def score(profile: dict[str, Any]) -> float:
        reliability = (profile["passed"] + 1) / (profile["total"] + 2)
        return reliability - min(profile["avg_ms"] / 300000, 0.15)

    successful = [p for p in samples if p["passed"]]
    if not successful:
        return "high", "当前样本尚未通过，提升推理强度"
    best = max(successful, key=score)
    return best["effort"], f"同类通过 {best['passed']}/{best['total']}，平均 {best['avg_ms'] / 1000:.1f} 秒"
