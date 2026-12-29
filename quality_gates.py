"""Five-level quality gates (L1-L5), Protected Test Guard, Recovery Manager,
and Architecture-Change Invalidation Analyzer for Synapse V2.

Pure Python 3.12 stdlib + SQLite, reusing ``workspace_iso`` and ``cache_manager``
helpers without importing ``engine`` (avoiding circular dependencies).
"""

from __future__ import annotations

import ast
import difflib
import fnmatch
import json
import os
import posixpath
import re
import shlex
import shutil
import time
import warnings
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import cache_manager
import workspace_iso

GATE_LEVELS = ("L1", "L2", "L3", "L4", "L5")
TEST_GATE_LEVELS = ("L2", "L3", "L4", "L5")
GATE_LABELS = {
    "L1": "静态、语法与写权限门禁",
    "L2": "单测门禁",
    "L3": "集成门禁",
    "L4": "回归门禁",
    "L5": "验收门禁",
}
DEFAULT_PROTECTED_TESTS = ("test_*.py", "*_test.py", "tests/*")
TERMINAL_TASK_STATUSES = frozenset({"passed", "failed", "cancelled"})
INVALIDATION_REASON = "架构基线变更，需重新核对或规划"
PROTECTED_TEST_VIOLATION_MSG = "受保护验收测试禁止擅自修改"

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTX_SUFFIX_RE = re.compile(r"\s+\((?:L\d+-L\d+|AST:[^)]+)\)\s*$")
_LINE_RANGE_RE = re.compile(r"^(.*):(\d+)-(\d+)$")
_TASK_WT_RE = re.compile(r"^task-(\d+)$")

# Unittest output patterns
_UT_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+[0-9.]+s")
_UT_VERDICT_RE = re.compile(r"^(OK|FAILED)(?:\s*\(([^)]*)\))?\s*$", re.MULTILINE)
_UT_METRIC_RE = re.compile(
    r"(failures|errors|skipped|expected failures|unexpected successes)\s*=\s*(\d+)"
)
_UT_VERBOSE_LINE_RE = re.compile(
    r"\s\.\.\.\s(?:ok|FAIL|ERROR|skipped\b.*|expected failure|unexpected success)\s*$",
    re.MULTILINE,
)
_UT_VERBOSE_OK_RE = re.compile(r"\s\.\.\.\sok\s*$", re.MULTILINE)

# Pytest summary line pattern (anchored to summary lines ending with `in <sec>s`)
_PYTEST_ITEM = r"[0-9]+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|rerun)"
_PYTEST_SUMMARY_RE = re.compile(
    rf"(?:^|\n)\s*=*\s*({_PYTEST_ITEM}(?:,\s*{_PYTEST_ITEM})*)\s+in\s+[0-9.]+s(?:\s*\([^)]*\))?\s*=*(?:\r?\n|$)"
)
_PYTEST_PAIR_RE = re.compile(r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|rerun)")

# Anchored Python traceback / pytest failure classifiers (aligned with solver.py taxonomy)
_SYNTAX_ANCHORED_RE = re.compile(r"^(?:E\s+)?(?:SyntaxError|IndentationError|TabError)\b", re.MULTILINE)
_INVALID_TEST_TARGET_RE = re.compile(
    r"(?:"
    r"AttributeError:\s+module\s+['\"][^'\"]+['\"]\s+has no attribute\b"
    r"|Failed to import test module\b"
    r"|Start directory is not importable\b"
    r"|ValueError:\s+no such test method in\b"
    r"|file or directory not found\b"
    r"|ERROR:\s+not found:\s"
    r"|ERROR:\s+found no collectors for\b"
    r")",
    re.IGNORECASE,
)
_UT_LOADER_ATTR_RE = re.compile(
    r"loadTestsFromName[\s\S]*AttributeError:\s+(?:module|type object)\s+['\"][^'\"]+['\"]\s+has no attribute\b"
)
_IMPORT_ANCHORED_RE = re.compile(r"^(?:E\s+)?(?:ModuleNotFoundError|ImportError)\b", re.MULTILINE)
_TYPE_ANCHORED_RE = re.compile(r"^(?:E\s+)?(?:TypeError|AttributeError|NameError)\b", re.MULTILINE)
_ASSERT_ANCHORED_RE = re.compile(r"^(?:E\s+)?(?:AssertionError\b|assert\s+)|^FAIL:\s", re.MULTILINE)
_RUNTIME_ANCHORED_RE = re.compile(
    r"^(?:E\s+)?(?:ValueError|KeyError|IndexError|RuntimeError|ZeroDivisionError|"
    r"FileNotFoundError|PermissionError|OSError|LookupError|ArithmeticError|"
    r"RecursionError|MemoryError|UnicodeError|UnicodeDecodeError|UnicodeEncodeError|"
    r"json\.decoder\.JSONDecodeError|sqlite3\.\w+Error)\b|^ERROR:\s",
    re.MULTILINE,
)

# Preflight runner & CLI option tables
_PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py|pypy3?)(?:\.exe)?$", re.IGNORECASE)
_PYTEST_EXE_RE = re.compile(r"^(?:pytest|py\.test)(?:\.exe|\.cmd|\.bat)?$", re.IGNORECASE)
_STDLIB_TEST_BASES = frozenset({
    "object",
    "TestCase",
    "unittest.TestCase",
    "IsolatedAsyncioTestCase",
    "unittest.IsolatedAsyncioTestCase",
})
_PYTEST_OPTS_WITH_ARG = frozenset({
    "-k",
    "-m",
    "-c",
    "-o",
    "-p",
    "-W",
    "-n",
    "-r",
    "--maxfail",
    "--tb",
    "--rootdir",
    "--confcutdir",
    "--basetemp",
    "--junitxml",
    "--junit-prefix",
    "--log-level",
    "--log-format",
    "--log-date-format",
    "--log-cli-level",
    "--log-cli-format",
    "--log-cli-date-format",
    "--log-file",
    "--log-file-level",
    "--log-file-format",
    "--log-file-date-format",
    "--durations",
    "--durations-min",
    "--ignore",
    "--ignore-glob",
    "--deselect",
    "--import-mode",
    "--capture",
    "--show-capture",
    "--color",
    "--code-highlight",
    "--pastebin",
    "--assert",
    "--verbosity",
    "--cov",
    "--cov-report",
    "--cov-config",
    "--timeout",
    "--html",
    "--dist",
})


def now() -> str:
    """UTC ISO-8601 timestamp matching Synapse database conventions."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def normalize_path(raw: Any) -> str:
    """Normalize a repo-relative file path to clean POSIX form.

    Handles backslashes, leading ``./``, quoted porcelain entries, and
    ``context_assembler`` range/AST header annotations.
    """
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
        text = text[1:-1].strip()
    text = _CTX_SUFFIX_RE.sub("", text).strip()
    range_match = _LINE_RANGE_RE.match(text)
    if range_match:
        start_s, end_s = int(range_match.group(2)), int(range_match.group(3))
        if start_s >= 1 and end_s >= start_s:
            text = range_match.group(1).strip()
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text or text == ".":
        return ""
    norm = posixpath.normpath(text)
    if norm == ".":
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _normalize_path_list(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else [raw]
        except ValueError:
            items = [line for line in raw.splitlines() if line.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = [raw]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = normalize_path(item)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except ValueError:
        return []


def _fetch_dicts(db: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur = db.execute(sql, params)
    cols = [col[0] for col in (cur.description or ())]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _table_columns(db: Any, table: str) -> set[str]:
    rows = _fetch_dicts(db, f"PRAGMA table_info({table})")
    return {str(r["name"]) for r in rows if "name" in r}


def _match_glob(path_norm: str, pattern_raw: str) -> bool:
    pat = normalize_path(pattern_raw)
    if not pat or not path_norm:
        return False
    # Case-insensitive matching on Windows to prevent case-bypass attacks.
    if os.name == "nt":
        p_cmp = path_norm.lower()
        pat_cmp = pat.lower()
    else:
        p_cmp = path_norm
        pat_cmp = pat

    if fnmatch.fnmatchcase(p_cmp, pat_cmp):
        return True
    if "/" not in pat_cmp:
        base = PurePosixPath(p_cmp).name
        if fnmatch.fnmatchcase(base, pat_cmp):
            return True
    if pat_cmp.endswith("/*"):
        prefix = pat_cmp[:-2]
        if p_cmp == prefix or p_cmp.startswith(prefix + "/"):
            return True
    if pat_cmp.endswith("/**"):
        prefix = pat_cmp[:-3]
        if p_cmp == prefix or p_cmp.startswith(prefix + "/"):
            return True
    if pat_cmp.startswith("**/") and fnmatch.fnmatchcase(p_cmp, pat_cmp[3:]):
        return True
    return False


def is_protected_test(
    path: str,
    protected_tests: tuple[str, ...] | list[str] | str | None = DEFAULT_PROTECTED_TESTS,
) -> bool:
    """Return True if ``path`` matches any protected test path or glob pattern."""
    norm = normalize_path(path)
    if not norm:
        return False
    patterns = DEFAULT_PROTECTED_TESTS if protected_tests is None else protected_tests
    if isinstance(patterns, str):
        patterns = (patterns,)
    return any(_match_glob(norm, pat) for pat in patterns if pat)


def check_protected_tests(
    changed_files: list[str] | tuple[str, ...],
    protected_tests: tuple[str, ...] | list[str] | None = DEFAULT_PROTECTED_TESTS,
    allow_test_edits: list[str] | tuple[str, ...] | None = None,
    write_files: list[str] | tuple[str, ...] | None = None,
    allow_protected: bool = False,
) -> list[dict[str, str]]:
    """Verify no protected acceptance test was modified without explicit authorization."""
    actual = _normalize_path_list(changed_files)
    allowed_edits = _normalize_path_list(allow_test_edits)
    allowed_writes = set(_normalize_path_list(write_files))
    violations: list[dict[str, str]] = []
    for path in actual:
        if not is_protected_test(path, protected_tests):
            continue
        authorized_explicit = any(_match_glob(path, pat) for pat in allowed_edits)
        authorized_via_write = bool(allow_protected and path in allowed_writes)
        if not (authorized_explicit or authorized_via_write):
            violations.append({
                "type": "protected_test",
                "path": path,
                "message": f"{PROTECTED_TEST_VIOLATION_MSG}：{path}",
            })
    return violations


def check_python_syntax(cwd: str | Path, files: list[str] | tuple[str, ...]) -> list[dict[str, Any]]:
    """Parse all existing ``.py`` files via ``ast.parse`` and report exact syntax errors."""
    root = Path(cwd)
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in files:
        norm = normalize_path(raw)
        if not norm or norm in seen or not norm.lower().endswith(".py"):
            continue
        seen.add(norm)
        target = Path(norm)
        if not target.is_absolute():
            target = root / target
        if not target.is_file():
            continue
        try:
            raw_bytes = target.read_bytes()
        except OSError as exc:
            errors.append({
                "path": norm,
                "line": None,
                "offset": None,
                "message": f"读取文件失败：{exc}",
                "text": "",
            })
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                ast.parse(raw_bytes, filename=norm)
        except SyntaxError as exc:
            errors.append({
                "path": norm,
                "line": exc.lineno,
                "offset": exc.offset,
                "message": exc.msg or str(exc),
                "text": (exc.text or "").strip(),
            })
        except ValueError as exc:
            errors.append({
                "path": norm,
                "line": None,
                "offset": None,
                "message": str(exc),
                "text": "",
            })
    return errors


def check_python_warnings(cwd: str | Path, files: list[str] | tuple[str, ...]) -> list[dict[str, Any]]:
    """Compile existing ``.py`` files and capture Python 3.12+ ``SyntaxWarning`` issues."""
    root = Path(cwd)
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in files:
        norm = normalize_path(raw)
        if not norm or norm in seen or not norm.lower().endswith(".py"):
            continue
        seen.add(norm)
        target = Path(norm)
        if not target.is_absolute():
            target = root / target
        if not target.is_file():
            continue
        try:
            src = target.read_bytes()
        except OSError:
            continue
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("ignore")
            warnings.simplefilter("always", SyntaxWarning)
            try:
                compile(src, norm, "exec", dont_inherit=True)
            except (SyntaxError, ValueError):
                continue
        for item in caught:
            if not issubclass(item.category, SyntaxWarning):
                continue
            found.append({
                "path": norm,
                "line": item.lineno,
                "message": str(item.message),
                "category": item.category.__name__,
            })
    return found


def _expand_dir_entries(cwd: Path, paths: list[str]) -> list[str]:
    """Expand untracked directory entries (e.g. ``tests/`` from git porcelain) to files."""
    expanded: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        norm = normalize_path(raw)
        if not norm:
            continue
        candidate = cwd / norm
        if candidate.is_dir():
            found_any = False
            for child in sorted(candidate.rglob("*")):
                if child.is_file():
                    rel = normalize_path(child.relative_to(cwd).as_posix())
                    if rel and rel not in seen:
                        seen.add(rel)
                        expanded.append(rel)
                        found_any = True
            if not found_any and norm not in seen:
                seen.add(norm)
                expanded.append(norm)
        elif norm not in seen:
            seen.add(norm)
            expanded.append(norm)
    return expanded


def run_l1_gate(
    cwd: str | Path,
    write_files: list[str] | tuple[str, ...] | str | None = None,
    changed_files: list[str] | tuple[str, ...] | None = None,
    protected_tests: tuple[str, ...] | list[str] | None = DEFAULT_PROTECTED_TESTS,
    allow_test_edits: list[str] | tuple[str, ...] | None = None,
    allow_protected: bool = False,
    check_files: list[str] | tuple[str, ...] | None = None,
    strict_warnings: bool = False,
) -> dict[str, Any]:
    """Run L1 static, Python AST syntax, SyntaxWarning, write-contract, and Protected Test Guard gate."""
    start = time.monotonic()
    root = Path(cwd)
    allowed_writes = _normalize_path_list(write_files)
    allowed_set = set(allowed_writes)
    violations: list[dict[str, str]] = []
    is_git = False

    if changed_files is not None:
        actual_changed = _normalize_path_list(changed_files)
        if allowed_writes:
            for path in actual_changed:
                if path not in allowed_set:
                    violations.append({
                        "type": "write_contract",
                        "path": path,
                        "message": f"超出 write_files 写权限契约：{path}",
                    })
    elif root.exists() and workspace_iso.is_git_repo(root):
        is_git = True
        contract = workspace_iso.check_write_contract(root, allowed_writes)
        raw_changed = list(contract.get("changed") or ())
        actual_changed = _expand_dir_entries(root, raw_changed)
        if allowed_writes:
            # If git returned an untracked directory (e.g. "tests/") or quoted path,
            # re-check normalized expanded file paths accurately.
            needs_recheck = any(
                (p.startswith('"') and p.endswith('"'))
                or (normalize_path(p) and (root / normalize_path(p)).is_dir())
                for p in raw_changed
            )
            if needs_recheck:
                contract_violations = [p for p in actual_changed if p not in allowed_set]
            else:
                contract_violations = _normalize_path_list(contract.get("violations"))
            for path in contract_violations:
                violations.append({
                    "type": "write_contract",
                    "path": path,
                    "message": f"超出 write_files 写权限契约：{path}",
                })
    else:
        actual_changed = []

    # Protected Test Guard applies regardless of write_files unless explicitly authorized.
    violations.extend(
        check_protected_tests(
            actual_changed,
            protected_tests=protected_tests,
            allow_test_edits=allow_test_edits,
            write_files=allowed_writes,
            allow_protected=allow_protected,
        )
    )

    # Determine Python files to AST-parse and check for SyntaxWarning.
    py_candidates: list[str] = list(actual_changed)
    if check_files is not None:
        py_candidates.extend(_normalize_path_list(check_files))
    elif changed_files is None and not is_git and allowed_writes:
        py_candidates.extend(allowed_writes)
    checked_py = sorted({p for p in py_candidates if p.lower().endswith(".py")})
    syntax_errors = check_python_syntax(root, checked_py)
    syntax_warnings = check_python_warnings(root, checked_py)

    warnings_blocking = bool(strict_warnings and syntax_warnings)
    ok = (not violations) and (not syntax_errors) and (not warnings_blocking)
    elapsed_ms = round((time.monotonic() - start) * 1000)

    def _format_warnings(items: list[dict[str, Any]], limit: int = 3) -> str:
        descs = []
        for w in items[:limit]:
            loc = f"{w['path']}:{w['line']}" if w.get("line") else w["path"]
            descs.append(f"{loc} {w['message']}")
        more = f" 等共 {len(items)} 项" if len(items) > limit else ""
        return "；".join(descs) + more

    if ok:
        error_type = ""
        summary = f"L1 通过（已检 {len(actual_changed)} 个变更文件、{len(checked_py)} 个 Python 语法文件，{elapsed_ms}ms）"
        if syntax_warnings:
            summary += f"；警告（{len(syntax_warnings)} 项 SyntaxWarning）：{_format_warnings(syntax_warnings, limit=3)}"
    else:
        if syntax_errors:
            error_type = "syntax"
        elif any(v["type"] == "protected_test" for v in violations):
            error_type = "protected_test"
        elif violations:
            error_type = "permission"
        else:
            error_type = "syntax_warning"
        parts: list[str] = []
        if violations:
            parts.append("；".join(v["message"] for v in violations[:4]))
            if len(violations) > 4:
                parts.append(f"等共 {len(violations)} 项权限违规")
        if syntax_errors:
            syn_desc = []
            for err in syntax_errors[:4]:
                loc = f"{err['path']}:{err['line']}" if err.get("line") else err["path"]
                syn_desc.append(f"{loc} {err['message']}")
            parts.append("语法错误：" + "；".join(syn_desc))
        if syntax_warnings:
            warn_label = "SyntaxWarning 门禁拦截：" if warnings_blocking else "附带 SyntaxWarning："
            parts.append(warn_label + _format_warnings(syntax_warnings, limit=4))
        summary = "L1 失败：" + " | ".join(parts)

    return {
        "level": "L1",
        "ok": ok,
        "violations": violations,
        "syntax_errors": syntax_errors,
        "syntax_warnings": syntax_warnings,
        "changed_files": actual_changed,
        "checked_files": checked_py,
        "error_type": error_type,
        "summary": summary,
        "ms": elapsed_ms,
    }


def parse_test_counts(
    stdout: str,
    stderr: str = "",
    *,
    ok: bool | None = None,
    exit_code: int | None = None,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Conservatively parse unittest/pytest pass & fail counts and classify errors."""
    combined = _ANSI_RE.sub("", f"{stdout or ''}\n{stderr or ''}").replace("\r\n", "\n")
    passed_count = 0
    failed_count = 0
    runner = ""

    # 1. Try unittest summary first (use the last summary block if multiple exist).
    ut_matches = list(_UT_RAN_RE.finditer(combined))
    if ut_matches:
        last_ran = ut_matches[-1]
        total = int(last_ran.group(1))
        tail = combined[last_ran.end():]
        verdict = _UT_VERDICT_RE.search(tail)
        if verdict:
            runner = "unittest"
            status_word = verdict.group(1)
            details = verdict.group(2) or ""
            metrics: dict[str, int] = {}
            for key, val in _UT_METRIC_RE.findall(details):
                metrics[key] = int(val)
            failures = metrics.get("failures", 0)
            errors = metrics.get("errors", 0)
            skipped = metrics.get("skipped", 0)
            unexpected = metrics.get("unexpected successes", 0)
            failed_count = failures + errors + unexpected
            if status_word == "FAILED" and failed_count == 0 and total > 0:
                failed_count = 1
            if skipped > 0:
                # Python 3.12 excludes @unittest.skip from `Ran N tests` while still
                # counting self.skipTest() in it. Use exact verbose `... ok` lines when
                # present, and fall back to the conservative lower bound otherwise.
                head = combined[:last_ran.start()]
                if _UT_VERBOSE_LINE_RE.search(head):
                    verbose_ok = len(_UT_VERBOSE_OK_RE.findall(head))
                    passed_count = min(max(0, total - failed_count), verbose_ok)
                else:
                    passed_count = max(0, total - failed_count - skipped)
            else:
                passed_count = max(0, total - failed_count)
        elif total == 0:
            runner = "unittest"
            passed_count = 0
            failed_count = 0

    # 2. Otherwise try pytest summary line (strictly anchored to `in <sec>s`).
    if not runner:
        pt_matches = list(_PYTEST_SUMMARY_RE.finditer(combined))
        if pt_matches:
            runner = "pytest"
            summary_body = pt_matches[-1].group(1)
            for num_s, label in _PYTEST_PAIR_RE.findall(summary_body):
                count = int(num_s)
                if label == "passed":
                    passed_count += count
                elif label in ("failed", "error", "errors"):
                    failed_count += count

    resolved_ok = ok
    if resolved_ok is None and exit_code is not None:
        resolved_ok = (not timed_out) and exit_code == 0

    error_type = classify_gate_error(
        stdout,
        stderr,
        ok=bool(resolved_ok),
        exit_code=exit_code,
        timed_out=timed_out,
    )
    return {
        "runner": runner,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "error_type": error_type,
    }


def classify_gate_error(
    stdout: str,
    stderr: str = "",
    *,
    ok: bool = False,
    exit_code: int | None = None,
    timed_out: bool = False,
) -> str:
    """Classify test-gate failure into deterministic taxonomy aligned with ``solver.py``."""
    if timed_out:
        return "timeout"
    if ok:
        return ""
    combined = _ANSI_RE.sub("", f"{stderr or ''}\n{stdout or ''}").replace("\r\n", "\n")
    stripped = combined.strip()
    if not stripped:
        return "empty_output" if (exit_code is not None and exit_code != 0) else "unknown"

    # Anchored exception line checks first to avoid false matches inside source lines
    # (e.g. `with self.assertRaises(ValueError):` followed by `AssertionError`).
    if _SYNTAX_ANCHORED_RE.search(combined):
        return "syntax"
    if _INVALID_TEST_TARGET_RE.search(combined) or _UT_LOADER_ATTR_RE.search(combined):
        return "invalid_test_target"
    if _IMPORT_ANCHORED_RE.search(combined):
        return "import_error"
    if _TYPE_ANCHORED_RE.search(combined):
        return "type_error"
    if _ASSERT_ANCHORED_RE.search(combined):
        return "assertion"
    if _RUNTIME_ANCHORED_RE.search(combined):
        return "runtime"

    # Conservative unanchored fallbacks for non-standard runner formatting.
    if any(tok in combined for tok in ("SyntaxError:", "IndentationError:", "TabError:")):
        return "syntax"
    if any(tok in combined for tok in ("ModuleNotFoundError:", "ImportError:")):
        return "import_error"
    if any(tok in combined for tok in ("TypeError:", "AttributeError:", "NameError:")):
        return "type_error"
    if "AssertionError" in combined or re.search(r"FAILED\s*\(\s*failures=\d+\s*\)", combined):
        return "assertion"
    if "Traceback (most recent call last):" in combined or re.search(r"FAILED\s*\([^)]*errors=\d+", combined):
        return "runtime"
    return "unknown"


def _last_diagnostic_line(stdout: str, stderr: str) -> str:
    combined = _ANSI_RE.sub("", f"{stderr or ''}\n{stdout or ''}")
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    for line in reversed(lines):
        if line.startswith(("SyntaxError", "ImportError", "ModuleNotFoundError", "TypeError",
                            "AttributeError", "NameError", "AssertionError", "ValueError",
                            "RuntimeError", "FAILED", "ERROR:", "FAIL:", "E   ")):
            return line[:180]
    return lines[-1][:180] if lines else ""


def _strip_matching_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def _split_command_tokens(command: str | list[str] | tuple[str, ...]) -> list[str] | None:
    if isinstance(command, str):
        text = command.strip()
        if not text:
            return []
        try:
            raw_tokens = shlex.split(text, posix=False)
        except ValueError:
            return None
        return [_strip_matching_quotes(tok) for tok in raw_tokens]
    return [str(a) for a in command]


def _detect_test_runner(argv: list[str]) -> tuple[str, list[str]]:
    if not argv:
        return "", []
    exe = Path(argv[0].replace("\\", "/")).name.lower()
    if _PYTEST_EXE_RE.fullmatch(exe):
        return "pytest", argv[1:]
    if _PYTHON_EXE_RE.fullmatch(exe):
        idx = 1
        n = len(argv)
        while idx < n:
            tok = argv[idx]
            if tok == "-m":
                if idx + 1 < n:
                    mod = argv[idx + 1].strip()
                    if mod in ("unittest", "pytest"):
                        return mod, argv[idx + 2:]
                return "", []
            if tok.startswith("-m") and len(tok) > 2:
                mod = tok[2:]
                if mod in ("unittest", "pytest"):
                    return mod, argv[idx + 1:]
                return "", []
            if tok == "-c" or tok.startswith("-c"):
                return "", []
            if tok in ("-W", "-X", "--check-hash-based-pycs"):
                idx += 2
                continue
            if tok == "--":
                return "", []
            if tok.startswith("-"):
                idx += 1
                continue
            return "", []
    return "", []


def _suggest_similar(name: str, candidates: list[str] | set[str]) -> str | None:
    pool = sorted({c for c in candidates if c and c != name})
    if not pool:
        return None
    target_low = name.lower()
    for cand in pool:
        if cand.lower() == target_low:
            return cand
    lower_map: dict[str, str] = {}
    for cand in pool:
        lower_map.setdefault(cand.lower(), cand)
    matches = difflib.get_close_matches(target_low, list(lower_map.keys()), n=1, cutoff=0.6)
    if matches:
        return lower_map[matches[0]]
    return None


def _dir_exact_names(directory: Path) -> set[str]:
    try:
        return set(os.listdir(directory))
    except OSError:
        return set()


def _resolve_exact_rel_file(root: Path, rel_parts: list[str]) -> Path | None:
    cur = root
    for part in rel_parts[:-1]:
        if part not in _dir_exact_names(cur):
            return None
        cur = cur / part
        if not cur.is_dir():
            return None
    leaf = rel_parts[-1]
    if leaf not in _dir_exact_names(cur):
        return None
    cand = cur / leaf
    return cand if cand.is_file() else None


def _resolve_exact_rel_dir(root: Path, rel_parts: list[str]) -> Path | None:
    cur = root
    for part in rel_parts:
        if part not in _dir_exact_names(cur):
            return None
        cur = cur / part
        if not cur.is_dir():
            return None
    return cur


def _iter_block_stmts(stmts: list[ast.stmt]) -> list[ast.stmt]:
    out: list[ast.stmt] = []
    for node in stmts:
        out.append(node)
        if isinstance(node, ast.If):
            out.extend(_iter_block_stmts(node.body))
            out.extend(_iter_block_stmts(node.orelse))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            out.extend(_iter_block_stmts(node.body))
        elif isinstance(node, ast.Try):
            out.extend(_iter_block_stmts(node.body))
            for handler in node.handlers:
                out.extend(_iter_block_stmts(handler.body))
            out.extend(_iter_block_stmts(node.orelse))
            out.extend(_iter_block_stmts(node.finalbody))
        elif hasattr(ast, "TryStar") and isinstance(node, ast.TryStar):
            out.extend(_iter_block_stmts(node.body))
            for handler in node.handlers:
                out.extend(_iter_block_stmts(handler.body))
            out.extend(_iter_block_stmts(node.orelse))
            out.extend(_iter_block_stmts(node.finalbody))
    return out


def _parse_module_symbols(py_file: Path) -> dict[str, Any]:
    try:
        raw_bytes = py_file.read_bytes()
    except OSError as exc:
        return {"ok": False, "syntax_error": f"读取文件失败：{exc}"}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(raw_bytes, filename=str(py_file))
    except SyntaxError as exc:
        loc = f"L{exc.lineno} " if exc.lineno else ""
        return {"ok": False, "syntax_error": f"{loc}{exc.msg or exc}"}
    except ValueError as exc:
        return {"ok": False, "syntax_error": str(exc)}

    classes: dict[str, ast.ClassDef] = {}
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    imported: dict[str, tuple[str | None, str | None, int]] = {}
    assigned: dict[str, str | None] = {}
    star_imports: list[tuple[str | None, int]] = []

    for node in _iter_block_stmts(tree.body):
        if isinstance(node, ast.ClassDef):
            classes[node.name] = node
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[node.name] = node
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".", 1)[0]
                imported[local_name] = (alias.name, None, 0)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    star_imports.append((node.module, node.level or 0))
                else:
                    local_name = alias.asname or alias.name
                    imported[local_name] = (node.module, alias.name, node.level or 0)
        elif isinstance(node, ast.Assign):
            rhs_name = node.value.id if isinstance(node.value, ast.Name) else None
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[target.id] = rhs_name
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            rhs_name = node.value.id if isinstance(node.value, ast.Name) else None
            assigned[node.target.id] = rhs_name

    return {
        "ok": True,
        "syntax_error": "",
        "classes": classes,
        "functions": functions,
        "imported": imported,
        "assigned": assigned,
        "has_star_import": bool(star_imports),
        "star_imports": star_imports,
    }


def _resolve_import_file(
    root: Path,
    current_file: Path,
    module_name: str | None,
    level: int,
) -> Path | None:
    if level > 0:
        base_dir = current_file.parent
        for _ in range(level - 1):
            base_dir = base_dir.parent
    else:
        base_dir = root
    if not module_name:
        init_cand = base_dir / "__init__.py"
        return init_cand if init_cand.is_file() else None
    parts = [p for p in module_name.split(".") if p]
    if not parts:
        return None
    py_cand = _resolve_exact_rel_file(base_dir, [*parts[:-1], f"{parts[-1]}.py"])
    if py_cand is not None:
        return py_cand
    return _resolve_exact_rel_file(base_dir, [*parts, "__init__.py"])


def _expr_dotted_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        prefix = _expr_dotted_name(expr.value)
        return f"{prefix}.{expr.attr}" if prefix else expr.attr
    return ""


def _collect_class_members(
    cls_node: ast.ClassDef,
    mod_info: dict[str, Any],
    mod_file: Path,
    root: Path,
    visited: set[tuple[str, str]],
) -> tuple[set[str], dict[str, ast.ClassDef], bool]:
    key = (str(mod_file.resolve()), cls_node.name)
    if key in visited:
        return set(), {}, False
    visited.add(key)

    members: set[str] = set()
    nested_classes: dict[str, ast.ClassDef] = {}
    has_ext_base = False

    for node in _iter_block_stmts(cls_node.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            members.add(node.name)
        elif isinstance(node, ast.ClassDef):
            nested_classes[node.name] = node
            members.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    members.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            members.add(node.target.id)

    for base in cls_node.bases:
        base_name = _expr_dotted_name(base)
        if not base_name or base_name in _STDLIB_TEST_BASES:
            continue
        if isinstance(base, ast.Name) and base.id in mod_info["classes"]:
            sub_m, sub_n, sub_ext = _collect_class_members(
                mod_info["classes"][base.id], mod_info, mod_file, root, visited
            )
            members.update(sub_m)
            for nk, nv in sub_n.items():
                nested_classes.setdefault(nk, nv)
            has_ext_base = has_ext_base or sub_ext
        elif isinstance(base, ast.Name) and base.id in mod_info["imported"]:
            imp_mod, imp_orig, imp_lvl = mod_info["imported"][base.id]
            imp_file = _resolve_import_file(root, mod_file, imp_mod, imp_lvl)
            if imp_file is not None and imp_orig:
                imp_info = _parse_module_symbols(imp_file)
                if imp_info.get("ok") and imp_orig in imp_info["classes"]:
                    sub_m, sub_n, sub_ext = _collect_class_members(
                        imp_info["classes"][imp_orig], imp_info, imp_file, root, visited
                    )
                    members.update(sub_m)
                    for nk, nv in sub_n.items():
                        nested_classes.setdefault(nk, nv)
                    has_ext_base = has_ext_base or sub_ext
                    continue
            has_ext_base = True
        else:
            has_ext_base = True

    return members, nested_classes, has_ext_base


def _rel_display(root: Path, path: Path) -> str:
    try:
        return normalize_path(path.relative_to(root).as_posix())
    except ValueError:
        return normalize_path(path.as_posix())


def _verify_class_chain(
    root: Path,
    mod_file: Path,
    mod_info: dict[str, Any],
    cls_name: str,
    cls_node: ast.ClassDef,
    remaining: list[str],
    rel_disp: str,
    errors: list[str],
    suggestions: list[str],
    *,
    strip_parametrize: bool = False,
) -> None:
    cur_name = cls_name
    cur_node = cls_node
    for idx, raw_part in enumerate(remaining):
        is_last = idx == len(remaining) - 1
        member = raw_part.split("[", 1)[0] if (strip_parametrize and is_last) else raw_part
        members, nested_classes, has_ext_base = _collect_class_members(
            cur_node, mod_info, mod_file, root, set()
        )
        if not is_last:
            if member in nested_classes:
                cur_name = f"{cur_name}.{member}"
                cur_node = nested_classes[member]
                continue
            best = _suggest_similar(member, set(nested_classes.keys()))
            if best is None and has_ext_base:
                return
            if best:
                sug = f"未找到测试类 {member}，是否应为 {best}？"
                errors.append(f"未找到测试类 {cur_name}.{member}（位于 {rel_disp}），是否应为 {best}？")
                suggestions.append(sug)
            else:
                errors.append(f"未找到测试类 {cur_name}.{member}（位于 {rel_disp}）")
            return

        if member in members or member in nested_classes:
            return
        all_candidates = members | set(nested_classes.keys())
        best = _suggest_similar(member, all_candidates)
        if best is None and has_ext_base:
            return
        if best:
            sug = f"未找到测试方法 {member}，是否应为 {best}？"
            errors.append(f"未找到测试方法 {cur_name}.{member}（位于 {rel_disp}），是否应为 {best}？")
            suggestions.append(sug)
        else:
            errors.append(f"未找到测试方法 {cur_name}.{member}（位于 {rel_disp}）")
            test_methods = sorted(m for m in members if m.startswith("test"))[:5]
            if test_methods:
                suggestions.append(f"{cur_name} 可用测试方法：{', '.join(test_methods)}")


def _verify_ast_attr_path(
    root: Path,
    mod_file: Path,
    attr_parts: list[str],
    errors: list[str],
    suggestions: list[str],
    *,
    strip_parametrize: bool = False,
    pkg_prefix: str = "",
) -> None:
    if not attr_parts:
        return
    rel_disp = _rel_display(root, mod_file)
    mod_info = _parse_module_symbols(mod_file)
    if not mod_info["ok"]:
        errors.append(f"测试文件存在语法错误，无法解析目标：{rel_disp}（{mod_info['syntax_error']}）")
        return

    raw0 = attr_parts[0]
    name0 = raw0.split("[", 1)[0] if (strip_parametrize and len(attr_parts) == 1) else raw0
    rest = attr_parts[1:]

    if name0 in mod_info["classes"]:
        if rest:
            _verify_class_chain(
                root, mod_file, mod_info, name0, mod_info["classes"][name0],
                rest, rel_disp, errors, suggestions, strip_parametrize=strip_parametrize,
            )
        return

    if name0 in mod_info["functions"]:
        if rest:
            errors.append(f"测试函数 {name0} 不包含子目标 {rest[0]}（位于 {rel_disp}）")
        return

    if name0 in mod_info["assigned"]:
        alias_rhs = mod_info["assigned"][name0]
        if rest and alias_rhs and alias_rhs in mod_info["classes"]:
            _verify_class_chain(
                root, mod_file, mod_info, name0, mod_info["classes"][alias_rhs],
                rest, rel_disp, errors, suggestions, strip_parametrize=strip_parametrize,
            )
        return

    if name0 in mod_info["imported"]:
        if rest:
            imp_mod, imp_orig, imp_lvl = mod_info["imported"][name0]
            imp_file = _resolve_import_file(root, mod_file, imp_mod, imp_lvl)
            if imp_file is not None and imp_orig:
                _verify_ast_attr_path(
                    root, imp_file, [imp_orig, *rest], errors, suggestions,
                    strip_parametrize=strip_parametrize,
                )
        return

    # If mod_file is a package __init__.py, check sibling modules/subpackages for typo suggestions.
    if mod_file.name == "__init__.py":
        sib_mods = _list_module_candidates(mod_file.parent)
        best_mod = _suggest_similar(name0, sib_mods)
        if best_mod:
            full_bad = f"{pkg_prefix}.{name0}" if pkg_prefix else name0
            full_good = f"{pkg_prefix}.{best_mod}" if pkg_prefix else best_mod
            sug = f"未找到测试模块 {full_bad}，是否应为 {full_good}？"
            errors.append(sug)
            suggestions.append(sug)
            return

    # Check local star imports before declaring missing.
    if mod_info["has_star_import"]:
        has_external_star = False
        for star_mod, star_lvl in mod_info["star_imports"]:
            star_file = _resolve_import_file(root, mod_file, star_mod, star_lvl)
            if star_file is None:
                has_external_star = True
                continue
            star_info = _parse_module_symbols(star_file)
            if star_info.get("ok") and (
                name0 in star_info["classes"]
                or name0 in star_info["functions"]
                or name0 in star_info["assigned"]
                or name0 in star_info["imported"]
            ):
                _verify_ast_attr_path(
                    root, star_file, attr_parts, errors, suggestions,
                    strip_parametrize=strip_parametrize,
                )
                return
        if has_external_star:
            return

    candidates = (
        set(mod_info["classes"].keys())
        | set(mod_info["functions"].keys())
        | set(mod_info["imported"].keys())
        | set(mod_info["assigned"].keys())
    )
    best = _suggest_similar(name0, candidates)
    if best in mod_info["classes"] or (best is None and (rest or name0[:1].isupper())):
        kind = "测试类"
    elif best in mod_info["functions"] or name0.startswith("test"):
        kind = "测试函数"
    else:
        kind = "测试目标"

    if best:
        sug = f"未找到{kind} {name0}，是否应为 {best}？"
        errors.append(f"未找到{kind} {name0}（位于 {rel_disp}），是否应为 {best}？")
        suggestions.append(sug)
    else:
        errors.append(f"未找到{kind} {name0}（位于 {rel_disp}）")
        avail = sorted(set(mod_info["classes"].keys()) | set(mod_info["functions"].keys()))[:5]
        if avail:
            suggestions.append(f"{rel_disp} 可用测试目标：{', '.join(avail)}")


def _list_module_candidates(directory: Path) -> set[str]:
    names: set[str] = set()
    for entry in _dir_exact_names(directory):
        full = directory / entry
        if entry.endswith(".py") and entry != "__init__.py" and full.is_file():
            names.add(entry[:-3])
        elif full.is_dir() and not entry.startswith((".", "__")):
            names.add(entry)
    return names


def _suggest_missing_path(
    root: Path,
    raw_target: str,
    *,
    expect_dir: bool = False,
) -> str | None:
    norm = normalize_path(raw_target)
    if not norm:
        return None
    p = Path(norm)
    parent = (p.parent if p.is_absolute() else (root / p.parent))
    if not parent.is_dir():
        return None
    entries = _dir_exact_names(parent)
    if expect_dir:
        cands = {e for e in entries if (parent / e).is_dir() and not e.startswith((".", "__"))}
    else:
        cands = {e for e in entries if (parent / e).is_file() or (parent / e).is_dir()}
    best = _suggest_similar(p.name, cands)
    if not best:
        return None
    prefix = p.parent.as_posix()
    return f"{prefix}/{best}" if prefix and prefix != "." else best


def _check_unittest_discover(
    root: Path,
    args: list[str],
    checked_targets: list[str],
    errors: list[str],
    suggestions: list[str],
) -> None:
    start_dir = "."
    top_dir: str | None = None
    positional: list[str] = []
    idx = 0
    n = len(args)
    while idx < n:
        tok = args[idx]
        if tok in ("-s", "--start-directory"):
            if idx + 1 >= n:
                errors.append("unittest discover 缺少 -s 目录参数")
                return
            start_dir = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--start-directory="):
            start_dir = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok.startswith("-s") and len(tok) > 2:
            start_dir = tok[2:]
            idx += 1
            continue
        if tok in ("-t", "--top-level-directory"):
            if idx + 1 >= n:
                errors.append("unittest discover 缺少 -t 顶级目录参数")
                return
            top_dir = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--top-level-directory="):
            top_dir = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok.startswith("-t") and len(tok) > 2:
            top_dir = tok[2:]
            idx += 1
            continue
        if tok in ("-p", "--pattern", "-k", "--durations"):
            idx += 2
            continue
        if tok.startswith(("--pattern=", "-p", "-k", "--durations=")):
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        positional.append(tok)
        idx += 1

    if positional and start_dir == ".":
        start_dir = positional[0]
    if len(positional) >= 3 and top_dir is None:
        top_dir = positional[2]

    for label, raw_dir in (("start", start_dir), ("top", top_dir)):
        if not raw_dir:
            continue
        norm_dir = normalize_path(raw_dir) if raw_dir != "." else "."
        checked_targets.append(f"discover:{norm_dir or '.'}")
        dir_path = Path(raw_dir)
        if not dir_path.is_absolute():
            dir_path = root / dir_path
        if not dir_path.is_dir():
            best = _suggest_missing_path(root, raw_dir, expect_dir=True)
            if best:
                sug = f"未找到测试目录 {raw_dir}，是否应为 {best}？"
                errors.append(f"unittest discover 目录不存在：{raw_dir}，是否应为 {best}？")
                suggestions.append(sug)
            else:
                errors.append(f"unittest discover 目录不存在：{raw_dir}")


def _check_unittest_dotted_target(
    root: Path,
    target: str,
    errors: list[str],
    suggestions: list[str],
) -> None:
    parts = [p for p in target.split(".") if p]
    if not parts:
        errors.append(f"无效的测试目标：{target}")
        return

    # Longest-prefix exact-case resolution of .py module or package __init__.py.
    for i in range(len(parts), 0, -1):
        prefix = parts[:i]
        attr_parts = parts[i:]
        py_file = _resolve_exact_rel_file(root, [*prefix[:-1], f"{prefix[-1]}.py"])
        if py_file is not None:
            _verify_ast_attr_path(root, py_file, attr_parts, errors, suggestions)
            return
        init_file = _resolve_exact_rel_file(root, [*prefix, "__init__.py"])
        if init_file is not None:
            _verify_ast_attr_path(
                root,
                init_file,
                attr_parts,
                errors,
                suggestions,
                pkg_prefix=".".join(prefix),
            )
            return
        if i == len(parts) and _resolve_exact_rel_dir(root, prefix) is not None:
            return

    # No exact module file matched; locate deepest existing directory and suggest close match.
    cur_dir = root
    matched_prefix: list[str] = []
    missing_idx = 0
    for idx, seg in enumerate(parts):
        if seg in _dir_exact_names(cur_dir) and (cur_dir / seg).is_dir():
            cur_dir = cur_dir / seg
            matched_prefix.append(seg)
            missing_idx = idx + 1
        else:
            missing_idx = idx
            break

    missing_seg = parts[missing_idx] if missing_idx < len(parts) else parts[-1]
    cands = _list_module_candidates(cur_dir)
    best = _suggest_similar(missing_seg, cands)
    bad_mod = ".".join([*matched_prefix, missing_seg])
    if best:
        good_mod = ".".join([*matched_prefix, best])
        sug = f"未找到测试模块 {bad_mod}，是否应为 {good_mod}？"
        errors.append(sug)
        suggestions.append(sug)
    else:
        errors.append(f"未找到测试模块或文件：{target}")


def _check_unittest_args(
    root: Path,
    args: list[str],
    checked_targets: list[str],
    errors: list[str],
    suggestions: list[str],
) -> None:
    if not args:
        return

    # Detect `discover` subcommand (normally args[0], also tolerate leading flags like `-v`).
    idx = 0
    targets: list[str] = []
    n = len(args)
    while idx < n:
        tok = args[idx]
        if tok == "--":
            targets.extend(args[idx + 1:])
            break
        if not targets and tok.lower() == "discover":
            _check_unittest_discover(root, args[idx + 1:], checked_targets, errors, suggestions)
            return
        if tok in ("-k", "--durations"):
            idx += 2
            continue
        if tok.startswith(("-k", "--durations=")):
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        targets.append(tok)
        idx += 1

    for target in targets:
        checked_targets.append(target)
        is_file_target = target.lower().endswith(".py") or ("/" in target) or ("\\" in target)
        if is_file_target:
            cand = Path(target.replace("\\", "/"))
            if not cand.is_absolute():
                cand = root / cand
            if not cand.is_file():
                best = _suggest_missing_path(root, target, expect_dir=False)
                if best:
                    sug = f"未找到测试文件 {target}，是否应为 {best}？"
                    errors.append(sug)
                    suggestions.append(sug)
                else:
                    errors.append(f"未找到测试文件：{target}")
        else:
            _check_unittest_dotted_target(root, target, errors, suggestions)


def _check_pytest_args(
    root: Path,
    args: list[str],
    checked_targets: list[str],
    errors: list[str],
    suggestions: list[str],
) -> None:
    targets: list[str] = []
    idx = 0
    n = len(args)
    while idx < n:
        tok = args[idx]
        if tok == "--":
            targets.extend(args[idx + 1:])
            break
        if tok.startswith("-"):
            if "=" not in tok and tok in _PYTEST_OPTS_WITH_ARG:
                idx += 2
                continue
            idx += 1
            continue
        targets.append(tok)
        idx += 1

    for target in targets:
        checked_targets.append(target)
        parts = target.split("::")
        file_part = parts[0]
        node_parts = [p for p in parts[1:] if p]

        if not file_part or any(ch in file_part for ch in ("*", "?", "[")):
            continue

        file_path = Path(file_part.replace("\\", "/"))
        if not file_path.is_absolute():
            file_path = root / file_path

        if not node_parts:
            if not file_path.exists():
                best = _suggest_missing_path(root, file_part, expect_dir=False)
                if best:
                    sug = f"未找到测试路径 {file_part}，是否应为 {best}？"
                    errors.append(sug)
                    suggestions.append(sug)
                else:
                    errors.append(f"未找到测试路径：{file_part}")
            continue

        if not file_path.is_file():
            best = _suggest_missing_path(root, file_part, expect_dir=False)
            if best:
                sug = f"未找到测试文件 {file_part}，是否应为 {best}？"
                errors.append(sug)
                suggestions.append(sug)
            else:
                errors.append(f"未找到测试文件：{file_part}")
            continue

        if file_path.suffix.lower() == ".py":
            _verify_ast_attr_path(
                root,
                file_path,
                node_parts,
                errors,
                suggestions,
                strip_parametrize=True,
            )


def preflight_test_command(
    cwd: str | Path,
    command: str | list[str] | tuple[str, ...],
) -> dict[str, Any]:
    """Static preflight validation of unittest/pytest test targets without executing code."""
    argv = _split_command_tokens(command)
    if argv is None or not argv:
        return {
            "ok": True,
            "runner": "",
            "checked_targets": [],
            "errors": [],
            "suggestions": [],
            "summary": "跳过测试目标预检",
        }

    runner, args = _detect_test_runner(argv)
    if not runner:
        return {
            "ok": True,
            "runner": "",
            "checked_targets": [],
            "errors": [],
            "suggestions": [],
            "summary": "非 unittest/pytest 命令，跳过测试目标预检",
        }

    root = Path(cwd)
    checked_targets: list[str] = []
    errors: list[str] = []
    suggestions: list[str] = []

    if runner == "unittest":
        _check_unittest_args(root, args, checked_targets, errors, suggestions)
    elif runner == "pytest":
        _check_pytest_args(root, args, checked_targets, errors, suggestions)

    ok = not errors
    if ok:
        summary = f"测试目标预检通过（{runner}，已检 {len(checked_targets)} 个目标）"
    else:
        summary = f"测试目标预检失败（{runner}）：" + "；".join(errors[:3])
        if len(errors) > 3:
            summary += f" 等共 {len(errors)} 项"

    return {
        "ok": ok,
        "runner": runner,
        "checked_targets": checked_targets,
        "errors": errors,
        "suggestions": suggestions,
        "summary": summary,
    }


def run_test_gate(
    level: str,
    cwd: str | Path,
    command: str | list[str] | tuple[str, ...],
    timeout: float = 120,
    preflight: bool = True,
) -> dict[str, Any]:
    """Run L2-L5 verification command (``shell=False`` via ``workspace_iso.run_tests``)."""
    lvl = str(level or "").strip().upper()
    if lvl not in TEST_GATE_LEVELS:
        raise ValueError(f"无效的测试门禁级别：{level!r}（仅支持 {', '.join(TEST_GATE_LEVELS)}）")
    if timeout <= 0:
        raise ValueError("timeout 必须大于 0")

    if preflight:
        pf = preflight_test_command(cwd, command)
        if pf.get("ok") is False:
            pf_errors = list(pf.get("errors") or [])
            pf_suggestions = [
                s for s in (pf.get("suggestions") or [])
                if not any(s in err for err in pf_errors)
            ]
            stderr_lines = pf_errors + pf_suggestions
            stderr_text = "\n".join(stderr_lines) if stderr_lines else str(pf.get("summary") or "测试目标预检失败")
            summary = f"{lvl} 失败 [invalid_test_target]（预检拦截）：{pf.get('summary') or stderr_text}"
            return {
                "level": lvl,
                "ok": False,
                "exit_code": None,
                "timed_out": False,
                "passed_count": 0,
                "failed_count": 0,
                "error_type": "invalid_test_target",
                "summary": summary,
                "ms": 0,
                "stdout": "",
                "stderr": stderr_text,
                "preflight": pf,
            }

    start = time.monotonic()
    try:
        raw = workspace_iso.run_tests(cwd, command, timeout=timeout)
    except OSError as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000)
        return {
            "level": lvl,
            "ok": False,
            "exit_code": None,
            "timed_out": False,
            "passed_count": 0,
            "failed_count": 0,
            "error_type": "runtime",
            "summary": f"{lvl} 命令启动失败：{exc}",
            "ms": elapsed_ms,
            "stdout": "",
            "stderr": str(exc),
        }

    ok = bool(raw["ok"])
    exit_code = raw["exit_code"]
    timed_out = bool(raw["timed_out"])
    ms = int(raw["ms"])
    stdout = raw.get("stdout") or ""
    stderr = raw.get("stderr") or ""

    parsed = parse_test_counts(
        stdout,
        stderr,
        ok=ok,
        exit_code=exit_code,
        timed_out=timed_out,
    )
    passed_count = parsed["passed_count"]
    failed_count = parsed["failed_count"]
    error_type = parsed["error_type"]

    if ok:
        summary = f"{lvl} 通过（{passed_count} passed, {failed_count} failed, {ms}ms）"
    elif timed_out:
        summary = f"{lvl} 超时 [timeout]（>{timeout:g}s, {ms}ms）"
    else:
        diag = _last_diagnostic_line(stdout, stderr)
        base = f"{lvl} 失败 [{error_type}]（exit={exit_code}, {passed_count} passed, {failed_count} failed, {ms}ms）"
        summary = f"{base}：{diag}" if diag else base

    return {
        "level": lvl,
        "ok": ok,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "error_type": error_type,
        "summary": summary,
        "ms": ms,
        "stdout": stdout,
        "stderr": stderr,
    }


def _append_reason(existing: str, addition: str) -> str:
    cur = (existing or "").strip()
    if not addition:
        return cur
    if addition in cur:
        return cur
    return f"{cur} · {addition}" if cur else addition


def _infer_repo_dir(worktrees_dir: Path, repo_dir: str | Path | None = None) -> Path | None:
    if repo_dir is not None:
        cand = Path(repo_dir).resolve()
        if cand.exists() and workspace_iso.is_git_repo(cand):
            return cand
    # Standard Synapse layout: <repo>/.synapse/worktrees
    if worktrees_dir.name == "worktrees" and worktrees_dir.parent.name == ".synapse":
        cand = worktrees_dir.parent.parent.resolve()
        if cand.exists() and workspace_iso.is_git_repo(cand):
            return cand
    return None


def recover_workspace(
    db: Any,
    worktrees_dir: str | Path | None = None,
    *,
    repo_dir: str | Path | None = None,
    interrupted_action: str = "failed",
    prune_orphans: bool = False,
    recover_running: bool = True,
) -> dict[str, Any]:
    """Inspect SQLite ``tasks`` and optional worktrees directory to recover cleanly.

    1. Detects duplicate active (``queued``/``running``) submissions with identical
       ``(project, prompt, context_hash)``.
    2. Recovers interrupted ``running`` tasks to ``failed`` (default), ``queued``
       (always explicitly marked), or ``auto`` (read-only -> ``queued`` with mark,
       write/worktree tasks -> ``failed``).
    3. Detects orphan ``task-<id>`` worktrees whose task is terminal or missing,
       and optionally prunes them when ``prune_orphans=True``.
    """
    if interrupted_action not in ("failed", "queued", "auto"):
        raise ValueError(f"无效的 interrupted_action：{interrupted_action!r}（仅支持 failed/queued/auto）")

    wt_root: Path | None = None
    if worktrees_dir is not None:
        wt_root = Path(worktrees_dir)
    elif repo_dir is not None:
        wt_root = Path(repo_dir) / ".synapse" / "worktrees"

    cols = _table_columns(db, "tasks")
    has_ctx_hash = "context_hash" in cols
    has_write_files = "write_files" in cols
    has_reason = "reason" in cols
    has_error = "error" in cols
    has_updated = "updated" in cols
    has_title = "title" in cols

    # 1. Detect duplicate active (queued/running) submissions before mutating running tasks.
    active_rows = _fetch_dicts(
        db,
        "SELECT * FROM tasks WHERE status IN ('queued', 'running') ORDER BY id ASC",
    )
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in active_rows:
        key = (
            str(row.get("project") or "").strip(),
            str(row.get("prompt") or "").strip(),
            str(row.get("context_hash") or "").strip() if has_ctx_hash else "",
        )
        groups[key].append(row)

    duplicate_submissions: list[dict[str, Any]] = []
    for (project, prompt, ctx_hash), rows in groups.items():
        if len(rows) > 1:
            ids = [int(r["id"]) for r in rows]
            duplicate_submissions.append({
                "project": project,
                "prompt_preview": prompt[:120],
                "context_hash": ctx_hash,
                "task_ids": ids,
                "keep_id": ids[0],
                "duplicate_ids": ids[1:],
                "statuses": {int(r["id"]): str(r["status"]) for r in rows},
                "count": len(rows),
            })

    # 2. Recover interrupted running tasks safely (never silent replay).
    recovered_tasks: list[dict[str, Any]] = []
    stamp = now()
    if recover_running:
        running_rows = [r for r in active_rows if r.get("status") == "running"]
        for row in running_rows:
            tid = int(row["id"])
            writes = _normalize_path_list(row.get("write_files")) if has_write_files else []
            has_wt = bool(wt_root and (wt_root / f"task-{tid}").exists())
            has_side_effect_risk = bool(writes or has_wt)

            if interrupted_action == "failed" or (interrupted_action == "auto" and has_side_effect_risk):
                to_status = "failed"
                note = (
                    "服务中断恢复：任务可能存在未提交改动或外部副作用，已标记失败防止重复重放，请核对后重试"
                    if has_side_effect_risk
                    else "服务中断恢复：任务执行中途中断，已标记失败避免隐式重放，请核对后重试"
                )
                err_msg = note
            else:
                to_status = "queued"
                note = (
                    "服务中断恢复：上次执行中途中断，已带标记重新入队（存在潜在写副作用，请先核对工作区）"
                    if has_side_effect_risk
                    else "服务中断恢复：只读任务执行中断，已带标记安全重新入队"
                )
                err_msg = ""

            set_clauses = ["status=?"]
            params: list[Any] = [to_status]
            if has_reason:
                new_reason = _append_reason(str(row.get("reason") or ""), note)
                set_clauses.append("reason=?")
                params.append(new_reason)
            if has_error and to_status == "failed":
                set_clauses.append("error=?")
                params.append(err_msg)
            if has_updated:
                set_clauses.append("updated=?")
                params.append(stamp)
            params.append(tid)
            db.execute(
                f"UPDATE tasks SET {', '.join(set_clauses)} WHERE id=? AND status='running'",
                tuple(params),
            )
            recovered_tasks.append({
                "id": tid,
                "title": str(row.get("title") or "") if has_title else "",
                "from_status": "running",
                "to_status": to_status,
                "reason": note,
                "has_side_effect_risk": has_side_effect_risk,
            })

    # 3. Inspect orphan worktrees (task-<id> where task is terminal or missing).
    orphan_worktrees: list[dict[str, Any]] = []
    pruned_worktrees: list[str] = []
    errors: list[str] = []

    if wt_root is not None and wt_root.is_dir():
        status_rows = _fetch_dicts(db, "SELECT id, status FROM tasks")
        status_by_id = {int(r["id"]): str(r["status"]) for r in status_rows}
        git_repo = _infer_repo_dir(wt_root, repo_dir=repo_dir)

        entries: list[tuple[int, Path]] = []
        for entry in wt_root.iterdir():
            if not entry.is_dir() or entry.is_symlink():
                continue
            match = _TASK_WT_RE.fullmatch(entry.name)
            if match:
                entries.append((int(match.group(1)), entry))
        entries.sort(key=lambda item: item[0])

        for tid, entry in entries:
            task_status = status_by_id.get(tid)
            if task_status is None:
                orphan_status = "missing"
                orphan_reason = "对应任务记录不存在"
            elif task_status in TERMINAL_TASK_STATUSES:
                orphan_status = task_status
                orphan_reason = f"对应任务已终态（{task_status}）"
            else:
                continue

            item = {
                "task_id": tid,
                "name": entry.name,
                "path": str(entry),
                "task_status": orphan_status,
                "reason": orphan_reason,
                "pruned": False,
            }
            if prune_orphans:
                try:
                    if git_repo is not None:
                        workspace_iso.cleanup_worktree(
                            git_repo,
                            tid,
                            root_dir=wt_root,
                            delete_branch=True,
                        )
                    if entry.exists():
                        shutil.rmtree(entry)
                    item["pruned"] = not entry.exists()
                    if item["pruned"]:
                        pruned_worktrees.append(str(entry))
                    else:
                        errors.append(f"清理孤儿 worktree 失败：{entry}")
                except (OSError, RuntimeError, ValueError) as exc:
                    errors.append(f"清理孤儿 worktree {entry.name} 失败：{exc}")
            orphan_worktrees.append(item)

    summary = (
        f"恢复检查完成：恢复中断任务 {len(recovered_tasks)} 个，"
        f"发现孤儿 worktree {len(orphan_worktrees)} 个（已清理 {len(pruned_worktrees)} 个），"
        f"发现重复活动提交 {len(duplicate_submissions)} 组"
    )
    return {
        "ok": not errors,
        "recovered_tasks": recovered_tasks,
        "recovered_ids": [t["id"] for t in recovered_tasks],
        "orphan_worktrees": orphan_worktrees,
        "pruned_worktrees": pruned_worktrees,
        "duplicate_submissions": duplicate_submissions,
        "errors": errors,
        "summary": summary,
    }


def _extract_task_referenced_files(row: dict[str, Any]) -> set[str]:
    files: set[str] = set()
    files.update(_normalize_path_list(row.get("read_files")))
    files.update(_normalize_path_list(row.get("write_files")))
    if "context_files" in row and row.get("context_files"):
        files.update(_normalize_path_list(row.get("context_files")))
    ctx = row.get("context") or ""
    if isinstance(ctx, str) and ctx:
        for extracted in cache_manager.extract_files(ctx):
            norm = normalize_path(extracted)
            if norm:
                files.add(norm)
    return files


def _parse_dep_ids(raw: Any) -> list[int]:
    out: list[int] = []
    for item in _parse_json_list(raw):
        try:
            dep_id = int(item)
        except (TypeError, ValueError):
            continue
        if dep_id > 0:
            out.append(dep_id)
    return out


def analyze_invalidation(
    db: Any,
    changed_files: list[str] | tuple[str, ...] | set[str] | str,
    *,
    apply: bool = False,
    project: str | None = None,
    reason: str = INVALIDATION_REASON,
) -> dict[str, Any]:
    """Identify queued/paused tasks invalidated by an architecture/interface file change.

    Matches only tasks whose ``read_files``, ``write_files``, or ``context_files``
    intersect ``changed_files``, plus downstream queued/paused tasks that transitively
    depend on them via ``depends_on``. When ``apply=True``, sets affected tasks to
    ``status='paused'`` with ``reason``.
    """
    changed_list = _normalize_path_list(changed_files)
    changed_set = set(changed_list)

    if project:
        rows = _fetch_dicts(
            db,
            "SELECT * FROM tasks WHERE status IN ('queued', 'paused') AND project=? ORDER BY id ASC",
            (project,),
        )
    else:
        rows = _fetch_dicts(
            db,
            "SELECT * FROM tasks WHERE status IN ('queued', 'paused') ORDER BY id ASC",
        )

    if not changed_set or not rows:
        return {
            "affected_ids": [],
            "direct_ids": [],
            "downstream_ids": [],
            "unaffected_count": len(rows),
            "applied_ids": [],
            "changed_files": sorted(changed_set),
            "matched_files": {},
            "reason": "",
        }

    row_by_id: dict[int, dict[str, Any]] = {}
    dependents: dict[int, list[int]] = defaultdict(list)
    direct_set: set[int] = set()
    matched_files: dict[int, list[str]] = {}

    for row in rows:
        tid = int(row["id"])
        row_by_id[tid] = row
        refs = _extract_task_referenced_files(row)
        hit = sorted(refs & changed_set)
        if hit:
            direct_set.add(tid)
            matched_files[tid] = hit
        for dep_id in _parse_dep_ids(row.get("depends_on")):
            dependents[dep_id].append(tid)

    # Transitive BFS along depends_on edges among queued/paused tasks (cycle-safe).
    downstream_set: set[int] = set()
    queue: deque[int] = deque(sorted(direct_set))
    visited: set[int] = set(direct_set)
    while queue:
        current = queue.popleft()
        for child in dependents.get(current, ()):
            if child not in visited:
                visited.add(child)
                downstream_set.add(child)
                queue.append(child)

    direct_ids = sorted(direct_set)
    downstream_ids = sorted(downstream_set - direct_set)
    affected_ids = sorted(direct_set | downstream_set)
    unaffected_count = len(rows) - len(affected_ids)

    applied_ids: list[int] = []
    reason_text = (reason or INVALIDATION_REASON).strip()
    if apply and affected_ids:
        cols = _table_columns(db, "tasks")
        has_reason = "reason" in cols
        has_updated = "updated" in cols
        stamp = now()
        for tid in affected_ids:
            row = row_by_id[tid]
            set_clauses = ["status='paused'"]
            params: list[Any] = []
            if has_reason:
                new_reason = _append_reason(str(row.get("reason") or ""), reason_text)
                set_clauses.append("reason=?")
                params.append(new_reason)
            if has_updated:
                set_clauses.append("updated=?")
                params.append(stamp)
            params.append(tid)
            updated_rows = db.execute(
                f"UPDATE tasks SET {', '.join(set_clauses)} WHERE id=? AND status IN ('queued', 'paused')",
                tuple(params),
            ).rowcount
            if updated_rows:
                applied_ids.append(tid)

    return {
        "affected_ids": affected_ids,
        "direct_ids": direct_ids,
        "downstream_ids": downstream_ids,
        "unaffected_count": unaffected_count,
        "applied_ids": applied_ids,
        "changed_files": sorted(changed_set),
        "matched_files": matched_files,
        "reason": reason_text if apply else "",
    }
