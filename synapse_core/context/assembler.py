"""AST-based source context slicing with thread-safe SHA-256 parse cache."""

from __future__ import annotations

import ast
import hashlib
import re
import threading
from pathlib import Path
from typing import Any

from synapse_core.common import LINE_RANGE_RE as _RANGE_RE


class AstParseCache:
    """Bounded, thread-safe in-memory cache for parsed Python file skeletons and symbols."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._store: dict[tuple[str, str], dict[str, Any]] = {}

    def get_or_parse(self, path_str: str, sha256_hex: str, text: str) -> tuple[dict[str, Any], bool]:
        key = (path_str, sha256_hex)
        with self._lock:
            cached = self._store.get(key)
            if cached is not None:
                return cached, True

        parsed = _parse_python_source(text)
        with self._lock:
            if len(self._store) >= self._max_entries:
                self._store.pop(next(iter(self._store)))
            self._store[key] = parsed
        return parsed, False

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_DEFAULT_PARSE_CACHE = AstParseCache(max_entries=128)


def _parse_python_source(text: str) -> dict[str, Any]:
    lines = text.splitlines()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {"ok": False, "imports": [], "skeleton": [], "symbols": {}}

    imports: list[str] = []
    skeleton: list[str] = []
    symbols: dict[str, str] = {}

    def _slice(node: ast.AST) -> str:
        start = max(1, getattr(node, "lineno", 1))
        end = max(start, getattr(node, "end_lineno", start))
        return "\n".join(lines[start - 1 : end])

    def _sig(node: ast.AST) -> str:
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
    return {"ok": True, "imports": imports, "skeleton": skeleton, "symbols": symbols}


def clear_parse_cache() -> None:
    """Clear the process-level AST parse cache."""
    _DEFAULT_PARSE_CACHE.clear()


def _parse_spec(file_spec: str) -> tuple[str, tuple[int, int] | None]:
    """Support either ``path/to/file.py`` or ``path/to/file.py:10-80``."""
    match = _RANGE_RE.match(file_spec.strip())
    if match:
        path_part, start_s, end_s = match.group(1), match.group(2), match.group(3)
        start, end = int(start_s), int(end_s)
        if start >= 1 and end >= start:
            return path_part, (start, end)
    return file_spec.strip(), None


def assemble_files(
    file_specs: Any,
    target_functions: Any = None,
    base_dir: str | Path | None = None,
    max_chars: int = 36000,
    *,
    parse_cache: AstParseCache | None = None,
) -> tuple[str, dict[str, Any]]:
    """Assemble deterministic, SHA-256-cached context blocks from specified files."""
    if not file_specs:
        return "", {"files": [], "cache_hits": 0, "cache_misses": 0, "extracted": False}

    cache = parse_cache or _DEFAULT_PARSE_CACHE
    targets: list[str] = []
    if isinstance(target_functions, str):
        targets = [t.strip() for t in re.split(r"[,;\s]+", target_functions) if t.strip()]
    elif isinstance(target_functions, (list, tuple, set)):
        targets = [str(t).strip() for t in target_functions if str(t).strip()]

    root = Path(base_dir).resolve() if base_dir else Path.cwd().resolve()
    items: list[tuple[str, str, str]] = []
    seen: set[tuple[str, tuple[int, int] | None]] = set()
    hits = 0
    misses = 0
    extracted_any = False

    for raw_spec in file_specs:
        if not isinstance(raw_spec, str) or not raw_spec.strip():
            continue
        path_part, line_range = _parse_spec(raw_spec)
        path = Path(path_part)
        path = (root / path).resolve() if not path.is_absolute() else path.resolve()
        dedup_key = (str(path), line_range)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        raw_bytes = path.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        text = raw_bytes.decode("utf-8")
        try:
            display_name = path.relative_to(root).as_posix()
        except ValueError:
            display_name = path.name

        if line_range is not None:
            lines = text.splitlines()
            start_line, end_line = line_range
            body = "\n".join(lines[start_line - 1 : end_line]).strip()
            header = f"--- 文件: {display_name} (L{start_line}-L{end_line}) ---"
            extracted_any = True
        elif targets and path.suffix.lower() == ".py":
            parsed, was_hit = cache.get_or_parse(str(path), sha, text)
            hits += 1 if was_hit else 0
            misses += 0 if was_hit else 1
            matched = [parsed["symbols"][name] for name in targets if parsed["ok"] and name in parsed["symbols"]]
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


def compact_python_block(text: str, max_chars: int) -> str:
    """Shrink oversized context deterministically while preserving head and tail context."""
    if len(text) <= max_chars:
        return text
    if max_chars <= 80:
        return text[:max_chars]
    head = int(max_chars * 0.65)
    tail = max_chars - head - 28
    return text[:head].rstrip() + "\n... [动态窗口压缩] ...\n" + text[-max(0, tail) :].lstrip()
