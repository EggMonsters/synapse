"""Adaptive automatic subtask decomposition for oversized or stalled tasks."""

from __future__ import annotations

import re
from typing import Any, Callable

from synapse_core.common import FILE_HEADER_RE, truncate_text
from synapse_core.solver.errors import normalize_paths, parse_worker_signal
from synapse_core.solver.strategies import as_dict

_BULLET_SPLIT_RE = re.compile(r"^\s*(?:\d+[.)、]\s+|[-*•]\s+)(.+)$")
_VALID_SUBTASK_KINDS = frozenset({"auto", "plan", "code", "fix", "review", "docs"})


def _extract_context_file_list(task_dict: dict[str, Any]) -> list[str]:
    ctx_files = normalize_paths(task_dict.get("context_files"))
    if ctx_files:
        return ctx_files
    ctx = task_dict.get("context") or ""
    if not isinstance(ctx, str) or not ctx:
        return []
    raw_hdrs = [
        re.sub(r"\s*\((?:L\d+-L\d+|AST:[^)]+)\)\s*$", "", m.group(1).strip())
        for m in FILE_HEADER_RE.finditer(ctx)
    ]
    return normalize_paths(raw_hdrs)


def _partition_into_chunks(items: list[str], max_chunks: int = 3) -> list[list[str]]:
    n = len(items)
    if n <= 1:
        return [list(items)] if n == 1 else []
    k = min(max_chunks, n)
    base, rem = divmod(n, k)
    chunks = []
    pos = 0
    for i in range(k):
        size = base + (1 if i < rem else 0)
        chunks.append(list(items[pos : pos + size]))
        pos += size
    return chunks


def _extract_prompt_segments(prompt_text: str) -> list[str]:
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        return []
    lines = [ln.strip() for ln in prompt_text.replace("\r\n", "\n").splitlines() if ln.strip()]
    bullets = []
    for ln in lines:
        m = _BULLET_SPLIT_RE.match(ln)
        if m and len(m.group(1).strip()) >= 4:
            bullets.append(m.group(1).strip())
    if len(bullets) >= 2:
        return bullets

    unique = []
    seen = set()
    for ln in lines:
        for part in re.split(r"[;；]+", ln):
            seg = part.strip()
            if len(seg) >= 6 and seg not in seen:
                seen.add(seg)
                unique.append(seg)
    return unique if len(unique) >= 2 else []


def _subtasks_from_signal(
    raw_subs: list[Any],
    *,
    make_sub: Callable[..., dict[str, Any]],
    base_title: str,
    base_prompt: str,
    reason_line: str,
    write_files: list[str],
    read_files: list[str],
    kind: str,
    target_fn: str,
    test_command: str,
) -> list[dict[str, Any]]:
    cleaned = [item for item in raw_subs if (isinstance(item, str) and item.strip()) or isinstance(item, dict)][:8]
    if not cleaned:
        return []
    out: list[dict[str, Any]] = []
    total = len(cleaned)
    for idx, item in enumerate(cleaned, 1):
        if isinstance(item, dict):
            sub_prompt = str(item.get("prompt") or item.get("title") or "").strip()
            if not sub_prompt:
                continue
            spec = make_sub(
                len(out) + 1,
                str(item.get("title") or "").strip() or f"{base_title} - 子任务 {idx}/{total}",
                sub_prompt,
                sub_write=normalize_paths(item.get("write_files")) if "write_files" in item else list(write_files),
                sub_read=normalize_paths(item.get("read_files")) if "read_files" in item else list(read_files),
                sub_kind=item.get("kind") or kind,
                sub_target=str(item.get("target_function") or target_fn).strip(),
                sub_test_cmd=item.get("test_command") if "test_command" in item else test_command,
            )
            if isinstance(item.get("ref"), str) and item["ref"].strip():
                spec["ref"] = item["ref"].strip()[:64]
            if isinstance(item.get("depends_on_refs"), list):
                spec["depends_on_refs"] = list(item["depends_on_refs"])
            out.append(spec)
        else:
            text = item.strip()
            matched_wf = [wf for wf in write_files if wf in text or wf.rsplit("/", 1)[-1] in text]
            sub_wf = matched_wf or ([write_files[idx - 1]] if len(write_files) == total else list(write_files))
            sub_prompt = (
                f"【自动拆分 {idx}/{total}】{text}\n"
                f"{reason_line}"
                f"原始任务背景：{base_prompt}\n"
                "请仅完成当前子任务范围，保证输出简洁完整且可验证。"
            )
            out.append(
                make_sub(
                    len(out) + 1,
                    f"{base_title} - 子任务 {idx}: {text}",
                    sub_prompt,
                    sub_write=sub_wf,
                    sub_target=target_fn,
                )
            )
    return out


def build_auto_subtasks(task: Any, signal_info: dict[str, Any] | None = None, reason: str = "") -> list[dict[str, Any]]:
    """Build atomic subtask specs directly consumable by ``planner.split_task_into_subtasks``."""
    t = as_dict(task)
    project = (t.get("project") or "默认项目").strip() or "默认项目"
    raw_prompt = (t.get("prompt") or "").strip()
    raw_title = (t.get("title") or "").strip()
    if not raw_title:
        first_line = next((ln.strip() for ln in raw_prompt.splitlines() if ln.strip()), "")
        raw_title = first_line or f"任务 #{t.get('id', '?')}"
    base_title = truncate_text(raw_title, 72)
    base_prompt = raw_prompt or base_title

    kind = (t.get("kind") or "code").strip()
    if kind not in _VALID_SUBTASK_KINDS:
        kind = "code"

    read_files = normalize_paths(t.get("read_files"))
    write_files = normalize_paths(t.get("write_files"))
    context = str(t.get("context") or "")[:36000]
    context_files = _extract_context_file_list(t)
    target_fn = (t.get("target_function") or "").strip()
    test_command = (t.get("test_command") or "").strip()[:500]

    sig = parse_worker_signal(t.get("output") or "") if signal_info is None else (signal_info if isinstance(signal_info, dict) else {})
    eff_reason = (reason or "").strip() or str(sig.get("reason") or "").strip()
    reason_line = f"拆分原因：{eff_reason}\n" if eff_reason else ""

    def _make_sub(idx, title, prompt, *, sub_write=None, sub_read=None, sub_kind=None, sub_target="", sub_test_cmd=None):
        eff_k = sub_kind if (sub_kind in _VALID_SUBTASK_KINDS) else kind
        return {
            "ref": f"S{idx}",
            "project": project,
            "title": truncate_text(title, 150),
            "prompt": truncate_text(prompt, 11500),
            "kind": eff_k,
            "read_files": list(read_files) if sub_read is None else list(sub_read),
            "write_files": list(write_files) if sub_write is None else list(sub_write),
            "target_function": truncate_text(sub_target, 400),
            "test_command": test_command if sub_test_cmd is None else str(sub_test_cmd or "")[:500],
            "context": context,
        }

    raw_subs = sig.get("subtasks") if isinstance(sig.get("subtasks"), list) else []
    from_sig = _subtasks_from_signal(
        raw_subs,
        make_sub=_make_sub,
        base_title=base_title,
        base_prompt=base_prompt,
        reason_line=reason_line,
        write_files=write_files,
        read_files=read_files,
        kind=kind,
        target_fn=target_fn,
        test_command=test_command,
    )
    if from_sig:
        return from_sig

    if len(write_files) >= 2:
        total = len(write_files)
        return [
            _make_sub(
                idx,
                f"{base_title} - 文件 {idx}/{total}: {wf}",
                (
                    f"【按文件拆分 {idx}/{total}】仅针对文件 `{wf}` 完成对应改动与自检。\n"
                    f"{reason_line}原始任务目标：{base_prompt}\n约束：本次仅允许修改 `{wf}`，严禁修改其他文件。"
                ),
                sub_write=[wf],
                sub_read=read_files,
                sub_target=target_fn,
                sub_test_cmd=test_command,
            )
            for idx, wf in enumerate(write_files, 1)
        ]

    symbols = []
    if target_fn:
        seen_sym = set()
        for sym in re.split(r"[,;、\s]+", target_fn):
            s = sym.strip()
            if s and s not in seen_sym:
                seen_sym.add(s)
                symbols.append(s)
    if len(symbols) >= 2:
        chunks = _partition_into_chunks(symbols, max_chunks=3)
        return [
            _make_sub(
                idx,
                f"{base_title} - 符号组 {idx}/{len(chunks)}: {', '.join(chunk)}",
                (
                    f"【按目标符号拆分 {idx}/{len(chunks)}】聚焦实现/修复符号：{', '.join(chunk)}。\n"
                    f"{reason_line}原始任务目标：{base_prompt}\n请保持其余既有接口稳定，仅完成本批次符号并验证。"
                ),
                sub_target=", ".join(chunk),
            )
            for idx, chunk in enumerate(chunks, 1)
        ]

    if len(context_files) >= 2:
        chunks = _partition_into_chunks(context_files, max_chunks=3)
        return [
            _make_sub(
                idx,
                f"{base_title} - 模块 {idx}/{len(chunks)}: {', '.join(chunk)}",
                (
                    f"【按上下文模块拆分 {idx}/{len(chunks)}】聚焦处理相关文件：{', '.join(chunk)}。\n"
                    f"{reason_line}原始任务目标：{base_prompt}\n请聚焦本批上下文涉及的接口与逻辑，控制输出篇幅。"
                ),
                sub_read=sorted(set(read_files) | set(chunk)),
                sub_target=target_fn,
            )
            for idx, chunk in enumerate(chunks, 1)
        ]

    segments = _extract_prompt_segments(raw_prompt)
    if len(segments) >= 2:
        chunks = _partition_into_chunks(segments, max_chunks=3)
        return [
            _make_sub(
                idx,
                f"{base_title} - 阶段 {idx}/{len(chunks)}: {chunk[0]}",
                (
                    f"【按需求分段拆分 {idx}/{len(chunks)}】仅完成以下子需求：\n"
                    + "\n".join(f"- {s}" for s in chunk)
                    + f"\n{reason_line}总体背景：{base_title}\n请保持改动最小且可独立验证。"
                ),
                sub_target=target_fn,
            )
            for idx, chunk in enumerate(chunks, 1)
        ]

    step1_kind = "plan" if kind in ("code", "fix", "auto") else kind
    step1_write = [] if kind in ("code", "fix", "auto") else list(write_files)
    return [
        _make_sub(
            1,
            f"{base_title} - 步骤 1：骨架与接口确认",
            (
                "【自动拆分 1/2：骨架与接口确认】\n"
                f"{reason_line}请先梳理核心数据结构、函数签名、边界条件与最小改动清单（输出精炼设计骨架，避免冗长全文）：\n"
                f"{base_prompt}"
            ),
            sub_write=step1_write,
            sub_kind=step1_kind,
            sub_target=target_fn,
            sub_test_cmd="",
        ),
        _make_sub(
            2,
            f"{base_title} - 步骤 2：核心实现与验证",
            (
                "【自动拆分 2/2：核心实现与验证】\n"
                f"{reason_line}基于上一步确认的接口骨架与边界清单，完成核心实现、异常处理与测试验证：\n"
                f"{base_prompt}"
            ),
            sub_write=write_files,
            sub_kind=kind,
            sub_target=target_fn,
            sub_test_cmd=test_command,
        ),
    ]
