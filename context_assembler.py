"""Precise context assembly (AST/function slicing + SHA-256 parse cache) and dynamic context-window budgeting."""

import ast
import hashlib
import json
import re
import threading
from pathlib import Path

_PARSE_CACHE_LOCK = threading.Lock()
_PARSE_CACHE = {}  # (path_str, sha256) -> parsed metadata
_MAX_PARSE_CACHE = 128
_RANGE_RE = re.compile(r"^(.*):(\d+)-(\d+)$")
_CTX_FILE_HEADER_RE = re.compile(r"^---\s*文件:\s*(.+?)\s*---$", re.MULTILINE)
_CTX_HEADER_SUFFIX_RE = re.compile(r"\s+\((?:L\d+-L\d+|AST:[^)]+)\)\s*$")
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


def estimate_tokens(text):
    """Conservative token estimate for mixed Chinese/English/code without external tokenizers."""
    if not isinstance(text, str) or not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, int(ascii_chars / 3.4 + non_ascii * 1.45) + 8)


def estimate_messages_tokens(messages):
    total = 16
    for msg in messages or ():
        total += 12 + estimate_tokens(msg.get("content") or "")
    return total


def _file_sha256(raw_bytes):
    return hashlib.sha256(raw_bytes).hexdigest()


def _parse_python_cached(path_str, sha256_hex, text):
    key = (path_str, sha256_hex)
    with _PARSE_CACHE_LOCK:
        cached = _PARSE_CACHE.get(key)
        if cached is not None:
            return cached, True

    lines = text.splitlines()
    parsed = {"ok": False, "imports": [], "skeleton": [], "symbols": {}}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        parsed = {"ok": False, "imports": [], "skeleton": [], "symbols": {}}
    else:
        imports = []
        skeleton = []
        symbols = {}

        def _slice(node):
            start = max(1, getattr(node, "lineno", 1))
            end = max(start, getattr(node, "end_lineno", start))
            return "\n".join(lines[start - 1 : end])

        def _sig(node):
            start = max(1, getattr(node, "lineno", 1))
            return lines[start - 1].rstrip()

        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.append(_slice(node))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                skeleton.append(_sig(node))
                symbols[node.name] = _slice(node)
            elif isinstance(node, ast.ClassDef):
                skeleton.append(_sig(node))
                symbols[node.name] = _slice(node)
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        skeleton.append("    " + _sig(child).lstrip())
                        symbols[child.name] = _slice(child)
                        symbols[f"{node.name}.{child.name}"] = _slice(child)
        parsed = {"ok": True, "imports": imports, "skeleton": skeleton, "symbols": symbols}

    with _PARSE_CACHE_LOCK:
        if len(_PARSE_CACHE) >= _MAX_PARSE_CACHE:
            _PARSE_CACHE.pop(next(iter(_PARSE_CACHE)))
        _PARSE_CACHE[key] = parsed
    return parsed, False


def clear_parse_cache():
    with _PARSE_CACHE_LOCK:
        _PARSE_CACHE.clear()


def _parse_spec(file_spec):
    """Support either 'path/to/file.py' or 'path/to/file.py:10-80'."""
    match = _RANGE_RE.match(file_spec.strip())
    if match:
        path_part, start_s, end_s = match.group(1), match.group(2), match.group(3)
        start, end = int(start_s), int(end_s)
        if start >= 1 and end >= start:
            return path_part, (start, end)
    return file_spec.strip(), None


def assemble_files(file_specs, target_functions=None, base_dir=None, max_chars=36000):
    """Assemble precise, deterministic, SHA-256-cached context blocks from architect-specified files."""
    if not file_specs:
        return "", {"files": [], "cache_hits": 0, "cache_misses": 0, "extracted": False}

    targets = []
    if isinstance(target_functions, str):
        targets = [t.strip() for t in re.split(r"[,;\s]+", target_functions) if t.strip()]
    elif isinstance(target_functions, (list, tuple, set)):
        targets = [str(t).strip() for t in target_functions if str(t).strip()]

    root = Path(base_dir).resolve() if base_dir else Path.cwd().resolve()
    items = []
    seen = set()
    hits = 0
    misses = 0
    extracted_any = False

    for raw_spec in file_specs:
        if not isinstance(raw_spec, str) or not raw_spec.strip():
            continue
        path_part, line_range = _parse_spec(raw_spec)
        path = Path(path_part)
        if not path.is_absolute():
            path = (root / path).resolve()
        else:
            path = path.resolve()
        dedup_key = (str(path), line_range)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        raw_bytes = path.read_bytes()
        sha = _file_sha256(raw_bytes)
        text = raw_bytes.decode("utf-8")
        try:
            display_name = path.relative_to(root).as_posix()
        except ValueError:
            display_name = path.name

        if line_range is not None:
            lines = text.splitlines()
            s, e = line_range
            snippet = "\n".join(lines[s - 1 : e]).strip()
            header = f"--- 文件: {display_name} (L{s}-L{e}) ---"
            body = snippet
            extracted_any = True
        elif targets and path.suffix.lower() == ".py":
            parsed, was_hit = _parse_python_cached(str(path), sha, text)
            hits += 1 if was_hit else 0
            misses += 0 if was_hit else 1
            matched = []
            if parsed["ok"]:
                for name in targets:
                    if name in parsed["symbols"]:
                        matched.append(parsed["symbols"][name])
            if matched:
                extracted_any = True
                parts = []
                if parsed["imports"]:
                    parts.append("# Imports\n" + "\n".join(parsed["imports"]))
                if parsed["skeleton"]:
                    parts.append("# Interface Skeleton\n" + "\n".join(parsed["skeleton"]))
                parts.append("# Target Implementation\n" + "\n\n".join(matched))
                header = f"--- 文件: {display_name} (AST:{','.join(targets)}) ---"
                body = "\n\n".join(parts)
            else:
                header = f"--- 文件: {display_name} ---"
                body = text.strip()
        else:
            header = f"--- 文件: {display_name} ---"
            body = text.strip()

        if body:
            items.append((display_name.lower(), display_name, f"{header}\n{body}"))

    items.sort(key=lambda item: (item[0], item[1]))
    assembled = "\n\n".join(item[2] for item in items)
    if max_chars and len(assembled) > max_chars:
        assembled = assembled[: max_chars - 32].rstrip() + "\n... [上下文已按上限截断]"
    meta = {
        "files": [item[1] for item in items],
        "cache_hits": hits,
        "cache_misses": misses,
        "extracted": extracted_any,
    }
    return assembled, meta


def compact_python_block(text, max_chars):
    """Shrink oversized context deterministically while preserving file headers and Python signatures."""
    if len(text) <= max_chars:
        return text
    if max_chars <= 80:
        return text[:max_chars]
    head = int(max_chars * 0.65)
    tail = max_chars - head - 28
    return text[:head].rstrip() + "\n... [动态窗口压缩] ...\n" + text[-max(0, tail):].lstrip()


def fit_to_context_window(messages, cap, context_window, min_output=512, margin=256):
    """Dynamically adapt output cap and dynamic prompt layers to fit a worker's live context window.

    Returns (adjusted_messages, adjusted_cap, note).
    If already within budget, returns messages untouched so prefix caches stay 100% byte-identical.
    """
    if not context_window or context_window <= 0:
        return messages, cap, ""

    est = estimate_messages_tokens(messages)
    if est + cap + margin <= context_window:
        return messages, cap, ""

    # Step 1: First trim output cap down toward min_output (zero impact on prompt or prefix cache!).
    available_for_output = context_window - est - margin
    if available_for_output >= min_output:
        new_cap = max(min_output, min(cap, available_for_output))
        return messages, new_cap, f"动态调整输出上限 {cap}→{new_cap}"

    # Step 2: Prompt itself exceeds (context_window - min_output - margin); compact least-stable layers first.
    target_prompt_tokens = max(512, context_window - min_output - margin)
    adjusted = [dict(m) for m in messages]
    new_cap = min(cap, min_output)

    # First trim user message (contains dynamic memory / feedback / task details) while leaving system intact if possible.
    if len(adjusted) >= 2:
        sys_tokens = estimate_tokens(adjusted[0].get("content") or "") + 28
        user_budget_tokens = target_prompt_tokens - sys_tokens
        if user_budget_tokens >= 256:
            user_text = adjusted[1].get("content") or ""
            # Keep chars proportional to token budget
            ratio = user_budget_tokens / max(1, estimate_tokens(user_text))
            max_user_chars = max(400, int(len(user_text) * ratio * 0.92))
            adjusted[1]["content"] = compact_python_block(user_text, max_user_chars)
            if estimate_messages_tokens(adjusted) <= target_prompt_tokens:
                return adjusted, new_cap, f"动态压缩用户上下文适配 {context_window} 窗口"

    # If system context itself exceeds window, compact system context as last resort.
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


def _normalize_budget_path(raw):
    if not isinstance(raw, str):
        return ""
    text = _CTX_HEADER_SUFFIX_RE.sub("", raw.strip()).strip()
    m = _RANGE_RE.match(text)
    if m and int(m.group(2)) >= 1 and int(m.group(3)) >= int(m.group(2)):
        text = m.group(1).strip()
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def _extract_path_list(raw):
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
    out = []
    seen = set()
    for item in items:
        norm = _normalize_budget_path(item)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _extract_context_block_tokens(context_text):
    """Parse `--- 文件: <name> ---` blocks and return ({norm_or_base: tokens}, [norm_names])."""
    if not isinstance(context_text, str) or not context_text.strip():
        return {}, []
    text = context_text.replace("\r\n", "\n")
    matches = list(_CTX_FILE_HEADER_RE.finditer(text))
    if not matches:
        return {}, []
    token_map = {}
    names = []
    seen = set()
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        norm = _normalize_budget_path(match.group(1))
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


def _disk_file_tokens(norm_path, base_dir):
    """Read an existing file on disk (when absolute or base_dir is provided) and estimate its tokens."""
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


def _suggest_splits(write_files, ctx_files, warn):
    if not warn:
        return []
    if len(write_files) >= 2:
        if len(write_files) <= 6:
            return [f"子任务 {i}: 仅修改 {wf}" for i, wf in enumerate(write_files, 1)]
        groups = {}
        order = []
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


def estimate_output_tokens(task, max_tokens=4096, base_dir=None):
    """Estimate expected model output tokens before execution to prevent deterministic truncation.

    Combines write_files count, existing file size (disk or context block), task kind weight,
    and prompt complexity to return budget metrics and conservative split suggestions.
    """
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
