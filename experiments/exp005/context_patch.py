"""EXP-005 deterministic public AST context slicing, atomic SEARCH/REPLACE patching, and read-only verifier."""

from __future__ import annotations

import ast
import difflib
import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Any

from synapse_core.common import sha256_file

_PATCH_HEADER_RE = re.compile(
    r"^\s*(?:###\s*PATCH:|PATCH:)\s*([A-Za-z0-9_./\\-]+\.py)\s*$",
    re.MULTILINE,
)
_FILE_HEADER_RE = re.compile(
    r"^\s*(?:###\s*FILE:|FILE:)\s*([A-Za-z0-9_./\\-]+\.py)\s*$",
    re.MULTILINE,
)
_SEARCH_MARKER = "<<<<<<< SEARCH"
_DIVIDER_MARKER = "======="
_REPLACE_MARKER = ">>>>>>> REPLACE"

_LINE_REF_RE = re.compile(r"([A-Za-z0-9_./-]+\.py):(\d+)")
_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "when", "into", "must",
    "should", "return", "none", "true", "false", "def", "class", "import", "self",
    "assert", "pytest", "test", "tests", "src", "file", "files", "line", "lines",
    "error", "value", "type", "str", "int", "bool", "list", "dict", "tuple",
})


def _normalize_rel_posix(raw: str) -> str:
    text = (raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def snapshot_allowed_digest(work_dir: Path, allowed_files: list[str] | tuple[str, ...]) -> str:
    h = hashlib.sha256()
    for rel in sorted(set(allowed_files)):
        target = work_dir / rel
        raw = target.read_bytes() if target.is_file() else b""
        norm = raw.replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(norm).digest())
    return h.hexdigest()


def workspace_non_allowed_hashes(work_dir: Path, allowed_files: list[str] | tuple[str, ...]) -> dict[str, str]:
    """Hash every file in work_dir outside allowed_files (tests, specs, other src files) to detect tampering."""
    allowed_set = set(allowed_files)
    hashes: dict[str, str] = {}
    for fp in sorted(work_dir.rglob("*"), key=lambda p: p.as_posix()):
        if not fp.is_file() or "__pycache__" in fp.parts or fp.suffix == ".pyc":
            continue
        rel = fp.relative_to(work_dir).as_posix()
        if rel in allowed_set:
            continue
        hashes[rel] = sha256_file(fp)
    return hashes


def compute_allowed_diff(
    baseline_dir: Path,
    work_dir: Path,
    allowed_files: list[str] | tuple[str, ...],
) -> str:
    chunks: list[str] = []
    for rel in sorted(set(allowed_files)):
        b_path = baseline_dir / rel
        w_path = work_dir / rel
        b_lines = b_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if b_path.is_file() else []
        w_lines = w_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if w_path.is_file() else []
        if b_lines == w_lines:
            continue
        diff = difflib.unified_diff(b_lines, w_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}")
        chunks.append("".join(diff))
    return "".join(chunks)


def _extract_public_query_signals(
    requirement: str,
    public_tests_text: str,
    latest_feedback: str,
) -> tuple[set[str], dict[str, set[int]]]:
    """Extract deterministic keywords and traceback line references from public-only inputs."""
    combined = "\n".join((requirement or "", public_tests_text or "", latest_feedback or ""))
    tokens: set[str] = set()
    for match in _IDENT_RE.finditer(combined):
        tok = match.group(0)
        low = tok.lower()
        if low in _STOP_WORDS:
            continue
        tokens.add(tok)
        if "_" in tok:
            for part in tok.split("_"):
                if len(part) >= 3 and part.lower() not in _STOP_WORDS:
                    tokens.add(part)

    line_refs: dict[str, set[int]] = {}
    for match in _LINE_REF_RE.finditer(latest_feedback or ""):
        fname = Path(match.group(1)).name
        try:
            lineno = int(match.group(2))
        except ValueError:
            continue
        if lineno >= 1:
            line_refs.setdefault(fname, set()).add(lineno)
    return tokens, line_refs


def _slice_oversized_python_file(
    rel_path: str,
    text: str,
    max_chars: int,
    query_tokens: set[str],
    line_refs: dict[str, set[int]],
) -> str:
    """Deterministically slice a large Python file into verbatim AST blocks matching public signals."""
    lines = text.splitlines()
    if len(text) <= max_chars:
        return text

    target_lines = line_refs.get(Path(rel_path).name, set())
    low_tokens = {t.lower() for t in query_tokens}

    imports_end = 0
    outline: list[str] = []
    blocks: list[tuple[int, int, str, str]] = []  # (start_1idx, end_1idx, symbol, body)

    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None

    if tree is not None:
        for node in tree.body:
            start = max(1, getattr(node, "lineno", 1))
            end = max(start, getattr(node, "end_lineno", start))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports_end = max(imports_end, end)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sig = lines[start - 1].rstrip()
                outline.append(f"{sig}  # L{start}-L{end}")
                blocks.append((start, end, node.name, "\n".join(lines[start - 1 : end])))
            elif isinstance(node, ast.ClassDef):
                sig = lines[start - 1].rstrip()
                outline.append(f"{sig}  # L{start}-L{end}")
                class_body_start = start
                first_method_start = None
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        c_start = max(1, getattr(child, "lineno", 1))
                        c_end = max(c_start, getattr(child, "end_lineno", c_start))
                        if first_method_start is None:
                            first_method_start = c_start
                        c_sig = lines[c_start - 1].rstrip()
                        outline.append(f"    {c_sig.lstrip()}  # L{c_start}-L{c_end}")
                        blocks.append((c_start, c_end, f"{node.name}.{child.name}", "\n".join(lines[c_start - 1 : c_end])))
                header_end = min(end, (first_method_start - 1) if first_method_start else end)
                if header_end >= class_body_start:
                    blocks.append((class_body_start, header_end, node.name, "\n".join(lines[class_body_start - 1 : header_end])))
            elif end - start <= 40:
                blocks.append((start, end, f"module_L{start}", "\n".join(lines[start - 1 : end])))
    else:
        # Fallback chunking when a candidate temporarily has a SyntaxError
        chunk_sz = 100
        for s in range(1, len(lines) + 1, chunk_sz):
            e = min(len(lines), s + chunk_sz - 1)
            blocks.append((s, e, f"chunk_L{s}", "\n".join(lines[s - 1 : e])))

    header_lines = lines[: min(len(lines), max(imports_end, 40))]
    header_text = "\n".join(header_lines)
    if len(header_text) > max_chars // 5:
        header_text = header_text[: max_chars // 5].rsplit("\n", 1)[0]

    outline_text = "\n".join(outline)
    if len(outline_text) > max_chars // 4:
        outline_text = outline_text[: max_chars // 4].rsplit("\n", 1)[0] + "\n# ... (outline truncated)"

    def _score(blk: tuple[int, int, str, str]) -> tuple[int, int, int]:
        start, end, sym, body = blk
        score = 0
        for ln in target_lines:
            if start - 5 <= ln <= end + 5:
                score += 60
        sym_low = sym.lower()
        sym_parts = {sym_low} | {p for p in re.split(r"[._]", sym_low) if len(p) >= 3}
        for tok in low_tokens:
            if tok in sym_parts:
                score += 18
            elif tok in sym_low:
                score += 8
        body_low = body.lower()
        matched_body = sum(1 for tok in low_tokens if tok in body_low)
        score += min(40, matched_body * 3)
        # Mild preference for focused methods over gigantic blocks
        size_penalty = len(body) // 4000
        return (score - size_penalty, -start, -len(body))

    ranked = sorted(blocks, key=_score, reverse=True)
    header_section = f"# --- File header (L1-L{len(header_lines)}) ---\n{header_text}\n"
    outline_section = f"\n# --- AST outline ({rel_path}, {len(lines)} lines total) ---\n{outline_text}\n" if outline_text else ""
    base_len = len(header_section) + len(outline_section) + 120
    remaining = max(1000, max_chars - base_len)

    chosen: list[tuple[int, int, str, str]] = []
    used_ranges: list[tuple[int, int]] = []
    for blk in ranked:
        s, e, sym, body = blk
        if any(not (e < us or s > ue) for us, ue in used_ranges):
            continue
        snippet = body
        if len(snippet) > remaining:
            if remaining < 600:
                continue
            snippet = snippet[: remaining - 80].rsplit("\n", 1)[0]
        entry_len = len(snippet) + 64
        if entry_len > remaining:
            continue
        chosen.append((s, e, sym, snippet))
        used_ranges.append((s, e))
        remaining -= entry_len
        if remaining < 400:
            break

    chosen.sort(key=lambda x: x[0])
    parts = [header_section]
    if outline_section:
        parts.append(outline_section)
    parts.append("\n# --- Verbatim relevant slices (copy exact lines for SEARCH blocks) ---\n")
    for s, e, sym, snippet in chosen:
        parts.append(f"\n# [slice {rel_path} L{s}-L{e} :: {sym}]\n{snippet}\n")
    assembled = "".join(parts)
    if len(assembled) > max_chars:
        assembled = assembled[: max_chars - 40].rsplit("\n", 1)[0] + "\n# [truncated]"
    return assembled


def compute_context_char_limit(context_limit: int) -> int:
    """Compute a deterministic context char cap that preserves full 8192 output_cap and policy <=36000."""
    if context_limit and context_limit <= 24000:
        avail_tokens = max(3500, context_limit - 8192 - 1600)
        return min(22000, max(12000, int(avail_tokens * 3.0)))
    return 32000


def build_public_context(
    work_dir: Path,
    allowed_files: list[str] | tuple[str, ...],
    public_test_files: list[str],
    requirement: str,
    latest_feedback: str = "",
    *,
    max_chars: int = 32000,
) -> str:
    """Assemble deterministic public-only context identically for A and B (strictly <= 35000 chars)."""
    hard_cap = min(35000, max(4000, int(max_chars)))
    test_blocks: list[str] = []
    public_tests_raw: list[str] = []
    for rel in sorted(public_test_files):
        fp = work_dir / rel
        if not fp.is_file():
            continue
        txt = fp.read_text(encoding="utf-8", errors="replace")
        public_tests_raw.append(txt)
        test_blocks.append(f"=== 公开测试: {rel} ===\n{txt.rstrip()}\n")

    tests_section = "\n".join(test_blocks)
    if len(tests_section) > hard_cap // 3:
        tests_section = tests_section[: hard_cap // 3].rsplit("\n", 1)[0] + "\n# [public test truncated]\n"

    src_budget = max(2000, hard_cap - len(tests_section) - 256)
    query_tokens, line_refs = _extract_public_query_signals(
        requirement, "\n".join(public_tests_raw), latest_feedback
    )

    sorted_allowed = sorted(set(allowed_files))
    raw_sources = {
        rel: (work_dir / rel).read_text(encoding="utf-8", errors="replace")
        for rel in sorted_allowed
        if (work_dir / rel).is_file()
    }
    total_raw = sum(len(t) + len(rel) + 40 for rel, t in raw_sources.items())

    source_blocks: list[str] = []
    if total_raw <= src_budget:
        for rel in sorted_allowed:
            if rel in raw_sources:
                source_blocks.append(f"--- 文件: {rel} ---\n{raw_sources[rel].rstrip()}\n")
    else:
        # Allocate full text to small files first, then slice oversized files cleanly.
        per_file_fair = src_budget // max(1, len(raw_sources))
        small = [rel for rel in sorted_allowed if rel in raw_sources and len(raw_sources[rel]) + 60 <= per_file_fair]
        large = [rel for rel in sorted_allowed if rel in raw_sources and rel not in small]
        used_chars = 0
        file_texts: dict[str, str] = {}
        for rel in small:
            file_texts[rel] = raw_sources[rel]
            used_chars += len(raw_sources[rel]) + len(rel) + 40
        rem = max(1500, src_budget - used_chars)
        per_large = max(1200, rem // max(1, len(large)))
        for rel in large:
            file_texts[rel] = _slice_oversized_python_file(
                rel, raw_sources[rel], per_large - len(rel) - 48, query_tokens, line_refs
            )
        for rel in sorted_allowed:
            if rel in file_texts:
                source_blocks.append(f"--- 文件: {rel} ---\n{file_texts[rel].rstrip()}\n")

    assembled = "\n".join(source_blocks) + ("\n" + tests_section if tests_section else "")
    if len(assembled) > hard_cap:
        assembled = assembled[: hard_cap - 32].rsplit("\n", 1)[0] + "\n# [context capped]"
    return assembled


# ---------------------------------------------------------------------------
# Atomic Patch Parser & Applicator (SEARCH/REPLACE primary + FILE fallback)
# ---------------------------------------------------------------------------

def parse_patch_response(
    raw_output: str,
    allowed_files: set[str],
) -> tuple[list[tuple[str, str, str]], dict[str, str], list[str], bool]:
    """Parse `### PATCH:` SEARCH/REPLACE blocks and optional `### FILE:` full-file blocks.

    Returns (search_replace_hunks, full_file_replacements, errors, unclosed).
    Each hunk is (rel_path, search_text, replace_text).
    """
    text = (raw_output or "").replace("\r\n", "\n")
    headers: list[tuple[int, int, str, str]] = []
    for m in _PATCH_HEADER_RE.finditer(text):
        headers.append((m.start(), m.end(), "patch", _normalize_rel_posix(m.group(1))))
    for m in _FILE_HEADER_RE.finditer(text):
        headers.append((m.start(), m.end(), "file", _normalize_rel_posix(m.group(1))))
    headers.sort(key=lambda x: x[0])

    if not headers:
        return [], {}, ["输出中未找到 `### PATCH: <path>` 或 `### FILE: <path>` 补丁标记"], False

    hunks: list[tuple[str, str, str]] = []
    full_files: dict[str, str] = {}
    errors: list[str] = []
    unclosed = False

    for idx, (_, end_pos, kind, rel) in enumerate(headers):
        sec_end = headers[idx + 1][0] if idx + 1 < len(headers) else len(text)
        section = text[end_pos:sec_end]

        p = PurePosixPath(rel)
        if (
            not rel
            or p.as_posix() != rel
            or p.is_absolute()
            or ".." in p.parts
            or ":" in rel
            or rel not in allowed_files
        ):
            errors.append(f"越权或非法路径（不在允许修改白名单中）: {rel}")
            continue

        if kind == "patch":
            pos = 0
            found_any = False
            while True:
                s_idx = section.find(_SEARCH_MARKER, pos)
                if s_idx == -1:
                    break
                found_any = True
                s_nl = section.find("\n", s_idx)
                if s_nl == -1:
                    unclosed = True
                    errors.append(f"文件 {rel} 的 SEARCH 块未闭合")
                    break
                if section.startswith(f"{_DIVIDER_MARKER}\n", s_nl + 1):
                    d_idx = s_nl
                else:
                    d_idx = section.find(f"\n{_DIVIDER_MARKER}\n", s_nl)
                    if d_idx == -1:
                        unclosed = True
                        errors.append(f"文件 {rel} 的 SEARCH 块缺少 `{_DIVIDER_MARKER}` 分隔线")
                        break
                search_body = section[s_nl + 1 : d_idx] if d_idx > s_nl else ""
                rep_start = d_idx + len(f"\n{_DIVIDER_MARKER}\n") if d_idx > s_nl else (s_nl + 1 + len(f"{_DIVIDER_MARKER}\n"))
                if section.startswith(_REPLACE_MARKER, rep_start):
                    r_idx = rep_start - 1
                else:
                    r_idx = section.find(f"\n{_REPLACE_MARKER}", rep_start)
                    if r_idx == -1:
                        unclosed = True
                        errors.append(f"文件 {rel} 的 REPLACE 块缺少 `{_REPLACE_MARKER}` 结束标记")
                        break
                replace_body = section[rep_start:r_idx] if r_idx >= rep_start else ""
                if not search_body:
                    errors.append(f"文件 {rel} 包含空的 SEARCH 块")
                else:
                    hunks.append((rel, search_body, replace_body))
                pos = (r_idx + 1 + len(_REPLACE_MARKER)) if r_idx >= rep_start else (rep_start + len(_REPLACE_MARKER))
            if not found_any:
                errors.append(f"文件 {rel} 声明了 `### PATCH:` 但缺少 `{_SEARCH_MARKER}` 块")
        else:
            fence_open = re.search(r"```(?:python|py)?\s*\n", section)
            if not fence_open:
                errors.append(f"文件 {rel} 缺少 ```python 代码块")
                continue
            body_start = fence_open.end()
            fence_close = section.find("```", body_start)
            if fence_close == -1:
                unclosed = True
                errors.append(f"文件 {rel} 代码块未闭合（可能截断）")
                continue
            code = section[body_start:fence_close]
            full_files[rel] = code.rstrip("\n") + "\n"

    return hunks, full_files, errors, unclosed


def apply_patches_atomically(
    work_dir: Path,
    raw_output: str,
    allowed_files: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    """Validate and apply all patch/file changes atomically inside work_dir."""
    allowed_set = set(allowed_files)
    hunks, full_files, errors, unclosed = parse_patch_response(raw_output, allowed_set)
    if errors or unclosed or (not hunks and not full_files):
        return {
            "ok": False,
            "applied_files": [],
            "errors": errors or ["未解析到任何有效补丁"],
            "unclosed": unclosed,
            "syntax_errors": [],
        }

    # Stage all changes in memory first so partial failures never mutate disk.
    staged: dict[str, str] = {}
    root_resolved = work_dir.resolve()
    apply_errors: list[str] = []

    for rel, content in full_files.items():
        staged[rel] = content

    for rel, search_body, replace_body in hunks:
        if rel not in staged:
            target = (work_dir / rel).resolve()
            if not target.is_relative_to(root_resolved) or not target.is_file():
                apply_errors.append(f"目标文件不存在或路径非法: {rel}")
                continue
            staged[rel] = target.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        cur = staged[rel]
        count = cur.count(search_body)
        if count == 0:
            preview = search_body.splitlines()[0][:80] if search_body.splitlines() else ""
            apply_errors.append(f"文件 {rel} 未找到匹配的 SEARCH 代码段（首行: {preview!r}）")
            continue
        if count > 1:
            preview = search_body.splitlines()[0][:80] if search_body.splitlines() else ""
            apply_errors.append(f"文件 {rel} 的 SEARCH 代码段匹配到 {count} 处不唯一（首行: {preview!r}），请增加上下文行")
            continue
        staged[rel] = cur.replace(search_body, replace_body, 1)

    if apply_errors:
        return {
            "ok": False,
            "applied_files": [],
            "errors": apply_errors,
            "unclosed": False,
            "syntax_errors": [],
        }

    applied_files: list[str] = []
    syntax_errors: list[str] = []
    for rel, new_text in sorted(staged.items()):
        target = (work_dir / rel).resolve()
        if not target.is_relative_to(root_resolved) or target.is_symlink():
            return {
                "ok": False,
                "applied_files": [],
                "errors": [f"禁止写入符号链接或工作区外路径: {rel}"],
                "unclosed": False,
                "syntax_errors": [],
            }
        # Preserve original CRLF only if original file had pure CRLF; normalize otherwise.
        orig_raw = target.read_bytes() if target.is_file() else b""
        write_text = new_text.replace("\n", "\r\n") if (b"\r\n" in orig_raw and b"\n" not in orig_raw.replace(b"\r\n", b"")) else new_text
        target.write_bytes(write_text.encode("utf-8"))
        applied_files.append(rel)
        try:
            ast.parse(new_text, filename=rel)
        except SyntaxError as exc:
            syntax_errors.append(f"{rel}:{exc.lineno}: SyntaxError: {exc.msg}")

    return {
        "ok": True,
        "applied_files": applied_files,
        "errors": [],
        "unclosed": False,
        "syntax_errors": syntax_errors,
    }


# ---------------------------------------------------------------------------
# Read-Only Host Verifier (Prevents Unverified / Truncated Caching)
# ---------------------------------------------------------------------------

def verify_readonly_answer(
    role: str,
    answer: str,
    allowed_files: list[str] | tuple[str, ...],
) -> tuple[bool, str]:
    """Independent host acceptance check for read-only review/diagnosis replies."""
    text = (answer or "").strip()
    if len(text) < 40:
        return False, "too_short"
    if text.count("```") % 2 != 0:
        return False, "unclosed_code_fence"
    if text[-1] in (":", "：", "、", "-", "*", "(", "[", "{", ",", "，"):
        return False, "abrupt_ending"
    if role == "review":
        low = text.lower()
        file_hits = any(
            (rel.lower() in low)
            or (Path(rel).name.lower() in low)
            or (len(Path(rel).stem) >= 3 and re.search(rf"\b{re.escape(Path(rel).stem.lower())}\b", low))
            for rel in allowed_files
        )
        if not file_hits:
            return False, "missing_file_reference"
    return True, "accepted"


