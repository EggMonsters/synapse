"""Deterministic error taxonomy, structured worker signal parser, and normalized hashing."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from synapse_core.common import parse_json_list

ERROR_TYPES: tuple[str, ...] = (
    "syntax",
    "type_error",
    "import_error",
    "assertion",
    "missing_check",
    "timeout",
    "context_overflow",
    "needs_decomposition",
    "runtime",
    "empty_output",
    "unknown",
)

_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{4,}")
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds)\b", re.IGNORECASE)
_TMP_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s\"']*\\Temp\\|/tmp/)[^\s\"']+")

_SIGNAL_LINE_RE = re.compile(
    r"^\s*(?:>\s*)?(?:\*\*)?(?:\[\s*)?(?:SIGNAL\s*[:：]\s*)?"
    r"(NEEDS_DECOMPOSITION|BLOCKED)"
    r"(?:\s*\])?(?:\*\*)?(?:\s*[:：\-—]\s*(.*))?$"
)
_SUBTASK_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s+|\d+[.)、]\s+|(?:SUBTASK|子任务)\s*\d*\s*[:：]\s*)(.+)$",
    re.IGNORECASE,
)
_REASON_LINE_RE = re.compile(r"^\s*(?:REASON|原因)\s*[:：]\s*(.+)$", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*```([a-zA-Z0-9_+-]*)")
_CODE_LANGS = frozenset({
    "python", "py", "javascript", "js", "typescript", "ts", "java", "go",
    "rust", "c", "cpp", "csharp", "cs", "sh", "bash", "powershell", "ps1", "sql",
})

_ERROR_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "empty_output",
        re.compile(
            r"模型没有返回正文|输出为空|未返回正文|empty[ _-]?output|empty[ _-]?response|no output returned|blank output",
            re.IGNORECASE,
        ),
    ),
    (
        "missing_check",
        re.compile(
            r"缺少必需内容|missing[ _-]?check|missing required|未包含必需|检查项未通过",
            re.IGNORECASE,
        ),
    ),
    (
        "timeout",
        re.compile(
            r"\bTimeoutError\b|timed?\s*out|deadline exceeded|命令超时|执行超时|决策超时|请求超时",
            re.IGNORECASE,
        ),
    ),
    (
        "context_overflow",
        re.compile(
            r"context[ _-]?(?:length|window|overflow)|maximum context|too many tokens|max_tokens|"
            r"prompt is too long|token\s*上限|上下文超限|上下文溢出|超出上下文|finish_reason\s*[=:]\s*['\"]?length",
            re.IGNORECASE,
        ),
    ),
    (
        "needs_decomposition",
        re.compile(
            r"\bNEEDS_DECOMPOSITION\b|需要拆分|建议拆分|请拆分任务|任务过大.*拆分",
            re.IGNORECASE,
        ),
    ),
    (
        "syntax",
        re.compile(
            r"\b(?:SyntaxError|IndentationError|TabError)\b|invalid syntax|unexpected EOF|语法错误|AST\s*解析失败",
            re.IGNORECASE,
        ),
    ),
    (
        "import_error",
        re.compile(
            r"\b(?:ImportError|ModuleNotFoundError)\b|No module named|cannot import name|导入错误",
            re.IGNORECASE,
        ),
    ),
    (
        "type_error",
        re.compile(
            r"\bTypeError\b|类型错误|Incompatible types|takes \d+ positional arguments?|missing \d+ required positional argument",
            re.IGNORECASE,
        ),
    ),
    (
        "assertion",
        re.compile(
            r"\bAssertionError\b|^\s*FAIL:|FAILED\s*\([^)]*failures=\d+|Assertion failed|断言失败|单元测试失败",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
    ("timeout", re.compile(r"超时")),
    (
        "runtime",
        re.compile(
            r"\b(?:RuntimeError|ValueError|KeyError|IndexError|ZeroDivisionError|AttributeError|NameError|"
            r"OSError|FileNotFoundError|PermissionError|RecursionError|MemoryError|LookupError|"
            r"ArithmeticError|UnicodeError|UnicodeDecodeError|JSONDecodeError|ConnectionError|URLError)\b|"
            r"sqlite3\.\w*Error|Traceback \(most recent call last\)|HTTP\s+[45]\d\d|运行时错误|执行异常",
            re.IGNORECASE,
        ),
    ),
)


def normalize_paths(raw: Any) -> list[str]:
    """Normalize a JSON or Python list of relative paths into sorted unique POSIX strings."""
    items = parse_json_list(raw)
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        norm = item.strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    out.sort()
    return out


def parse_worker_signal(output_text: Any) -> dict[str, Any]:
    """Detect structured worker signals (``NEEDS_DECOMPOSITION``, ``BLOCKED``) and optional subtasks."""
    result: dict[str, Any] = {
        "signal": "",
        "needs_decomposition": False,
        "blocked": False,
        "reason": "",
        "subtasks": [],
    }
    if not isinstance(output_text, str) or not output_text.strip():
        return result

    text = output_text.replace("\r\n", "\n").strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            sig = str(payload.get("signal") or "").strip().upper()
            if sig in ("NEEDS_DECOMPOSITION", "BLOCKED"):
                result["signal"] = sig
                result["needs_decomposition"] = sig == "NEEDS_DECOMPOSITION"
                result["blocked"] = sig == "BLOCKED"
                result["reason"] = str(payload.get("reason") or "").strip()
                raw_subs = payload.get("subtasks")
                if isinstance(raw_subs, list):
                    result["subtasks"] = [str(s).strip() for s in raw_subs if str(s).strip()][:20]
                return result

    in_code_fence = False
    collecting_subtasks = False
    seen_subtasks: set[str] = set()

    for line in text.splitlines():
        fence_match = _CODE_FENCE_RE.match(line)
        if fence_match:
            lang = fence_match.group(1).strip().lower()
            if not in_code_fence:
                if lang in _CODE_LANGS:
                    in_code_fence = True
            else:
                in_code_fence = False
            continue
        if in_code_fence:
            continue

        sig_match = _SIGNAL_LINE_RE.match(line)
        if sig_match:
            sig = sig_match.group(1).upper()
            reason = (sig_match.group(2) or "").strip()
            if not result["signal"]:
                result["signal"] = sig
            if sig == "NEEDS_DECOMPOSITION":
                result["needs_decomposition"] = True
                collecting_subtasks = True
            elif sig == "BLOCKED":
                result["blocked"] = True
                collecting_subtasks = False
            if reason and not result["reason"]:
                result["reason"] = reason
            continue

        if result["signal"] and not result["reason"]:
            reason_match = _REASON_LINE_RE.match(line)
            if reason_match:
                result["reason"] = reason_match.group(1).strip()
                continue

        if collecting_subtasks:
            stripped = line.strip()
            if not stripped:
                continue
            sub_match = _SUBTASK_LINE_RE.match(line)
            if sub_match:
                item = sub_match.group(1).strip()
                if item and item not in seen_subtasks and len(result["subtasks"]) < 20:
                    seen_subtasks.add(item)
                    result["subtasks"].append(item)
                continue
            if stripped.startswith("#") and result["subtasks"]:
                collecting_subtasks = False

    return result


def _classify_text_block(text: str) -> str:
    for error_type, pattern in _ERROR_RULES:
        if pattern.search(text):
            return error_type
    return "unknown"


def classify_error(error_text: Any, output_text: Any = "") -> str:
    """Classify an error into Synapse V2's deterministic Python error taxonomy."""
    err = error_text.strip() if isinstance(error_text, str) else ""
    out = output_text.strip() if isinstance(output_text, str) else ""

    if out and parse_worker_signal(out)["needs_decomposition"]:
        return "needs_decomposition"
    if err and re.search(r"\bNEEDS_DECOMPOSITION\b", err, re.IGNORECASE):
        return "needs_decomposition"
    if not err and not out:
        return "empty_output"
    if err:
        kind = _classify_text_block(err)
        if kind != "unknown":
            return kind
    if out:
        kind = _classify_text_block(out)
        if kind != "unknown":
            return kind
    return "unknown"


def hash_output(output_text: Any) -> str:
    """Compute stable SHA-256 prefix hash for normalized output text."""
    if not isinstance(output_text, str):
        return ""
    norm = output_text.replace("\r\n", "\n").strip()
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def hash_error(error_text: Any, error_type: str = "") -> str:
    """Compute stable SHA-256 prefix hash for normalized error text and type."""
    err = error_text.strip() if isinstance(error_text, str) else ""
    etype = error_type.strip() if isinstance(error_type, str) else ""
    if not err and not etype:
        return ""
    norm = err.replace("\r\n", "\n")
    norm = _ISO_TS_RE.sub("<TS>", norm)
    norm = _TMP_PATH_RE.sub("<TMP>", norm)
    norm = _HEX_ADDR_RE.sub("<HEX>", norm)
    norm = _DURATION_RE.sub("<DUR>", norm)
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    payload = f"{etype.lower()}:{norm}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
