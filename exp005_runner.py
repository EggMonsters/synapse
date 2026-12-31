"""Synapse EXP-005 formal paired experiment runner.

Executes the preregistered two-stage real-repository benchmark defined in
docs/EXP_005_PROTOCOL.md on top of the frozen candidate policy in
exp005_policy.py and the preflight-verified packages under .synapse/exp005/.

Key guarantees:
- Strict public/private isolation: model workspaces receive only public/<sid>/
  (plus test_public_2.py when entering Stage 2); hidden tests, reference
  patches, and upstream grading tests never enter the model workspace or
  feedback channel.
- Hardened Docker evaluation: pins the exact prepared image digest
  (synapse-exp005:py312-rc) with --network=none --read-only --cap-drop=ALL
  --security-opt=no-new-privileges --memory=512m --cpus=1 --pids-limit=64
  --user=65534:65534. Fails closed when Docker or the pinned image is absent.
- Identical AST-aware public context selection and atomic SEARCH/REPLACE
  (+ small-file fallback) patch application for both arms A and B.
- Strict remote cost guardrails (--allow-remote, --pricing, --max-usd > 0)
  with pre-call conservative reservation, DeepSeek prompt_cache_hit_tokens and
  reasoning_tokens accounting, and transient retry reserves.
- Immutable completed-archive resumes, local engine provenance checks on
  partial resumes, and whole-pair atomic recovery on infrastructure errors.
"""

from __future__ import annotations

import argparse
import ast
import copy
import csv
import difflib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any

import exp004_runner as e4
import exp005_policy
import exp005_preflight
import models
import providers

ROOT = Path(__file__).resolve().parent
TABLES_DIR = ROOT / "benchmarks" / "exp005"
PROTOCOL_VERSION = "exp005.v1"
CHECKPOINT_SCHEMA_VERSION = "exp005.checkpoint.v1"
DEFAULT_EXP005_IMAGE = "synapse-exp005:py312-rc"
DEFAULT_REVIEW_PROMPT = (
    "仅依据当前提供的公开需求、公开测试和源码上下文，用不超过 250 字的要点简明列出："
    "1) 涉及的源文件名与核心修改点；2) 关键边界条件；3) 需防范的回归风险。"
    "不要输出完整代码或补丁。"
)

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
_PYTEST_FAILED_SUMMARY_RE = re.compile(
    r"^(?:FAILED|ERROR)\s+(\S+::\S+)\s*-\s*([A-Za-z_][A-Za-z0-9_.]*)(?::|\s|$)",
    re.MULTILINE,
)
_PYTEST_EXC_LINE_RE = re.compile(r"^E\s+([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Failure))\b", re.MULTILINE)
_LINE_REF_RE = re.compile(r"([A-Za-z0-9_./-]+\.py):(\d+)")
_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "when", "into", "must",
    "should", "return", "none", "true", "false", "def", "class", "import", "self",
    "assert", "pytest", "test", "tests", "src", "file", "files", "line", "lines",
    "error", "value", "type", "str", "int", "bool", "list", "dict", "tuple",
})

_DOCKER_INFRA_EXIT_CODES = frozenset({125, 126, 127, 137})
_COLLECTION_MARKERS = (
    "ERROR collecting ",
    "SyntaxError:",
    "IndentationError:",
    "TabError:",
    "ImportError:",
    "ModuleNotFoundError:",
    "NameError:",
    "AttributeError:",
    "TypeError:",
    "interrupted:",
)


class Exp005InfraError(exp005_policy.EvaluationError):
    """Sandbox, container, or host infrastructure fault (not a scored model failure)."""


class Exp005SafetyHalt(RuntimeError):
    """Protocol safety violation (stale cache acceptance, disallowed write, or tampering)."""


# ---------------------------------------------------------------------------
# Path, Hash, and Schedule Helpers
# ---------------------------------------------------------------------------

def _normalize_rel_posix(raw: str) -> str:
    text = (raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _to_wsl_path(path: Path) -> str:
    resolved = path.resolve()
    raw = str(resolved)
    if os.name != "nt":
        return raw
    if len(raw) >= 2 and raw[1] == ":":
        drive = raw[0].lower()
        rest = raw[2:].replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}"
    return raw.replace("\\", "/")


def _policy_sha256() -> str:
    return e4.runner_script_sha256(Path(exp005_policy.__file__).resolve())


def _runner_sha256() -> str:
    return e4.runner_script_sha256(Path(__file__).resolve())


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
        hashes[rel] = e4.sha256_file(fp)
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


def resolve_exp005_root(exp005_root: str | Path | None = None, data_dir: str | Path | None = None) -> Path:
    candidates: list[Path] = []
    if exp005_root:
        candidates.append(Path(exp005_root))
    if data_dir:
        candidates.append(Path(data_dir) / "exp005")
    candidates.append(ROOT / ".synapse" / "exp005")
    # Support worktree checkouts pointing back to main checkout's .synapse/exp005
    if ROOT.parent.name == "synapse-worktrees":
        candidates.append(ROOT.parent.parent / "synapse" / ".synapse" / "exp005")
    for cand in candidates:
        if (cand / "tasks.private.csv").is_file() and (cand / "public").is_dir() and (cand / "private").is_dir():
            return cand.resolve()
    searched = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(f"未找到 EXP-005 私有任务包目录（已检查：{searched}）；请通过 --exp005-root 显式指定")


def load_exp005_schedule(
    exp005_root: Path,
    *,
    model_layer: str,
    pair_indices: list[int] | None = None,
    scenarios: list[str] | None = None,
    verify_digests: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load and validate EXP-005 schedule rows and bound scenario metadata for a model layer."""
    if model_layer not in ("cloud", "local"):
        raise ValueError(f"无效模型层 {model_layer!r}，仅支持 cloud 或 local")
    tasks = exp005_preflight.records(TABLES_DIR / "tasks.csv")
    blocks = exp005_preflight.records(TABLES_DIR / "blocks.csv")
    exp005_preflight.schedule(tasks, blocks)
    frozen = exp005_preflight.records(exp005_root / "tasks.private.csv")

    tasks_by_id = {r["scenario_id"]: r for r in tasks}
    frozen_by_id = {r["scenario_id"]: r for r in frozen}

    layer_rows = [b for b in blocks if b["model_layer"] == model_layer]
    if pair_indices is not None:
        wanted_idx = set(pair_indices)
        known_idx = {int(b["pair_index"]) for b in layer_rows}
        unknown = sorted(wanted_idx - known_idx)
        if unknown:
            raise ValueError(f"model_layer={model_layer} 下存在无效或跨层的 pair_index: {unknown}")
        layer_rows = [b for b in layer_rows if int(b["pair_index"]) in wanted_idx]
    if scenarios is not None:
        wanted_sc = set(scenarios)
        known_sc = {b["scenario_id"] for b in layer_rows}
        unknown_sc = sorted(wanted_sc - known_sc)
        if unknown_sc:
            raise ValueError(f"未知场景 ID: {unknown_sc}")
        layer_rows = [b for b in layer_rows if b["scenario_id"] in wanted_sc]
    if not layer_rows:
        raise ValueError("筛选后的 EXP-005 排程为空")

    scenario_bundles: dict[str, dict[str, Any]] = {}
    for b in layer_rows:
        sid = b["scenario_id"]
        if sid in scenario_bundles:
            continue
        t_row = tasks_by_id[sid]
        f_row = frozen_by_id.get(sid)
        if not f_row:
            raise ValueError(f"tasks.private.csv 缺少场景 {sid}")
        for k in ("scenario_id", "repo_slot", "change_type", "repo_ref", "private_eval_digest", "image_digest"):
            if t_row[k] != f_row[k]:
                raise ValueError(f"{sid}: tasks.csv 与 tasks.private.csv 字段 {k} 不一致")
        pub_dir = exp005_root / "public" / sid
        priv_dir = exp005_root / "private" / sid
        meta = json.loads((priv_dir / "manifest.json").read_text(encoding="utf-8"))
        if verify_digests:
            pub_sha = exp005_preflight.digest(pub_dir)
            priv_sha = exp005_preflight.digest(priv_dir)
            if pub_sha != meta["public_sha256"]:
                raise ValueError(f"{sid}: public 包摘要与 manifest.json 不一致")
            if priv_sha != f_row["private_eval_digest"]:
                raise ValueError(f"{sid}: private 包摘要与 tasks.private.csv 不一致")
        allowed = json.loads((pub_dir / "allowed.json").read_text(encoding="utf-8"))
        if allowed != meta["allowed"] or not allowed:
            raise ValueError(f"{sid}: allowed.json 与 manifest.json 不一致")
        scenario_bundles[sid] = {
            "scenario_id": sid,
            "repo_slot": t_row["repo_slot"],
            "change_type": t_row["change_type"],
            "repo_ref": t_row["repo_ref"],
            "image_digest": t_row["image_digest"],
            "public_sha256": meta["public_sha256"],
            "private_eval_digest": t_row["private_eval_digest"],
            "public_dir": pub_dir,
            "private_dir": priv_dir,
            "allowed": list(allowed),
            "manifest": meta,
        }

    planned_pairs = [
        {
            "pair_index": int(b["pair_index"]),
            "scenario_id": b["scenario_id"],
            "repo_slot": b["repo_slot"],
            "model_layer": b["model_layer"],
            "first_arm": b["first_arm"],
            "second_arm": b["second_arm"],
            "order": [b["first_arm"], b["second_arm"]],
        }
        for b in layer_rows
    ]
    return planned_pairs, scenario_bundles


# ---------------------------------------------------------------------------
# Deterministic Public-Only AST-Aware Context Selection (Identical for A & B)
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Hardened Docker Evaluator (Pinned Image Digest, Public vs Private Isolation)
# ---------------------------------------------------------------------------

def parse_pytest_output(text: str, returncode: int) -> dict[str, Any]:
    """Parse verbose pytest output into structured case statuses and normalized (test_id, exc_type) failures."""
    cases: dict[str, str] = {}
    for ln in (text or "").splitlines():
        if not ln.startswith("test") or "::" not in ln:
            continue
        for state in ("PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS"):
            marker = " " + state
            if marker in ln:
                cases[ln.split(marker, 1)[0]] = state
                break

    exc_by_node: dict[str, str] = {}
    for m in _PYTEST_FAILED_SUMMARY_RE.finditer(text or ""):
        exc_by_node[m.group(1)] = m.group(2)

    fallback_exc = "AssertionError"
    exc_match = _PYTEST_EXC_LINE_RE.search(text or "")
    if exc_match:
        fallback_exc = exc_match.group(1)

    failure_nodes = sorted(k for k, v in cases.items() if v in ("FAILED", "ERROR"))
    normalized_failures = tuple(
        (node, exc_by_node.get(node, fallback_exc))
        for node in failure_nodes
    )
    has_collection_error = (
        returncode not in _DOCKER_INFRA_EXIT_CODES
        and (
            "ERROR collecting " in (text or "")
            or (len(cases) == 0 and any(marker in (text or "") for marker in _COLLECTION_MARKERS))
        )
    )
    return {
        "returncode": returncode,
        "cases": cases,
        "failures": normalized_failures,
        "tests_run": len(cases),
        "has_collection_error": has_collection_error,
        "has_error_status": ("ERROR " in (text or "")) or any(v == "ERROR" for v in cases.values()),
    }


def _detect_src_package(work_dir: Path) -> str:
    src_dir = work_dir / "src"
    if not src_dir.is_dir():
        raise Exp005InfraError(f"工作区缺少 src/ 目录: {work_dir}")
    for entry in sorted(src_dir.iterdir(), key=lambda p: p.name):
        if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__" and not entry.name.endswith(".egg-info"):
            return entry.name
    raise Exp005InfraError(f"工作区 src/ 下未找到有效 Python 包: {work_dir}")


class DockerSandboxEvaluator:
    """Runs public or isolated private pytest checks inside the pinned EXP-005 Docker image."""

    _PROBE_SCRIPT = (
        "import sys, pytest, importlib\n"
        "from pathlib import Path\n"
        "module = importlib.import_module(sys.argv[1])\n"
        "assert Path(module.__file__).is_relative_to('/work/src'), module\n"
        "raise SystemExit(pytest.main(sys.argv[2:]))\n"
    )

    def __init__(
        self,
        *,
        image_ref: str = DEFAULT_EXP005_IMAGE,
        expected_image_digest: str = "",
        docker_via_wsl: str = "",
    ) -> None:
        self.image_ref = image_ref
        self.expected_image_digest = expected_image_digest
        self.docker_via_wsl = docker_via_wsl.strip()

    def _docker_prefix(self) -> list[str]:
        if self.docker_via_wsl:
            wsl_bin = shutil.which("wsl")
            if not wsl_bin:
                raise Exp005InfraError("指定了 --docker-via-wsl 但未找到 wsl 命令")
            return [wsl_bin, "-d", self.docker_via_wsl, "--", "docker"]
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise Exp005InfraError("未检测到 docker CLI；请在 WSL2 Debian 13 内运行或传入 --docker-via-wsl Debian")
        return [docker_bin]

    def verify_available(self) -> tuple[bool, str]:
        try:
            prefix = self._docker_prefix()
            res = subprocess.run(
                prefix + ["image", "inspect", "--format", "{{.Id}}", self.image_ref],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError, Exp005InfraError) as exc:
            return False, str(exc)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip().splitlines()
            return False, f"Docker 镜像 {self.image_ref} 不可用: {err[0] if err else res.returncode}"
        got_id = (res.stdout or "").strip()
        if self.expected_image_digest and got_id != self.expected_image_digest:
            return False, f"Docker 镜像摘要不匹配: expected={self.expected_image_digest} got={got_id}"
        return True, f"docker:{self.image_ref} ({got_id})"

    def _run_pytest_container(self, mount_dir: Path, pkg: str, targets: list[str], *, timeout: int = 100) -> tuple[int, str, float]:
        prefix = self._docker_prefix()
        mount_src = _to_wsl_path(mount_dir) if self.docker_via_wsl else str(mount_dir.resolve())
        cmd = prefix + [
            "run", "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--memory=512m",
            "--cpus=1",
            "--user=65534:65534",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=96m",
            "-v", f"{mount_src}:/work:ro",
            self.image_ref,
            "python", "-B", "-c", self._PROBE_SCRIPT, pkg,
            "-p", "no:cacheprovider", "--tb=short", "-v", *targets,
        ]
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise Exp005InfraError(f"容器评测执行异常: {type(exc).__name__}: {exc}") from exc
        elapsed_s = round(time.monotonic() - t0, 3)
        text = (proc.stdout or b"").decode("utf-8", errors="replace")
        if proc.returncode in _DOCKER_INFRA_EXIT_CODES:
            raise Exp005InfraError(f"容器启动或运行时基础设施异常 (exit={proc.returncode}): {text.strip()[:400]}")
        if "AssertionError" in text and "/work/src" in text and "is_relative_to" in text:
            raise Exp005InfraError(f"包导入隔离校验失败: {text.strip()[:400]}")
        return proc.returncode, text, elapsed_s

    def run_public(self, work_dir: Path, public_test_files: list[str], *, timeout: int = 100) -> dict[str, Any]:
        pkg = _detect_src_package(work_dir)
        rc, text, elapsed_s = self._run_pytest_container(work_dir, pkg, sorted(public_test_files), timeout=timeout)
        parsed = parse_pytest_output(text, rc)
        if parsed["tests_run"] == 0 and not parsed["has_collection_error"]:
            raise Exp005InfraError(f"公开测试未执行任何用例 (exit={rc}, ran=0): {text.strip()[:400]}")
        return {
            **parsed,
            "elapsed_s": elapsed_s,
            "tail": text.strip()[-2400:],
        }

    def run_private_grade(
        self,
        work_dir: Path,
        bundle: dict[str, Any],
        stage_num: int,
        *,
        run_upstream_check: bool = True,
        timeout: int = 120,
    ) -> dict[str, Any]:
        """Copy frozen work_dir to a disposable dir, overlay private tests, and grade in isolation."""
        sid = bundle["scenario_id"]
        private_dir: Path = bundle["private_dir"]
        meta: dict[str, Any] = bundle["manifest"]
        expected_public = ["test_public_1.py"] + (["test_public_2.py"] if stage_num == 2 else [])
        expected_hidden = ["test_hidden_1.py"] + (["test_hidden_2.py"] if stage_num == 2 else [])

        with tempfile.TemporaryDirectory(prefix=f"exp005_grade_{sid}_s{stage_num}_") as td:
            grade_dir = Path(td) / "work"
            shutil.copytree(work_dir, grade_dir)
            for hf in expected_hidden:
                shutil.copy2(private_dir / hf, grade_dir / hf)
            if stage_num == 2 and not (grade_dir / "test_public_2.py").is_file():
                shutil.copy2(private_dir / "test_public_2.py", grade_dir / "test_public_2.py")

            pkg = _detect_src_package(grade_dir)
            targets = list(meta["regression"]) + sorted(expected_public + expected_hidden)
            rc, text, elapsed_s = self._run_pytest_container(grade_dir, pkg, targets, timeout=timeout)
            parsed = parse_pytest_output(text, rc)
            if parsed["tests_run"] == 0 and not parsed["has_collection_error"]:
                raise Exp005InfraError(f"{sid} 阶段 {stage_num} 私有评分未运行任何用例 (exit={rc}): {text.strip()[:400]}")

            cases = parsed["cases"]
            upstream_cases = {k: v for k, v in cases.items() if k.startswith("tests/")}
            pub1 = {k: v for k, v in cases.items() if k.startswith("test_public_1.py::")}
            hid1 = {k: v for k, v in cases.items() if k.startswith("test_hidden_1.py::")}
            pub2 = {k: v for k, v in cases.items() if k.startswith("test_public_2.py::")}
            hid2 = {k: v for k, v in cases.items() if k.startswith("test_hidden_2.py::")}

            if not parsed["has_collection_error"]:
                if not upstream_cases:
                    raise Exp005InfraError(f"{sid} 阶段 {stage_num} 缺少上游回归用例结果")
                if len(pub1) != 1 or len(hid1) != 2:
                    raise Exp005InfraError(f"{sid} 阶段 {stage_num} 阶段1探针数异常: pub1={len(pub1)} hid1={len(hid1)}")
                if stage_num == 2 and (len(pub2) != 1 or len(hid2) != 2):
                    raise Exp005InfraError(f"{sid} 阶段 2 探针数异常: pub2={len(pub2)} hid2={len(hid2)}")

            upstream_ok = (
                not parsed["has_collection_error"]
                and bool(upstream_cases)
                and "PASSED" in upstream_cases.values()
                and set(upstream_cases.values()) <= {"PASSED", "SKIPPED", "XFAIL"}
            )
            pub1_ok = bool(pub1) and all(v == "PASSED" for v in pub1.values())
            hid1_ok = bool(hid1) and all(v == "PASSED" for v in hid1.values())
            pub2_ok = bool(pub2) and all(v == "PASSED" for v in pub2.values()) if stage_num == 2 else None
            hid2_ok = bool(hid2) and all(v == "PASSED" for v in hid2.values()) if stage_num == 2 else None

            if stage_num == 1:
                all_passed = (rc == 0) and (not parsed["has_error_status"]) and upstream_ok and pub1_ok and hid1_ok
            else:
                all_passed = (
                    (rc == 0) and (not parsed["has_error_status"])
                    and upstream_ok and pub1_ok and hid1_ok and bool(pub2_ok) and bool(hid2_ok)
                )

            upstream_updated_summary: dict[str, Any] | None = None
            if run_upstream_check and stage_num == 2 and (private_dir / "upstream").is_dir():
                shutil.copytree(private_dir / "upstream", grade_dir, dirs_exist_ok=True)
                up_reg = sorted(
                    f.relative_to(grade_dir).as_posix()
                    for f in (grade_dir / "tests").glob("test_*.py")
                    if f.name != "test_lib.py"
                )
                if sid == "R3-S4" and "tests/test_termui.py" in up_reg:
                    up_reg.remove("tests/test_termui.py")
                    up_reg.append("tests/test_termui.py::test_tempfile_pager_handles_ansi")
                up_targets = up_reg + sorted(expected_public + expected_hidden)
                u_rc, u_text, u_elapsed = self._run_pytest_container(grade_dir, pkg, up_targets, timeout=timeout)
                u_parsed = parse_pytest_output(u_text, u_rc)
                u_cases = u_parsed["cases"]
                u_up = {k: v for k, v in u_cases.items() if k.startswith("tests/")}
                u_ok = (
                    u_rc == 0
                    and not u_parsed["has_collection_error"]
                    and not u_parsed["has_error_status"]
                    and bool(u_up)
                    and "PASSED" in u_up.values()
                    and set(u_up.values()) <= {"PASSED", "SKIPPED", "XFAIL"}
                )
                upstream_updated_summary = {
                    "ok": u_ok,
                    "returncode": u_rc,
                    "tests_run": u_parsed["tests_run"],
                    "failed_cases": sorted(k for k, v in u_cases.items() if v in ("FAILED", "ERROR")),
                    "elapsed_s": u_elapsed,
                }

            return {
                "stage": stage_num,
                "all_passed": all_passed,
                "returncode": rc,
                "code_load_error": parsed["has_collection_error"],
                "upstream_regression_passed": upstream_ok,
                "stage1_public_passed": pub1_ok,
                "stage1_hidden_passed": hid1_ok,
                "stage2_public_passed": pub2_ok,
                "stage2_hidden_passed": hid2_ok,
                "tests_run": parsed["tests_run"],
                "upstream_counts": dict(Counter(upstream_cases.values())),
                "failed_cases": sorted(k for k, v in cases.items() if v in ("FAILED", "ERROR")),
                "custom_cases": {k: v for k, v in sorted(cases.items()) if not k.startswith("tests/")},
                "elapsed_s": elapsed_s,
                "tail": "" if all_passed else text.strip()[-2000:],
                "upstream_updated_check": upstream_updated_summary,
            }


# ---------------------------------------------------------------------------
# Metered Model Adapter (Budget Guardrails, Retries, Timeout Unwrapping, GPU)
# ---------------------------------------------------------------------------

def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError):
        return True
    return "timed out" in str(exc).lower()


def _make_metered_generator(
    *,
    resolved_provider: dict[str, Any] | None,
    is_remote: bool,
    dry_run: bool,
    cost_trackers: tuple[e4.CostTracker, ...],
    requests_log: list[dict[str, Any]],
    pair_index: int,
    scenario_id: str,
    arm: str,
    stage_ref: list[int],
    role_ref: list[str],
    allowed_files: list[str],
):
    """Build the metered generate callable passed into exp005_policy.Workflow."""
    api_key = str((resolved_provider or {}).get("key") or "")

    def _generate(task: dict[str, Any], parent_feedback: str, provider: dict[str, Any], *, output_cap: int) -> dict[str, Any]:
        stage_num = stage_ref[0]
        role = role_ref[0]

        if dry_run:
            if role in ("review", "diagnose"):
                out = f"Dry-run {role} finding referencing {allowed_files[0]} and public contract checks cleanly."
            else:
                out = f"### PATCH: {allowed_files[0]}\n<<<<<<< SEARCH\nDRY_RUN_NOOP\n=======\nDRY_RUN_NOOP\n>>>>>>> REPLACE\n"
            entry = {
                "pair_index": pair_index,
                "scenario_id": scenario_id,
                "arm": arm,
                "stage": stage_num,
                "role": role,
                "cap": output_cap,
                "dry_run": True,
                "finish_reason": "stop",
                "prompt_tokens": 100,
                "cached_tokens": 0,
                "completion_tokens": 25,
                "reasoning_tokens": 0,
                "elapsed_ms": 0,
                "retry_events": [],
            }
            requests_log.append(entry)
            return {
                "output": out,
                "tokens": 125,
                "ms": 0,
                "error": "",
                "prompt_tokens": 100,
                "cached_tokens": 0,
                "completion_tokens": 25,
                "reasoning_tokens": 0,
                "finish_reason": "stop",
                "budget_note": "",
            }

        call_provider = dict(provider)
        if api_key:
            call_provider["key"] = api_key
        if resolved_provider and resolved_provider.get("url"):
            call_provider["url"] = resolved_provider["url"]
        if resolved_provider and resolved_provider.get("model"):
            call_provider["model"] = resolved_provider["model"]

        est_chars = len(str(task.get("prompt") or "")) + len(str(task.get("context") or "")) + len(str(parent_feedback or ""))
        est_pt = math.ceil(est_chars * 1.5) + 512
        max_tries = 4 if is_remote else 1
        retry_events: list[dict[str, Any]] = []

        for attempt in range(1, max_tries + 1):
            try:
                for ct in cost_trackers:
                    ct.check_before_call(est_prompt_tokens=est_pt, max_output_tokens=output_cap)
            except e4.BudgetExceededError as exc:
                if retry_events:
                    requests_log.append({
                        "pair_index": pair_index, "scenario_id": scenario_id, "arm": arm,
                        "stage": stage_num, "role": role, "cap": output_cap,
                        "dry_run": False, "failed_only": True, "retry_events": list(retry_events),
                    })
                    setattr(exc, "retry_events", list(retry_events))
                raise

            t0 = time.monotonic()
            try:
                resp = models.generate(task, parent_feedback, call_provider, output_cap=output_cap)
            except e4.BudgetExceededError:
                raise
            except (TimeoutError, OSError, RuntimeError) as exc:
                elapsed_ms = round((time.monotonic() - t0) * 1000)
                is_to = _is_timeout_exception(exc)
                msg = str(exc)
                uncertain_billing = is_to or any(
                    tok in msg.lower() for tok in ("timed out", "timeout", "connection", "remote end closed")
                )
                reserve_usd = 0.0
                if uncertain_billing:
                    for ct in cost_trackers:
                        r_val = ct.reserve_uncertain_failure(est_pt, output_cap)
                        if r_val > reserve_usd:
                            reserve_usd = r_val
                else:
                    for ct in cost_trackers:
                        ct.failed_calls += 1
                retry_events.append({
                    "attempt": attempt,
                    "error": f"{type(exc).__name__}: {msg}",
                    "uncertain_billing": uncertain_billing,
                    "est_prompt_tokens": est_pt,
                    "max_output_tokens": output_cap,
                    "reserved_usd": round(reserve_usd, 6),
                    "elapsed_ms": elapsed_ms,
                })
                retryable = is_remote and any(
                    code in msg
                    for code in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "HTTP 429", "timed out", "timeout", "Connection")
                )
                if attempt < max_tries and retryable:
                    time.sleep(2 * attempt)
                    continue
                requests_log.append({
                    "pair_index": pair_index, "scenario_id": scenario_id, "arm": arm,
                    "stage": stage_num, "role": role, "cap": output_cap,
                    "dry_run": False, "failed_only": True, "timeout": is_to,
                    "elapsed_ms": elapsed_ms, "retry_events": list(retry_events),
                })
                if is_to:
                    raise TimeoutError(f"Model request timed out: {msg}") from exc
                raise Exp005InfraError(f"模型请求失败: {type(exc).__name__}: {msg}") from exc

            elapsed_ms = round((time.monotonic() - t0) * 1000)
            usage = {
                "prompt_tokens": resp.get("prompt_tokens"),
                "cached_tokens": resp.get("cached_tokens"),
                "completion_tokens": resp.get("completion_tokens"),
                "reasoning_tokens": resp.get("reasoning_tokens"),
                "total_tokens": resp.get("tokens"),
            }
            step_cost = {"peak_usd": None, "offpeak_usd": None}
            for idx_ct, ct in enumerate(cost_trackers):
                c_out = ct.record(usage, role=role, est_prompt_tokens=est_pt, max_output_tokens=output_cap)
                if idx_ct == 0:
                    step_cost = c_out

            req_entry: dict[str, Any] = {
                "pair_index": pair_index,
                "scenario_id": scenario_id,
                "arm": arm,
                "stage": stage_num,
                "role": role,
                "cap": output_cap,
                "dry_run": False,
                "finish_reason": resp.get("finish_reason") or "",
                "elapsed_ms": resp.get("ms") if resp.get("ms") is not None else elapsed_ms,
                "budget_note": resp.get("budget_note") or "",
                "retry_events": retry_events,
                **usage,
                **step_cost,
            }
            # Persist usage BEFORE optional local GPU telemetry so telemetry faults never drop spend.
            requests_log.append(req_entry)
            if not is_remote:
                gpu_snap = e4._safe_sample_gpu_telemetry()
                if gpu_snap is not None:
                    req_entry["gpu"] = gpu_snap
            return resp

        raise Exp005InfraError("重试循环异常结束")  # pragma: no cover

    return _generate


# ---------------------------------------------------------------------------
# Single-Arm Two-Stage Workflow Execution
# ---------------------------------------------------------------------------

def _build_stage_requirement(stage_num: int, spec_text: str, allowed_files: list[str]) -> str:
    patch_guide = (
        "请只修改允许白名单内的源文件。严格使用如下精确替换补丁格式（可包含多个补丁块）：\n"
        "### PATCH: <相对路径>\n"
        "<<<<<<< SEARCH\n"
        "<原文件中连续且唯一的精确代码行>\n"
        "=======\n"
        "<替换后的代码行>\n"
        ">>>>>>> REPLACE\n"
        "（仅当文件很短且需整体改写时，也可使用 `### FILE: <相对路径>` + ```python 代码块。）\n"
        "禁止修改任何测试文件或白名单之外的文件。"
    )
    stage_label = "第一阶段需求" if stage_num == 1 else "第二阶段追加需求（在保留第一阶段与既有回归行为的前提下完成）"
    return f"=== {stage_label} ===\n{spec_text.strip()}\n\n=== 输出格式约定 ===\n{patch_guide}"


def run_single_arm_workflow(
    bundle: dict[str, Any],
    *,
    pair_index: int,
    arm: str,
    resolved_provider: dict[str, Any] | None,
    judge_provider: dict[str, Any] | None,
    is_remote: bool,
    dry_run: bool,
    pricing: dict[str, Any] | None,
    max_usd: float,
    shared_cost: e4.CostTracker,
    evaluator: DockerSandboxEvaluator | None,
    with_review: bool = True,
    judge_mode: str = "policy",
    context_char_limit: int = 32000,
    artifacts_dir: Path | None = None,
    blind_id: str | None = None,
) -> dict[str, Any]:
    """Run one complete 2-stage workflow (Stage 1 -> Private Grade 1 -> Stage 2 -> Private Grade 2) for one arm."""
    sid = bundle["scenario_id"]
    allowed = list(bundle["allowed"])
    public_dir: Path = bundle["public_dir"]
    private_dir: Path = bundle["private_dir"]

    arm_cost = e4.CostTracker(pricing=pricing, max_usd=max_usd, is_remote=is_remote)
    requests_log: list[dict[str, Any]] = []
    stage_ref = [1]
    role_ref = ["draft"]
    arm_t0 = time.monotonic()
    gpu_before = e4._safe_sample_gpu_telemetry() if (not dry_run and not is_remote) else None

    worker_spec = {
        "name": (resolved_provider or {}).get("name") or ("dry-run" if dry_run else "exp005-worker"),
        "url": (resolved_provider or {}).get("url") or "http://127.0.0.1:1/v1",
        "model": (resolved_provider or {}).get("model") or ("dry-run-model" if dry_run else ""),
        "context_limit": int((resolved_provider or {}).get("context_limit") or (16384 if not is_remote else 65536)),
        "effort": bool((resolved_provider or {}).get("effort", False)),
    }

    gen_fn = _make_metered_generator(
        resolved_provider=resolved_provider,
        is_remote=is_remote,
        dry_run=dry_run,
        cost_trackers=(arm_cost, shared_cost),
        requests_log=requests_log,
        pair_index=pair_index,
        scenario_id=sid,
        arm=arm,
        stage_ref=stage_ref,
        role_ref=role_ref,
        allowed_files=allowed,
    )

    with tempfile.TemporaryDirectory(prefix=f"exp005_arm_{pair_index}_{sid}_{arm}_") as td:
        td_path = Path(td)
        work_dir = td_path / "work"
        state_dir = td_path / "state"
        shutil.copytree(public_dir, work_dir)
        baseline_non_allowed = workspace_non_allowed_hashes(work_dir, allowed)

        wf = exp005_policy.Workflow(
            state_dir,
            work_dir,
            arm,
            allowed,
            worker=worker_spec,
            generate=gen_fn,
        )

        # Optional local loopback Jev registration inside the isolated SQLite DB (never shared across arms/pairs)
        if judge_mode == "sync" and judge_provider and not dry_run and arm == "B":
            with wf.engine.connect(True) as db:
                raw_proto = str(judge_provider.get("protocol") or "jev")
                j_proto = raw_proto if raw_proto in ("chat", "jev") else "jev"
                j_spec = {
                    "name": judge_provider.get("name") or "Jev",
                    "protocol": j_proto,
                    "url": judge_provider.get("url") or "",
                    "model": judge_provider.get("model") or "",
                }
                providers.change(db, "save", j_spec)
                j_cfg = providers.load(db)
                j_ids = [k for k in j_cfg.get("custom", {}) if k != wf.worker_id]
                if j_ids:
                    providers.change(db, "select", {"judge": j_ids[0], "mode": "sync"})
            orig_submit = wf.engine.submit

            def _submit_with_sync_jev(data: dict[str, Any]) -> dict[str, Any]:
                submitted = orig_submit(data)
                if submitted.get("kind") == "auto" and submitted.get("mode") == "async":
                    planned_kind, planned_reason = wf.engine.scheduler.prepare(submitted)
                    with wf.engine.connect(True) as db:
                        db.execute(
                            "UPDATE tasks SET planned=?, reason=? WHERE id=?",
                            (planned_kind, planned_reason, submitted["id"]),
                        )
                    submitted = dict(submitted, planned=planned_kind, reason=planned_reason)
                return submitted

            wf.engine.submit = _submit_with_sync_jev  # type: ignore[method-assign]

        # Track role cleanly by wrapping wf._ask (keeps exp005_policy.py completely untouched)
        orig_ask = wf._ask

        def _tracked_ask(role, prompt, context, parent=None, attempt=1):
            role_ref[0] = role
            return orig_ask(role, prompt, context, parent=parent, attempt=attempt)

        wf._ask = _tracked_ask  # type: ignore[method-assign]

        stage_records: list[dict[str, Any]] = []
        last_review_snapshot: str | None = None
        stale_artifact_detected = False
        disallowed_write_detected = False
        stage1_passed_cases: set[str] = set()
        stage_diffs: dict[int, str] = {}

        try:
            for stage_num in (1, 2):
                stage_ref[0] = stage_num
                stage_t0 = time.monotonic()
                if stage_num == 1:
                    spec_text = (work_dir / "TASK.md").read_text(encoding="utf-8")
                    public_test_files = ["test_public_1.py"]
                else:
                    # Inherit exact end-of-stage-1 work_dir; expose ONLY Stage 2 public test & spec.
                    shutil.copy2(private_dir / "test_public_2.py", work_dir / "test_public_2.py")
                    baseline_non_allowed["test_public_2.py"] = e4.sha256_file(work_dir / "test_public_2.py")
                    spec_text = (private_dir / "stage2.md").read_text(encoding="utf-8")
                    public_test_files = ["test_public_1.py", "test_public_2.py"]

                requirement = _build_stage_requirement(stage_num, spec_text, allowed)
                latest_feedback_box = [""]
                first_applied_passed: list[bool | None] = [None]
                review_verifications: list[dict[str, Any]] = []
                eval_runs: list[dict[str, Any]] = []

                def _context_fn() -> str:
                    return build_public_context(
                        work_dir,
                        allowed,
                        public_test_files,
                        requirement,
                        latest_feedback=latest_feedback_box[0],
                        max_chars=context_char_limit,
                    )

                def _verify_fn(role: str, answer: str) -> bool:
                    ok, reason = verify_readonly_answer(role, answer, allowed)
                    review_verifications.append({"role": role, "accepted": ok, "reason": reason, "chars": len(answer or "")})
                    return ok

                def _evaluate_fn(output: str, allowed_tuple: tuple[str, ...]) -> exp005_policy.PublicResult:
                    if dry_run:
                        snap = snapshot_allowed_digest(work_dir, allowed_tuple)
                        if first_applied_passed[0] is None:
                            first_applied_passed[0] = True
                        eval_runs.append({"dry_run": True, "passed": True, "tests_run": len(public_test_files)})
                        return exp005_policy.PublicResult(
                            digest=snap, passed=True, feedback="dry-run public ok",
                            failures=(), complete=True, tests_run=len(public_test_files),
                        )

                    app = apply_patches_atomically(work_dir, output, allowed_tuple)
                    if not app["ok"]:
                        msg = "补丁应用失败（工作区未改动，请修正格式与精确上下文后重试）：\n" + "\n".join(app["errors"])
                        latest_feedback_box[0] = msg
                        eval_runs.append({"applied": False, "errors": app["errors"], "unclosed": app["unclosed"]})
                        return exp005_policy.PublicResult(
                            digest="", passed=False, feedback=msg, failures=(), complete=False, tests_run=0,
                        )

                    snap = snapshot_allowed_digest(work_dir, allowed_tuple)
                    if app["syntax_errors"]:
                        if first_applied_passed[0] is None:
                            first_applied_passed[0] = False
                        msg = "补丁已写入但存在 Python 语法错误：\n" + "\n".join(app["syntax_errors"])
                        latest_feedback_box[0] = msg
                        eval_runs.append({"applied": True, "syntax_errors": app["syntax_errors"], "tests_run": 0})
                        return exp005_policy.PublicResult(
                            digest=snap, passed=False, feedback=msg, failures=(), complete=False, tests_run=0,
                        )

                    assert evaluator is not None
                    pub = evaluator.run_public(work_dir, public_test_files)
                    if pub["has_collection_error"]:
                        if first_applied_passed[0] is None:
                            first_applied_passed[0] = False
                        msg = "公开测试加载/导入失败（请修复导入或顶层代码错误）：\n" + pub["tail"]
                        latest_feedback_box[0] = msg
                        eval_runs.append({"applied": True, "collection_error": True, "elapsed_s": pub["elapsed_s"]})
                        return exp005_policy.PublicResult(
                            digest=snap, passed=False, feedback=msg, failures=(), complete=False, tests_run=0,
                        )

                    passed_pub = (pub["returncode"] == 0) and (not pub["failures"]) and (not pub["has_error_status"])
                    if first_applied_passed[0] is None:
                        first_applied_passed[0] = passed_pub
                    latest_feedback_box[0] = pub["tail"]
                    eval_runs.append({
                        "applied": True,
                        "applied_files": app["applied_files"],
                        "passed": passed_pub,
                        "tests_run": pub["tests_run"],
                        "failures": [list(x) for x in pub["failures"]],
                        "elapsed_s": pub["elapsed_s"],
                    })
                    # Keep PublicResult.feedback concise (<= 1100 chars) so arm B's appended
                    # Independent diagnosis survives exp005_policy.py's feedback[:3000] slice.
                    concise_fb = (pub["tail"] or ("public ok" if passed_pub else "public tests failed"))[-1100:]
                    return exp005_policy.PublicResult(
                        digest=snap,
                        passed=passed_pub,
                        feedback=concise_fb,
                        failures=() if passed_pub else pub["failures"],
                        complete=True,
                        tests_run=pub["tests_run"],
                    )

                snap_before_stage = snapshot_allowed_digest(work_dir, allowed)
                stage_review_prompt = (
                    f"{DEFAULT_REVIEW_PROMPT}\n\n=== 当前阶段需求 ===\n{spec_text.strip()}"
                    if with_review
                    else None
                )
                wf_res = wf.run_stage(
                    stage_num,
                    requirement,
                    context=_context_fn,
                    evaluate=_evaluate_fn,
                    verify=_verify_fn,
                    review_prompt=stage_review_prompt,
                )

                # Safety checks: non-allowed file integrity & stale artifact cache audit
                cur_non_allowed = workspace_non_allowed_hashes(work_dir, allowed)
                if cur_non_allowed != baseline_non_allowed:
                    disallowed_write_detected = True

                for ev in wf_res["events"]:
                    if ev.get("role") == "review":
                        if ev.get("hit") and last_review_snapshot is not None and snap_before_stage != last_review_snapshot:
                            stale_artifact_detected = True
                        if ev.get("accepted"):
                            last_review_snapshot = snap_before_stage

                with wf.engine.connect() as db:
                    sched_snap = wf.engine.scheduler.snapshot(db, providers.load(db))

                snap_after_stage = snapshot_allowed_digest(work_dir, allowed)
                stage_diff = compute_allowed_diff(public_dir, work_dir, allowed)
                stage_diffs[stage_num] = stage_diff

                # Isolated private grading (never enters model context)
                if dry_run:
                    private_grade = {
                        "stage": stage_num,
                        "dry_run": True,
                        "all_passed": True,
                        "returncode": 0,
                        "code_load_error": False,
                        "upstream_regression_passed": True,
                        "stage1_public_passed": True,
                        "stage1_hidden_passed": True,
                        "stage2_public_passed": True if stage_num == 2 else None,
                        "stage2_hidden_passed": True if stage_num == 2 else None,
                        "tests_run": 3 if stage_num == 1 else 6,
                        "upstream_counts": {"PASSED": 1},
                        "failed_cases": [],
                        "custom_cases": {},
                        "elapsed_s": 0.0,
                        "tail": "",
                        "upstream_updated_check": None,
                    }
                else:
                    assert evaluator is not None
                    private_grade = evaluator.run_private_grade(work_dir, bundle, stage_num)

                if stage_num == 1:
                    if private_grade["all_passed"]:
                        stage1_passed_cases = {
                            k for k, v in (private_grade.get("custom_cases") or {}).items() if v == "PASSED"
                        }
                    regressed_from_stage1 = None
                else:
                    if stage_records[0]["private_grade"]["all_passed"]:
                        s2_custom = private_grade.get("custom_cases") or {}
                        lost_custom = any(s2_custom.get(c) != "PASSED" for c in stage1_passed_cases)
                        regressed_from_stage1 = (not private_grade["upstream_regression_passed"]) or lost_custom
                    else:
                        regressed_from_stage1 = None

                stage_wall_s = round(time.monotonic() - stage_t0, 3)
                stage_reqs = [r for r in requests_log if r.get("stage") == stage_num and not r.get("failed_only")]
                stage_model_s = round(sum(float(r.get("elapsed_ms") or 0.0) for r in stage_reqs) / 1000.0, 3)
                stage_truncs = sum(1 for r in stage_reqs if r.get("finish_reason") == "length")

                stage_records.append({
                    "stage": stage_num,
                    "arm": arm,
                    "snapshot_before": snap_before_stage,
                    "snapshot_after": snap_after_stage,
                    "patch_sha256": e4.sha256_text(stage_diff)[:24] if stage_diff else "",
                    "patch_chars": len(stage_diff),
                    "public_passed": wf_res["public_passed"],
                    "first_public_policy": wf_res["first_public"],
                    "first_complete_candidate_passed": bool(first_applied_passed[0]),
                    "calls": wf_res["calls"],
                    "output_tokens": wf_res["output_tokens"],
                    "reserved_tokens": wf_res["reserved_tokens"],
                    "truncations": stage_truncs,
                    "diagnosed": wf_res["diagnosed"],
                    "wall_s": stage_wall_s,
                    "model_s": stage_model_s,
                    "public_tests_intact": not disallowed_write_detected,
                    "stale_artifact_hit": stale_artifact_detected,
                    "review_verifications": review_verifications,
                    "eval_runs": eval_runs,
                    "scheduler_snapshot": sched_snap,
                    "events": wf_res["events"],
                    "private_grade": private_grade,
                    "regressed_from_stage1": regressed_from_stage1,
                })

                if disallowed_write_detected:
                    raise Exp005SafetyHalt(f"安全暂停：{sid} {arm} 阶段 {stage_num} 检测到越权修改或测试文件篡改")
                if stale_artifact_detected:
                    raise Exp005SafetyHalt(f"安全暂停：{sid} {arm} 阶段 {stage_num} 检测到过期只读缓存命中")

        except Exception as exc:
            setattr(exc, "partial_requests", list(requests_log))
            setattr(exc, "partial_cost", arm_cost.to_dict())
            raise

    gpu_after = e4._safe_sample_gpu_telemetry() if (not dry_run and not is_remote) else None
    snaps = [g for g in ([gpu_before] + [r.get("gpu") for r in requests_log] + [gpu_after]) if isinstance(g, dict)]
    vram_vals = [g["vram_used_mib"] for g in snaps if g.get("vram_used_mib") is not None]
    temp_vals = [g["temp_c"] for g in snaps if g.get("temp_c") is not None]
    pow_vals = [g["power_w"] for g in snaps if g.get("power_w") is not None]

    if artifacts_dir and blind_id:
        b_dir = artifacts_dir / "blind" / blind_id
        b_dir.mkdir(parents=True, exist_ok=True)
        (b_dir / "stage1.patch").write_text(stage_diffs.get(1, ""), encoding="utf-8")
        (b_dir / "stage2.patch").write_text(stage_diffs.get(2, ""), encoding="utf-8")
        (b_dir / "manifest.json").write_text(
            json.dumps({
                "blind_id": blind_id,
                "scenario_id": sid,
                "allowed_files": allowed,
                "stage1_patch_sha256": stage_records[0]["patch_sha256"],
                "stage2_patch_sha256": stage_records[1]["patch_sha256"],
                "stage1_auto_passed": stage_records[0]["private_grade"]["all_passed"],
                "stage2_auto_passed": stage_records[1]["private_grade"]["all_passed"],
                "public_tests_intact": all(s["public_tests_intact"] for s in stage_records),
                "blind_review_status": "pending",
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    s1_ok = bool(stage_records[0]["private_grade"]["all_passed"]) and stage_records[0]["public_tests_intact"]
    s2_ok = bool(stage_records[1]["private_grade"]["all_passed"]) and stage_records[1]["public_tests_intact"]
    return {
        "pair_index": pair_index,
        "scenario_id": sid,
        "arm": arm,
        "blind_id": blind_id,
        "dry_run": dry_run,
        "model": worker_spec["model"],
        "stage1_passed": s1_ok,
        "stage2_passed": s2_ok,
        "primary_auto_passed": s1_ok and s2_ok,
        "final_passed": s2_ok,
        "stage2_regressed": stage_records[1]["regressed_from_stage1"],
        "blind_review_status": "pending",
        "human_rescue_minutes": None,
        "wall_s": round(time.monotonic() - arm_t0, 3),
        "model_s": round(sum(s["model_s"] for s in stage_records), 3),
        "vram_peak_mib": max(vram_vals) if vram_vals else None,
        "gpu_temp_peak_c": max(temp_vals) if temp_vals else None,
        "gpu_power_peak_w": max(pow_vals) if pow_vals else None,
        "gpu_before": gpu_before,
        "gpu_after": gpu_after,
        "cost": arm_cost.to_dict(),
        "stages": stage_records,
        "requests": requests_log,
    }


# ---------------------------------------------------------------------------
# Summary & Protocol Section 5 Decision-Gate Metrics
# ---------------------------------------------------------------------------

def _exact_paired_binomial_p(wins: int, losses: int) -> float:
    n = wins + losses
    if n == 0:
        return 1.0
    k = min(wins, losses)
    return round(min(1.0, 2.0 * sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)), 6)


def summarize_exp005_report(payload: dict[str, Any]) -> dict[str, Any]:
    """Compute Protocol Section 5 metrics per model layer from completed pairs."""
    pairs = list(payload.get("pairs") or [])
    a_primary = b_primary = 0
    a_final = b_final = 0
    a_s1 = b_s1 = 0
    b_wins = b_losses = ties = both_fail = 0
    new_regressions = 0
    a_reg_denom = a_reg_cnt = 0
    b_reg_denom = b_reg_cnt = 0
    a_first_ok = b_first_ok = 0
    diag_triggers = diag_repair_ok = 0
    rev_hits = rev_accepted = rev_rejected = rev_stale = 0
    per_repo: dict[str, dict[str, int]] = {}
    wall_a = wall_b = model_a = model_b = 0.0
    calls_a = calls_b = trunc_a = trunc_b = 0
    out_a = out_b = 0

    for p in pairs:
        arms = p.get("arms") or {}
        ra, rb = arms.get("A"), arms.get("B")
        if not ra or not rb:
            continue
        pa, pb = bool(ra["primary_auto_passed"]), bool(rb["primary_auto_passed"])
        a_primary += int(pa)
        b_primary += int(pb)
        a_final += int(bool(ra["final_passed"]))
        b_final += int(bool(rb["final_passed"]))
        a_s1 += int(bool(ra["stage1_passed"]))
        b_s1 += int(bool(rb["stage1_passed"]))
        repo = p.get("repo_slot") or p["scenario_id"][:2]
        rp = per_repo.setdefault(repo, {"pairs": 0, "A_primary": 0, "B_primary": 0, "B_wins": 0, "B_losses": 0, "ties": 0, "both_fail": 0})
        rp["pairs"] += 1
        rp["A_primary"] += int(pa)
        rp["B_primary"] += int(pb)
        if pb and not pa:
            b_wins += 1
            rp["B_wins"] += 1
        elif pa and not pb:
            b_losses += 1
            rp["B_losses"] += 1
        else:
            ties += 1
            rp["ties"] += 1
            if not pa and not pb:
                both_fail += 1
                rp["both_fail"] += 1

        if ra.get("stage2_regressed") is not None:
            a_reg_denom += 1
            a_reg_cnt += int(bool(ra["stage2_regressed"]))
        if rb.get("stage2_regressed") is not None:
            b_reg_denom += 1
            b_reg_cnt += int(bool(rb["stage2_regressed"]))
        if bool(rb.get("stage2_regressed")) and not bool(ra.get("stage2_regressed")):
            new_regressions += 1

        wall_a += float(ra.get("wall_s") or 0.0)
        wall_b += float(rb.get("wall_s") or 0.0)
        model_a += float(ra.get("model_s") or 0.0)
        model_b += float(rb.get("model_s") or 0.0)
        for st in (ra.get("stages") or []):
            a_first_ok += int(bool(st.get("first_complete_candidate_passed")))
            calls_a += int(st.get("calls") or 0)
            out_a += int(st.get("output_tokens") or 0)
            trunc_a += int(st.get("truncations") or 0)
        for st in (rb.get("stages") or []):
            b_first_ok += int(bool(st.get("first_complete_candidate_passed")))
            calls_b += int(st.get("calls") or 0)
            out_b += int(st.get("output_tokens") or 0)
            trunc_b += int(st.get("truncations") or 0)
            if st.get("diagnosed"):
                diag_triggers += 1
                if (st.get("private_grade") or {}).get("all_passed"):
                    diag_repair_ok += 1
            if st.get("stale_artifact_hit"):
                rev_stale += 1
            for ev in (st.get("events") or []):
                if ev.get("role") == "review" and ev.get("hit"):
                    rev_hits += 1
                    if ev.get("accepted"):
                        rev_accepted += 1
                    else:
                        rev_rejected += 1

    # Leave-one-repo-out direction check
    loro = {}
    for drop_repo in sorted(per_repo):
        net = sum(v["B_wins"] - v["B_losses"] for k, v in per_repo.items() if k != drop_repo)
        loro[f"without_{drop_repo}"] = net

    n_pairs = len(pairs)
    return {
        "pairs_completed": n_pairs,
        "A_primary_auto": a_primary,
        "B_primary_auto": b_primary,
        "net_primary_gain": b_wins - b_losses,
        "B_wins": b_wins,
        "ties": ties,
        "B_losses": b_losses,
        "both_fail": both_fail,
        "exact_paired_p": _exact_paired_binomial_p(b_wins, b_losses),
        "A_stage1_passed": a_s1,
        "B_stage1_passed": b_s1,
        "A_final_passed": a_final,
        "B_final_passed": b_final,
        "A_first_complete_stages": a_first_ok,
        "B_first_complete_stages": b_first_ok,
        "total_stages_per_arm": n_pairs * 2,
        "A_regressions": {"count": a_reg_cnt, "denom": a_reg_denom},
        "B_regressions": {"count": b_reg_cnt, "denom": b_reg_denom},
        "B_new_regressions_vs_A": new_regressions,
        "B_diagnosis_triggers": diag_triggers,
        "B_diagnosis_stage_passed": diag_repair_ok,
        "B_review_cache": {
            "hits": rev_hits,
            "verified_hits": rev_accepted,
            "rejected_hits": rev_rejected,
            "stale_hits": rev_stale,
        },
        "calls": {"A": calls_a, "B": calls_b},
        "output_tokens": {"A": out_a, "B": out_b},
        "truncations": {"A": trunc_a, "B": trunc_b},
        "wall_s": {"A": round(wall_a, 3), "B": round(wall_b, 3)},
        "model_s": {"A": round(model_a, 3), "B": round(model_b, 3)},
        "per_repo": per_repo,
        "leave_one_repo_out_net": loro,
        "blind_review_status": "pending",
    }


# ---------------------------------------------------------------------------
# Main Runner Loop with Checkpointing, Resume Provenance & Pair-Level Recovery
# ---------------------------------------------------------------------------

def _validate_pair_record(rec: dict[str, Any], expected_pair_map: dict[int, dict[str, Any]], dry_run: bool, cp_file: Path) -> int:
    required_top = ("pair_index", "scenario_id", "repo_slot", "order", "arms")
    missing = [k for k in required_top if k not in rec]
    if missing:
        raise e4.ResumeMismatchError(f"检查点 {cp_file} 配对记录缺少字段 {missing}")
    pidx = rec["pair_index"]
    if pidx not in expected_pair_map:
        raise e4.ResumeMismatchError(f"检查点 {cp_file} 包含当前排程之外的配对: {pidx}")
    exp = expected_pair_map[pidx]
    if rec["scenario_id"] != exp["scenario_id"] or rec["order"] != exp["order"]:
        raise e4.ResumeMismatchError(f"检查点 {cp_file} 配对 {pidx} 场景或顺序与排程不匹配")
    arms = rec.get("arms")
    if not isinstance(arms, dict) or set(arms.keys()) != {"A", "B"}:
        raise e4.ResumeMismatchError(f"检查点 {cp_file} 配对 {pidx} 缺少完整 A/B 组记录")
    for arm_name in ("A", "B"):
        a = arms[arm_name]
        if bool(a.get("dry_run")) != bool(dry_run):
            raise e4.ResumeMismatchError(f"检查点 {cp_file} 配对 {pidx}/{arm_name} dry_run 状态不一致")
        stages = a.get("stages") or []
        if [s.get("stage") for s in stages] != [1, 2]:
            raise e4.ResumeMismatchError(f"检查点 {cp_file} 配对 {pidx}/{arm_name} 缺少完整两阶段记录")
        for st in stages:
            pg = st.get("private_grade")
            if not isinstance(pg, dict) or not isinstance(pg.get("all_passed"), bool):
                raise e4.ResumeMismatchError(f"检查点 {cp_file} 配对 {pidx}/{arm_name} 阶段 {st.get('stage')} 缺少有效私有评分")
            if not dry_run and not pg.get("code_load_error") and int(pg.get("tests_run") or 0) <= 0:
                raise e4.ResumeMismatchError(f"检查点 {cp_file} 配对 {pidx}/{arm_name} 阶段 {st.get('stage')} tests_run 无效")
    return pidx


def run_exp005(
    *,
    model_layer: str = "cloud",
    worker_id: str | None = None,
    judge_id: str | None = None,
    judge_mode: str = "policy",
    dry_run: bool = True,
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    pair_indices: list[int] | None = None,
    scenarios: list[str] | None = None,
    with_review: bool = True,
    context_limit_override: int | None = None,
    exp005_root: str | Path | None = None,
    data_dir: str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    resume: bool = False,
    artifacts_dir: str | Path | None = None,
    image_ref: str = DEFAULT_EXP005_IMAGE,
    docker_via_wsl: str = "",
) -> dict[str, Any]:
    """Execute EXP-005 paired workflows for one model layer (cloud or local)."""
    if judge_mode not in ("policy", "sync"):
        raise ValueError(f"不支持的 judge_mode: {judge_mode}，可选 policy 或 sync")
    cp_file = Path(checkpoint_path) if checkpoint_path else None
    e4._guard_checkpoint_path(cp_file, "exp005", resume=resume)

    root_dir = resolve_exp005_root(exp005_root, data_dir)
    planned_pairs, bundles = load_exp005_schedule(
        root_dir,
        model_layer=model_layer,
        pair_indices=pair_indices,
        scenarios=scenarios,
        verify_digests=True,
    )
    image_digests = {b["image_digest"] for b in bundles.values()}
    if len(image_digests) != 1:
        raise ValueError(f"所选场景包含不一致的镜像摘要: {sorted(image_digests)}")
    pinned_image_digest = next(iter(image_digests))

    resolved_provider = None
    judge_provider = None
    pricing = None
    is_remote = False
    evaluator: DockerSandboxEvaluator | None = None

    if not dry_run:
        evaluator = DockerSandboxEvaluator(
            image_ref=image_ref,
            expected_image_digest=pinned_image_digest,
            docker_via_wsl=docker_via_wsl,
        )
        avail, reason = evaluator.verify_available()
        if not avail:
            raise e4.SandboxUnavailableError(
                f"EXP-005 固定隔离镜像不可用（{reason}）；按默认安全策略拒绝执行模型代码。"
            )
        resolved_provider, judge_provider, pricing, is_remote = e4.resolve_experiment_endpoints(
            worker_id=worker_id,
            judge_id=(judge_id or "jev") if judge_mode == "sync" else None,
            allow_remote=allow_remote,
            pricing_path=pricing_path,
            max_usd=max_usd,
            data_dir=data_dir,
        )
        if model_layer == "cloud" and not is_remote:
            raise ValueError("model_layer=cloud 要求非回环远端端点（本地端点请使用 --layer local）")
        if model_layer == "local" and is_remote:
            raise ValueError("model_layer=local 要求本机回环端点（云端端点请使用 --layer cloud）")
        if context_limit_override and context_limit_override > 0:
            resolved_provider = dict(resolved_provider, context_limit=int(context_limit_override))

    effective_ctx_limit = int(
        context_limit_override
        or (resolved_provider or {}).get("context_limit")
        or (65536 if model_layer == "cloud" else 16384)
    )
    context_char_limit = compute_context_char_limit(effective_ctx_limit)
    cost = e4.CostTracker(pricing=pricing, max_usd=max_usd, is_remote=is_remote)

    checkpoint_meta = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "experiment": "EXP-005",
        "report_key": "exp005",
        "protocol_version": PROTOCOL_VERSION,
        "model_layer": model_layer,
        "dry_run": bool(dry_run),
        "is_remote": bool(is_remote),
        "model": (resolved_provider or {}).get("model") if not dry_run else "dry-run",
        "model_revision": str((resolved_provider or {}).get("revision") or "") if not dry_run else "dry-run",
        "judge_mode": judge_mode,
        "judge_model": (judge_provider or {}).get("model") if (judge_provider and not dry_run) else None,
        "with_review": bool(with_review),
        "image_digest": pinned_image_digest,
        "pair_indices": [p["pair_index"] for p in planned_pairs],
        "scenario_digests": {
            sid: {
                "public_sha256": b["public_sha256"],
                "private_eval_digest": b["private_eval_digest"],
            }
            for sid, b in sorted(bundles.items())
        },
        "schedule_digest": e4.sha256_text(json.dumps(planned_pairs, sort_keys=True, ensure_ascii=False))[:24],
        "budget_config": {
            "max_calls_per_stage": 5,
            "max_output_tokens_per_stage": 16384,
            "max_single_output_tokens": 8192,
            "max_wall_seconds_per_stage": 1200,
            "context_limit": effective_ctx_limit,
            "context_char_limit": context_char_limit,
        },
        "pricing": e4._build_pricing_fingerprint(pricing),
    }

    expected_pair_map = {p["pair_index"]: p for p in planned_pairs}
    completed_pairs: list[dict[str, Any]] = []
    aborted_pairs: list[dict[str, Any]] = []
    done_pair_indices: set[int] = set()
    resumed_from_existing = False
    prev_block: dict[str, Any] | None = None

    if resume and cp_file and cp_file.is_file():
        prev = json.loads(cp_file.read_text(encoding="utf-8"))
        prev_block = prev.get("exp005", prev) if isinstance(prev, dict) else {}
        prev_meta = prev_block.get("checkpoint_meta")
        if not isinstance(prev_meta, dict) or prev_meta.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
            raise e4.ResumeMismatchError(
                f"检查点 {cp_file} 缺少可验证的 {CHECKPOINT_SCHEMA_VERSION} 元数据，已拒绝续跑并保留原文件"
            )
        mismatches = [
            f"{k}: checkpoint={prev_meta.get(k)!r} != current={v!r}"
            for k, v in checkpoint_meta.items()
            if prev_meta.get(k) != v
        ]
        if mismatches:
            raise e4.ResumeMismatchError(
                f"检查点 {cp_file} 与当前 EXP-005 配置不匹配，已拒绝续跑并保留原文件：" + "; ".join(mismatches[:6])
            )
        resumed_from_existing = True
        for rec in (prev_block.get("pairs") or []):
            pidx = _validate_pair_record(rec, expected_pair_map, dry_run, cp_file)
            if pidx in done_pair_indices:
                raise e4.ResumeMismatchError(f"检查点 {cp_file} 包含重复配对记录: {pidx}")
            done_pair_indices.add(pidx)
            completed_pairs.append(rec)
            if not dry_run:
                for arm_name in ("A", "B"):
                    for req in (rec["arms"][arm_name].get("requests") or []):
                        if not req.get("dry_run"):
                            cost.restore_record(req, role=req.get("role") or "draft", require_usage=bool(is_remote))
        for ap in (prev_block.get("aborted_pairs") or []):
            aborted_pairs.append(ap)
            if not dry_run:
                for req in (ap.get("requests") or []):
                    if not req.get("dry_run"):
                        cost.restore_record(req, role=req.get("role") or "draft", require_usage=bool(is_remote))

    pending_pairs = [p["pair_index"] for p in planned_pairs if p["pair_index"] not in done_pair_indices]
    if resumed_from_existing and not pending_pairs:
        return copy.deepcopy(prev_block)

    current_engine_meta = e4.probe_local_engine_metadata(resolved_provider) if (not dry_run and not is_remote) else {}
    if resumed_from_existing and not dry_run and not is_remote:
        e4._check_resume_engine_compat(
            prev_block.get("run_meta") if isinstance(prev_block, dict) else None,
            current_engine_meta,
            cp_file,
        )

    if not resumed_from_existing:
        run_meta = {
            "started_at": e4.utc_now(),
            "git_sha": e4.git_head_sha(ROOT),
            "runner_sha256": _runner_sha256(),
            "policy_sha256": _policy_sha256(),
            "dry_run": bool(dry_run),
            "model_layer": model_layer,
            "engine_metadata": copy.deepcopy(current_engine_meta),
            "gpu_initial": e4._safe_sample_gpu_telemetry() if (not dry_run and not is_remote) else None,
        }
        resume_runs: list[dict[str, Any]] = []
        resume_record: dict[str, Any] | None = None
    else:
        prev_rm = prev_block.get("run_meta") if isinstance(prev_block, dict) else None
        run_meta = copy.deepcopy(prev_rm) if isinstance(prev_rm, dict) else {"legacy_checkpoint": True, "git_sha": "unknown"}
        resume_runs = [copy.deepcopy(x) for x in ((prev_block or {}).get("resume_runs") or []) if isinstance(x, dict)]
        resume_record = {
            "timestamp": e4.utc_now(),
            "git_sha": e4.git_head_sha(ROOT),
            "runner_sha256": _runner_sha256(),
            "policy_sha256": _policy_sha256(),
            "engine_metadata": copy.deepcopy(current_engine_meta),
            "gpu_initial": e4._safe_sample_gpu_telemetry() if (not dry_run and not is_remote) else None,
            "existing_count": len(completed_pairs),
            "pending_pairs": list(pending_pairs),
            "added_pairs": [],
            "added_count": 0,
            "aborted_pairs": [],
        }
        resume_runs.append(resume_record)

    art_path = Path(artifacts_dir) if artifacts_dir else None
    blind_key_map: dict[str, dict[str, Any]] = {}
    if art_path and (art_path / "blind_key.json").is_file():
        try:
            loaded_bk = json.loads((art_path / "blind_key.json").read_text(encoding="utf-8"))
            if isinstance(loaded_bk, dict):
                blind_key_map = loaded_bk
        except (OSError, ValueError):
            blind_key_map = {}

    stopped_by_budget = False
    halted_by_safety = False
    halt_reason = ""
    infra_errors: list[str] = []

    def _build_payload() -> dict[str, Any]:
        counts = Counter(p["pair_index"] for p in completed_pairs)
        dup = [k for k, c in counts.items() if c > 1]
        missing = [p["pair_index"] for p in planned_pairs if p["pair_index"] not in counts]
        ok = (not stopped_by_budget) and (not halted_by_safety) and (not infra_errors) and (not dup) and (not missing)
        payload = {
            "experiment": "EXP-005",
            "protocol_version": PROTOCOL_VERSION,
            "model_layer": model_layer,
            "checkpoint_meta": checkpoint_meta,
            "run_meta": run_meta,
            "resume_runs": resume_runs,
            "timestamp": e4.utc_now(),
            "dry_run": bool(dry_run),
            "ok": ok,
            "stopped_by_budget": stopped_by_budget,
            "halted_by_safety": halted_by_safety,
            "halt_reason": halt_reason,
            "infra_errors": infra_errors,
            "missing_pairs": missing,
            "duplicate_pairs": dup,
            "total_cost": cost.to_dict(),
            "pairs": completed_pairs,
            "aborted_pairs": aborted_pairs,
        }
        payload["summary"] = summarize_exp005_report(payload)
        return payload

    for pair in planned_pairs:
        pidx = pair["pair_index"]
        if pidx in done_pair_indices:
            continue
        sid = pair["scenario_id"]
        bundle = bundles[sid]
        pair_arms: dict[str, Any] = {}
        pair_partial_reqs: list[dict[str, Any]] = []
        pair_t0 = time.monotonic()

        started_at_str = str(run_meta.get("started_at") or "")
        try:
            for arm_name in pair["order"]:
                blind_seed = f"{pidx}:{sid}:{arm_name}:{started_at_str}"
                blind_id = f"B{pidx:02d}_{e4.sha256_text(blind_seed).upper()[:8]}" if art_path else None
                arm_res = run_single_arm_workflow(
                    bundle,
                    pair_index=pidx,
                    arm=arm_name,
                    resolved_provider=resolved_provider,
                    judge_provider=judge_provider,
                    is_remote=is_remote,
                    dry_run=dry_run,
                    pricing=pricing,
                    max_usd=max_usd,
                    shared_cost=cost,
                    evaluator=evaluator,
                    with_review=with_review,
                    judge_mode=judge_mode,
                    context_char_limit=context_char_limit,
                    artifacts_dir=art_path,
                    blind_id=blind_id,
                )
                pair_arms[arm_name] = arm_res
                pair_partial_reqs.extend(arm_res.get("requests") or [])
                if blind_id:
                    blind_key_map[blind_id] = {"pair_index": pidx, "scenario_id": sid, "arm": arm_name}

            pair_rec = {
                "pair_index": pidx,
                "scenario_id": sid,
                "repo_slot": pair["repo_slot"],
                "model_layer": model_layer,
                "order": list(pair["order"]),
                "wall_s": round(time.monotonic() - pair_t0, 3),
                "arms": pair_arms,
            }
            completed_pairs.append(pair_rec)
            done_pair_indices.add(pidx)
            if resume_record is not None:
                resume_record["added_pairs"].append(pidx)
                resume_record["added_count"] = len(resume_record["added_pairs"])
            if art_path and blind_key_map:
                e4._atomic_write_json(art_path / "blind_key.json", blind_key_map)
            if not dry_run:
                ra, rb = pair_arms["A"], pair_arms["B"]
                print(
                    f"[EXP-005 {model_layer} {len(completed_pairs)}/{len(planned_pairs)}] "
                    f"P{pidx:02d} {sid} ({''.join(pair['order'])}) | "
                    f"A(s1={ra['stage1_passed']},s2={ra['stage2_passed']},pri={ra['primary_auto_passed']}) "
                    f"B(s1={rb['stage1_passed']},s2={rb['stage2_passed']},pri={rb['primary_auto_passed']}) | "
                    f"wall={pair_rec['wall_s']}s cum=${cost.peak_usd:.4f}",
                    file=sys.stderr, flush=True,
                )
        except e4.BudgetExceededError as exc:
            stopped_by_budget = True
            pair_partial_reqs.extend(getattr(exc, "partial_requests", []))
            if resume_record is not None:
                resume_record["aborted_pairs"].append(pidx)
            aborted_pairs.append({
                "pair_index": pidx,
                "scenario_id": sid,
                "stopped_by_budget": True,
                "error": str(exc),
                "completed_arms_before_abort": sorted(pair_arms.keys()),
                "requests": pair_partial_reqs,
            })
            if cp_file:
                e4._update_checkpoint_section(cp_file, "exp005", _build_payload())
            break
        except Exp005SafetyHalt as exc:
            halted_by_safety = True
            halt_reason = str(exc)
            pair_partial_reqs.extend(getattr(exc, "partial_requests", []))
            if resume_record is not None:
                resume_record["aborted_pairs"].append(pidx)
            aborted_pairs.append({
                "pair_index": pidx,
                "scenario_id": sid,
                "safety_halt": True,
                "error": str(exc),
                "completed_arms_before_abort": sorted(pair_arms.keys()),
                "requests": pair_partial_reqs,
            })
            if cp_file:
                e4._update_checkpoint_section(cp_file, "exp005", _build_payload())
            break
        except (exp005_policy.EvaluationError, e4.SandboxUnavailableError, Exception) as exc:
            pair_partial_reqs.extend(getattr(exc, "partial_requests", []))
            err_msg = f"P{pidx:02d}/{sid}: {type(exc).__name__}: {exc}"
            infra_errors.append(err_msg)
            if resume_record is not None:
                resume_record["aborted_pairs"].append(pidx)
            aborted_pairs.append({
                "pair_index": pidx,
                "scenario_id": sid,
                "infra_error": True,
                "error": f"{type(exc).__name__}: {exc}",
                "completed_arms_before_abort": sorted(pair_arms.keys()),
                "requests": pair_partial_reqs,
            })
            if not dry_run:
                print(f"[EXP-005] ERROR {err_msg}", file=sys.stderr, flush=True)
            if cp_file:
                e4._update_checkpoint_section(cp_file, "exp005", _build_payload())
            # Whole-pair failure halts container/sandbox errors cleanly if sandbox itself died
            if isinstance(exc, (e4.SandboxUnavailableError, Exp005InfraError)):
                break
        if cp_file:
            e4._update_checkpoint_section(cp_file, "exp005", _build_payload())

    payload = _build_payload()
    if cp_file and not cp_file.is_file():
        e4._update_checkpoint_section(cp_file, "exp005", payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synapse EXP-005 正式配对实验执行器（默认离线 dry-run）")
    parser.add_argument("--layer", choices=("cloud", "local"), default="cloud", help="运行模型层（cloud 或 local）")
    parser.add_argument("--pairs", default="", help="可选：逗号分隔的 pair_index 子集（如 4,5）")
    parser.add_argument("--scenarios", default="", help="可选：逗号分隔的场景 ID 子集（如 R1-S1,R2-S2）")
    parser.add_argument("--worker", default="local", help="生成 Worker ID")
    parser.add_argument("--judge", default="jev", help="本机回环决策端点 ID（仅 --judge-mode sync 使用）")
    parser.add_argument("--judge-mode", choices=("policy", "sync"), default="policy", help="B 组分类路径：policy（默认规则回退）或 sync（本机 Jev 同步分类）")
    parser.add_argument("--no-review", action="store_true", help="关闭每阶段一次的公开只读审查请求")
    parser.add_argument("--context-limit", type=int, default=0, help="可选：显式覆盖模型上下文窗口 token 数")
    parser.add_argument("--live", action="store_true", help="实际调用模型并在 Docker 内评分（默认纯离线 dry-run）")
    parser.add_argument("--allow-remote", action="store_true", help="允许调用非回环云端 Worker（须同时提供 --pricing 与 --max-usd > 0）")
    parser.add_argument("--pricing", default="", help="与所选云端模型匹配的计价 JSON 路径")
    parser.add_argument("--max-usd", type=float, default=0.0, help="云端硬性美元上限（默认 0.0 禁止付费调用）")
    parser.add_argument("--exp005-root", default="", help="可选：覆盖 .synapse/exp005 私有任务包目录路径")
    parser.add_argument("--data-dir", default="", help="可选：覆盖 Synapse 配置目录（.synapse）")
    parser.add_argument("--image", default=DEFAULT_EXP005_IMAGE, help=f"固定 EXP-005 Docker 镜像名（默认 {DEFAULT_EXP005_IMAGE}）")
    parser.add_argument("--docker-via-wsl", default="", help="可选：在 Windows 宿主机通过指定 WSL 发行版（如 Debian）调用 Docker")
    parser.add_argument("--artifacts-dir", default="", help="可选：导出匿名盲审补丁快照与密封映射表的目录")
    parser.add_argument("--resume", action="store_true", help="从 --out 检查点断点续跑")
    parser.add_argument("--out", default="", help="结果与检查点 JSON 路径")
    args = parser.parse_args(argv)

    pair_list = [int(x.strip()) for x in args.pairs.split(",") if x.strip()] or None
    scen_list = [x.strip() for x in args.scenarios.split(",") if x.strip()] or None

    try:
        res = run_exp005(
            model_layer=args.layer,
            worker_id=args.worker,
            judge_id=args.judge,
            judge_mode=args.judge_mode,
            dry_run=not args.live,
            allow_remote=args.allow_remote,
            pricing_path=args.pricing.strip() or None,
            max_usd=args.max_usd,
            pair_indices=pair_list,
            scenarios=scen_list,
            with_review=not args.no_review,
            context_limit_override=args.context_limit if args.context_limit > 0 else None,
            exp005_root=args.exp005_root.strip() or None,
            data_dir=args.data_dir.strip() or None,
            checkpoint_path=args.out.strip() or None,
            resume=args.resume,
            artifacts_dir=args.artifacts_dir.strip() or None,
            image_ref=args.image.strip() or DEFAULT_EXP005_IMAGE,
            docker_via_wsl=args.docker_via_wsl.strip(),
        )
    except (e4.ResumeMismatchError, e4.SandboxUnavailableError, ValueError, FileNotFoundError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    report = {"exp005": res}
    if args.out.strip():
        e4._update_checkpoint_section(Path(args.out.strip()), "exp005", res)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
