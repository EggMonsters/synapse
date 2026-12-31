"""Token estimation, context-window fitting, and pre-generation output budgeting."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from synapse_core.common import FILE_HEADER_RE, normalize_rel_path
from synapse_core.context.assembler import compact_python_block

_REQ_ITEM_RE = re.compile(r"^\s*(?:\d+[.)、]|[-*•])\s+\S", re.MULTILINE)
_OUTPUT_KIND_WEIGHTS = {
    "code": 1.20,
    "fix": 1.08,
    "auto": 1.00,
    "plan": 0.85,
    "docs": 0.72,
    "review": 0.68,
}
_HIGH_OUTPUT_KEYWORDS = (
    "完整实现",
    "从零实现",
    "重写",
    "重构",
    "全部模块",
    "所有模块",
    "单元测试",
    "集成测试",
    "full implementation",
    "from scratch",
    "rewrite",
    "comprehensive",
    "end-to-end",
)


def estimate_tokens(text: Any) -> int:
    """Conservative token estimate for mixed Chinese/English/code without external tokenizers."""
    if not isinstance(text, str) or not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, int(ascii_chars / 3.4 + non_ascii * 1.45) + 8)


def estimate_messages_tokens(messages: Any) -> int:
    """Estimate total token count across chat messages."""
    total = 16
    for msg in messages or ():
        total += 12 + estimate_tokens(msg.get("content") or "")
    return total


def fit_to_context_window(
    messages: list[dict[str, str]],
    cap: int,
    context_window: int,
    min_output: int = 512,
    margin: int = 256,
) -> tuple[list[dict[str, str]], int, str]:
    """Dynamically adapt output cap and dynamic prompt layers to fit a worker's live context window.

    Leaves ``messages`` untouched when already within budget so KV prefix caches remain byte-identical.
    """
    if not context_window or context_window <= 0:
        return messages, cap, ""

    est = estimate_messages_tokens(messages)
    if est + cap + margin <= context_window:
        return messages, cap, ""

    available_for_output = context_window - est - margin
    if available_for_output >= min_output:
        new_cap = max(min_output, min(cap, available_for_output))
        return messages, new_cap, f"动态调整输出上限 {cap}→{new_cap}"

    target_prompt_tokens = max(512, context_window - min_output - margin)
    adjusted = [dict(m) for m in messages]
    new_cap = min(cap, min_output)

    if len(adjusted) >= 2:
        sys_tokens = estimate_tokens(adjusted[0].get("content") or "") + 28
        user_budget_tokens = target_prompt_tokens - sys_tokens
        if user_budget_tokens >= 256:
            user_text = adjusted[1].get("content") or ""
            ratio = user_budget_tokens / max(1, estimate_tokens(user_text))
            max_user_chars = max(400, int(len(user_text) * ratio * 0.92))
            adjusted[1]["content"] = compact_python_block(user_text, max_user_chars)
            if estimate_messages_tokens(adjusted) <= target_prompt_tokens:
                return adjusted, new_cap, f"动态压缩用户上下文适配 {context_window} 窗口"

    if adjusted:
        user_tokens = estimate_tokens(adjusted[1].get("content") or "") + 28 if len(adjusted) >= 2 else 0
        sys_budget = max(256, target_prompt_tokens - min(user_tokens, target_prompt_tokens // 3))
        sys_text = adjusted[0].get("content") or ""
        ratio = sys_budget / max(1, estimate_tokens(sys_text))
        max_sys_chars = max(400, int(len(sys_text) * ratio * 0.90))
        adjusted[0]["content"] = compact_python_block(sys_text, max_sys_chars)
        if len(adjusted) >= 2 and estimate_messages_tokens(adjusted) > target_prompt_tokens:
            rem = max(256, target_prompt_tokens - estimate_tokens(adjusted[0]["content"]) - 32)
            user_text = adjusted[1].get("content") or ""
            ratio2 = rem / max(1, estimate_tokens(user_text))
            adjusted[1]["content"] = compact_python_block(user_text, max(300, int(len(user_text) * ratio2 * 0.90)))

    return adjusted, new_cap, f"动态压缩上下文适配 {context_window} 窗口"


def _extract_path_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            items = parsed if isinstance(parsed, list) else [line for line in s.splitlines() if line.strip()]
        except ValueError:
            items = [line for line in s.splitlines() if line.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = normalize_rel_path(item)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _extract_context_block_tokens(context_text: str) -> tuple[dict[str, int], list[str]]:
    if not isinstance(context_text, str) or not context_text.strip():
        return {}, []
    text = context_text.replace("\r\n", "\n")
    matches = list(FILE_HEADER_RE.finditer(text))
    if not matches:
        return {}, []
    token_map: dict[str, int] = {}
    names: list[str] = []
    seen: set[str] = set()
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[match.end() : end].strip()
        norm = normalize_rel_path(match.group(1))
        if not norm:
            continue
        toks = estimate_tokens(body)
        token_map[norm] = max(token_map.get(norm, 0), toks)
        base = Path(norm).name
        if base:
            token_map[base] = max(token_map.get(base, 0), toks)
        if norm not in seen:
            seen.add(norm)
            names.append(norm)
    return token_map, names


def _disk_file_tokens(norm_path: str, base_dir: str | Path | None) -> int:
    p = Path(norm_path)
    if p.is_absolute():
        target = p
    elif base_dir is not None:
        target = Path(base_dir) / norm_path
    else:
        return 0
    try:
        if not target.is_file():
            return 0
        raw = target.read_bytes()[:262144]
    except OSError:
        return 0
    if not raw:
        return 0
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return max(1, int(len(raw) / 3.4) + 8)
    return estimate_tokens(text)


def _suggest_splits(write_files: list[str], ctx_files: list[str], warn: bool) -> list[str]:
    if not warn:
        return []
    if len(write_files) >= 2:
        if len(write_files) <= 6:
            return [f"子任务 {i}: 仅修改 {wf}" for i, wf in enumerate(write_files, 1)]
        groups: dict[str, list[str]] = {}
        order: list[str] = []
        for wf in write_files:
            top = wf.split("/", 1)[0] if "/" in wf else "root"
            if top not in groups:
                groups[top] = []
                order.append(top)
            groups[top].append(wf)
        return [
            f"子任务 {i}: 模块 {mod}（{', '.join(groups[mod][:4])}{' 等' if len(groups[mod]) > 4 else ''}）"
            for i, mod in enumerate(order, 1)
        ]
    if len(write_files) == 1:
        wf = write_files[0]
        return [
            f"子任务 1: 梳理 {wf} 接口骨架与改动范围",
            f"子任务 2: 实现 {wf} 核心逻辑与测试验证",
        ]
    if len(ctx_files) >= 2:
        return [f"子任务 {i}: 聚焦处理 {cf}" for i, cf in enumerate(ctx_files[:5], 1)]
    return [
        "子任务 1: 骨架与接口确认",
        "子任务 2: 核心实现与验证",
    ]


def estimate_output_tokens(task: Any, max_tokens: int = 4096, base_dir: str | Path | None = None) -> dict[str, Any]:
    """Estimate expected model output tokens before execution to prevent deterministic truncation."""
    t = dict(task) if isinstance(task, dict) or hasattr(task, "keys") else {}
    cap = max(1, int(max_tokens or 4096))

    write_files = _extract_path_list(t.get("write_files"))
    prompt = str(t.get("prompt") or "").strip()
    checks = t.get("checks") or ""
    if isinstance(checks, (list, tuple)):
        checks = "\n".join(str(c).strip() for c in checks if str(c).strip())
    else:
        checks = str(checks).strip()
    context = str(t.get("context") or "")
    target_fn = str(t.get("target_function") or "").strip()

    kind = str(t.get("kind") or "auto").strip().lower()
    if kind not in _OUTPUT_KIND_WEIGHTS:
        kind = "auto"
    kind_weight = _OUTPUT_KIND_WEIGHTS[kind]

    ctx_block_tokens, ctx_files = _extract_context_block_tokens(context)

    prompt_tokens = estimate_tokens(prompt)
    checks_tokens = estimate_tokens(checks)
    req_items = len(_REQ_ITEM_RE.findall(prompt))
    prompt_lower = prompt.lower()
    kw_hits = sum(1 for kw in _HIGH_OUTPUT_KEYWORDS if kw in prompt_lower)
    kw_bonus = min(450, kw_hits * 90)

    measured_files = 0
    if write_files:
        total_file_est = 0
        default_per_file = 440 if kind in ("code", "fix", "auto") else (300 if kind == "plan" else 250)
        for wf in write_files:
            disk_toks = _disk_file_tokens(wf, base_dir)
            file_toks = disk_toks if disk_toks > 0 else ctx_block_tokens.get(wf, ctx_block_tokens.get(Path(wf).name, 0))
            if file_toks > 0:
                measured_files += 1
                if target_fn and len(write_files) == 1:
                    per_file = min(file_toks, max(320, int(file_toks * 0.45)))
                elif kind in ("review", "docs"):
                    per_file = max(200, int(file_toks * 0.45))
                elif kind == "plan":
                    per_file = max(240, int(file_toks * 0.55))
                else:
                    per_file = max(320, int(file_toks * 0.80))
            else:
                per_file = default_per_file
            total_file_est += per_file

        multi_file_overhead = max(0, len(write_files) - 2) * 110
        extra_reqs = max(0, req_items - len(write_files)) * 100
        raw_est = (
            120
            + total_file_est
            + multi_file_overhead
            + int(prompt_tokens * 0.85)
            + int(checks_tokens * 1.5)
            + extra_reqs
            + kw_bonus
        )
    else:
        ctx_tokens = sum(ctx_block_tokens.get(cf, 0) for cf in ctx_files) if ctx_files else estimate_tokens(context)
        ctx_factor = 0.40 if kind in ("code", "fix") else (0.30 if kind in ("auto", "plan") else 0.22)
        raw_est = (
            220
            + int(ctx_tokens * ctx_factor)
            + int(prompt_tokens * 1.15)
            + int(checks_tokens * 1.5)
            + req_items * 110
            + kw_bonus
        )

    estimated = max(1, int(round(raw_est * kind_weight)))
    ratio = round(estimated / cap, 4)
    warn = ratio >= 0.70
    oversized = (ratio >= 0.75) and (len(write_files) >= 2 or estimated >= cap)
    suggested_splits = _suggest_splits(write_files, ctx_files, warn)

    factors = []
    if write_files:
        factors.append(f"{len(write_files)} 个写入文件")
    if measured_files:
        factors.append(f"{measured_files} 个已有源码计入规模")
    factors.append(f"类型 {kind}")
    factor_note = "，".join(factors)

    if oversized:
        reason = (
            f"预估输出约 {estimated} tokens（达上限 {cap} 的 {ratio:.0%}；{factor_note}），"
            f"存在高截断风险，强烈建议拆分为更小原子任务"
        )
    elif warn:
        reason = (
            f"预估输出约 {estimated} tokens（达上限 {cap} 的 {ratio:.0%}；{factor_note}），"
            f"接近输出上限，建议考虑拆分"
        )
    else:
        reason = (
            f"预估输出约 {estimated} tokens（占上限 {cap} 的 {ratio:.0%}；{factor_note}），"
            f"处于安全输出预算范围内"
        )

    return {
        "estimated_output_tokens": estimated,
        "max_tokens": cap,
        "ratio": ratio,
        "warn": warn,
        "oversized": oversized,
        "suggested_splits": suggested_splits,
        "reason": reason,
    }
