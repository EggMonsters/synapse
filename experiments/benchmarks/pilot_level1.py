#!/usr/bin/env python3
"""Synapse V2 Level 1 Mini-Project Autonomous Pilot.

Executes a real end-to-end autonomous engineering workflow using Synapse V2's
actual implemented stack:
  - planner.validate_blueprint & Engine.import_plan (DAG ref->id + buffer_status)
  - context_assembler.assemble_files (AST slicing + SHA-256 parse cache)
  - Engine + selected loopback generation endpoint and optional judge
  - workspace_iso (isolated Git Worktree create / merge / cleanup)
  - quality_gates (L1 write-scope + Protected Test Guard + AST syntax, L2 unit tests,
    L5 full regression, and recover_workspace)
  - solver (multi-strategy local retry via engine.action(..., 'solve', {}),
    Loop Guard, Experience Store, Escalations, Event Log)
  - telemetry (Engine.analytics(), Engine.export_analytics('json'), save_experiment)

All work runs inside an isolated temporary Git repository and temporary SQLite DB.
Writes the full honest report to `.synapse/pilot_level1_report.json`.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)

import argparse
import ast
import json
import re
import sys
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

import experiments.common.config as endpoints
import synapse_core.cache.prefix as cache_manager
import synapse_core.context.assembler as context_assembler
import synapse_core.execution.worktree as workspace_iso
import synapse_core.solver as solver
import synapse_core.solver.planner as planner
import synapse_core.telemetry.telemetry_core as telemetry
import synapse_core.verification.gates as quality_gates
from synapse_core.common import get_repo_root, utc_now
from synapse_core.core.engine import Engine
from synapse_core.storage.task_repository import get_task

ROOT_DIR = get_repo_root()

PROJECT_NAME = "mini_logkit_pilot_l1"
PLAN_VERSION = "v1.0"
MAX_LOCAL_ATTEMPTS_PER_TASK = 3
TASK_WAIT_TIMEOUT_SEC = 240.0
REPORT_PATH = endpoints.DATA / "pilot_level1_report.json"

_CODE_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)


# ---------------------------------------------------------------------------
# 1. Mini-Project Scaffold (`mini_logkit/`) & Protected Acceptance Tests
# ---------------------------------------------------------------------------

GITIGNORE_CONTENT = """\
__pycache__/
*.py[cod]
.synapse/
"""

INIT_PY_CONTENT = '''\
"""mini_logkit - Lightweight structured log parsing, aggregation, and CLI toolkit."""

__version__ = "0.1.0"
'''

PARSER_STUB_CONTENT = '''\
"""Structured log line parser for mini_logkit."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Iterable, Optional

VALID_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LEVEL_ALIASES = {
    "WARN": "WARNING",
    "FATAL": "CRITICAL",
}


@dataclass(frozen=True)
class LogRecord:
    """Immutable representation of a single parsed log entry.

    Fields:
        timestamp: Validated ISO-8601-like timestamp string as written in the log.
        level: Canonical uppercase level in VALID_LEVELS.
        service: Non-empty service identifier extracted from `[service]`.
        message: Non-empty trimmed log message.
        line_no: 1-based line number from input stream (default 0).
    """

    timestamp: str
    level: str
    service: str
    message: str
    line_no: int = 0


def parse_line(line: str, line_no: int = 0) -> Optional[LogRecord]:
    """Parse a single structured log line into a LogRecord, or return None.

    Expected format (after stripping leading/trailing whitespace):
        <timestamp> <LEVEL> [<service>] <message>

    Rules:
    - Blank/whitespace-only lines and `#`-prefixed comment lines return None.
    - `<timestamp>` must match `YYYY-MM-DD[T ]HH:MM:SS` with optional fractional
      seconds (`.ddd`) and optional timezone (`Z` or `[+-]HH:MM`), AND must be
      valid according to `datetime.fromisoformat(timestamp)`.
    - `<LEVEL>` is matched case-insensitively; normalize using LEVEL_ALIASES
      (`WARN` -> `WARNING`, `FATAL` -> `CRITICAL`) and verify membership in
      VALID_LEVELS (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`).
    - `[<service>]` must be enclosed in square brackets with a non-empty name
      containing no whitespace or brackets (`[^\\[\\]\\s]+`).
    - `<message>` must be non-empty after stripping surrounding whitespace.
    - Return None on any malformed input (never raise on bad log lines).
    """
    # TODO: Implement structured log line parsing.
    raise NotImplementedError("parse_line is not implemented yet")


def parse_lines(lines: Iterable[str]) -> tuple[list[LogRecord], int]:
    """Parse an iterable of log lines, returning `(records, malformed_count)`.

    Rules:
    - Track 1-based `line_no` for every input line.
    - Ignore blank/whitespace-only lines and lines whose stripped text starts
      with `#` (these are NOT counted in `malformed_count`).
    - For every other line, call `parse_line(line, line_no=line_no)`:
      append valid LogRecord instances to `records`, or increment
      `malformed_count` when `parse_line` returns None.
    """
    # TODO: Implement batch log parsing.
    raise NotImplementedError("parse_lines is not implemented yet")
'''

STATS_STUB_CONTENT = '''\
"""Statistical aggregation helpers for parsed LogRecord sequences."""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Optional

from mini_logkit.parser import LEVEL_ALIASES, VALID_LEVELS, LogRecord


def summarize_records(
    records: Iterable[LogRecord],
    malformed_count: int = 0,
    top_n: int = 3,
    level_filter: Optional[str] = None,
) -> dict[str, Any]:
    """Aggregate parsed LogRecord items into a JSON-serializable summary dict.

    Validation rules:
    - Raise `ValueError` if `top_n < 0`.
    - Raise `ValueError` if `malformed_count < 0`.
    - If `level_filter` is a non-empty string: normalize via `.strip().upper()`
      and `LEVEL_ALIASES` (`WARN` -> `WARNING`, `FATAL` -> `CRITICAL`). If the
      normalized value is not in `VALID_LEVELS`, raise `ValueError`. Filter the
      records to include only records whose `.level == normalized_level`.

    Return dict with EXACT keys:
        {
            "total_valid": int,             # count of filtered valid records
            "malformed_count": int,         # int(malformed_count)
            "by_level": dict[str, int],     # ALL 5 VALID_LEVELS keys initialized to 0
            "by_service": dict[str, int],   # {service: count} sorted by (-count, service)
            "error_count": int,             # count of ERROR + CRITICAL records
            "error_rate": float,            # round(error_count / total_valid, 4) if total_valid > 0 else 0.0
            "top_messages": list[dict],     # up to top_n items {"message": msg, "count": cnt},
                                            # sorted by (-count, message); [] when top_n == 0
            "first_timestamp": Optional[str],  # first filtered record timestamp or None
            "last_timestamp": Optional[str],   # last filtered record timestamp or None
        }
    """
    # TODO: Implement record summarization and aggregation.
    raise NotImplementedError("summarize_records is not implemented yet")
'''

CLI_STUB_CONTENT = '''\
"""Command-line interface for mini_logkit."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Optional, Sequence

from mini_logkit.parser import parse_lines
from mini_logkit.stats import summarize_records


def build_parser() -> argparse.ArgumentParser:
    """Create and return the CLI ArgumentParser.

    Arguments:
    - `input`: optional positional file path (`nargs="?"`, `default="-"`).
      `"-"` or omitted reads log lines from stdin.
    - `--top`: `int`, default `3`, number of top messages to return.
    - `--level`: `str`, default `None`, optional severity filter.
    - `--pretty`: `action="store_true"`, format JSON with `indent=2`.
    """
    # TODO: Implement CLI argument parser.
    raise NotImplementedError("build_parser is not implemented yet")


def run_cli(
    argv: Optional[Sequence[str]] = None,
    stdin_text: Optional[str] = None,
) -> tuple[int, str, str]:
    """Execute CLI logic and return `(exit_code, stdout_text, stderr_text)`.

    Rules:
    - Parse arguments via `build_parser().parse_args(argv)`.
    - If `args.input` is `None` or `"-"`:
      read lines from `stdin_text.splitlines()` when `stdin_text is not None`,
      otherwise from `sys.stdin.read().splitlines()`.
    - Otherwise read UTF-8 file at `Path(args.input)`. If reading fails with
      `OSError`, return `(2, "", f"Error reading file: {exc}\\n")`.
    - Run `parse_lines(lines)` and `summarize_records(records, malformed_count=...,
      top_n=args.top, level_filter=args.level)`. If `summarize_records` raises
      `ValueError`, return `(2, "", f"Invalid argument: {exc}\\n")`.
    - Serialize summary to JSON with `ensure_ascii=False` and `indent=2` when
      `args.pretty` is True (otherwise compact single-line JSON), terminated
      with a trailing newline `"\\n"`.
    - Return `(0, json_output, "")`.
    """
    # TODO: Implement CLI execution logic.
    raise NotImplementedError("run_cli is not implemented yet")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point writing stdout/stderr from `run_cli(argv)` and returning exit code."""
    # TODO: Implement CLI main entry point.
    raise NotImplementedError("main is not implemented yet")


if __name__ == "__main__":
    raise SystemExit(main())
'''

PROTECTED_TESTS_CONTENT = '''\
"""Protected acceptance test suite for mini_logkit (written upfront before Worker runs)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mini_logkit.cli import build_parser, main, run_cli
from mini_logkit.parser import LEVEL_ALIASES, VALID_LEVELS, LogRecord, parse_line, parse_lines
from mini_logkit.stats import summarize_records


class TestParser(unittest.TestCase):
    def test_parse_valid_formats_and_aliases(self):
        r1 = parse_line("2026-01-15T10:20:30Z ERROR [auth] Login failed for user=alice", line_no=1)
        self.assertEqual(
            r1,
            LogRecord(
                timestamp="2026-01-15T10:20:30Z",
                level="ERROR",
                service="auth",
                message="Login failed for user=alice",
                line_no=1,
            ),
        )

        r2 = parse_line("  2026-01-15T10:20:31.250+08:00 warn [api-gateway] Slow response 820ms  ", line_no=2)
        self.assertIsNotNone(r2)
        self.assertEqual(r2.timestamp, "2026-01-15T10:20:31.250+08:00")
        self.assertEqual(r2.level, "WARNING")
        self.assertEqual(r2.service, "api-gateway")
        self.assertEqual(r2.message, "Slow response 820ms")
        self.assertEqual(r2.line_no, 2)

        r3 = parse_line("2026-01-15 10:20:32 fatal [worker_1] Out of memory [code=137]", line_no=3)
        self.assertIsNotNone(r3)
        self.assertEqual(r3.level, "CRITICAL")
        self.assertEqual(r3.service, "worker_1")
        self.assertEqual(r3.message, "Out of memory [code=137]")

        r4 = parse_line("2026-01-15T10:20:33-05:00 debug [cache] Hit ratio=0.92")
        self.assertIsNotNone(r4)
        self.assertEqual(r4.level, "DEBUG")
        self.assertEqual(r4.line_no, 0)

    def test_parse_malformed_blank_and_comments(self):
        bad_lines = [
            "",
            "   \\t  ",
            "# comment line",
            "   # indented comment",
            "not-a-timestamp INFO [svc] hello",
            "2026-01-15T10:20:30Z TRACE [svc] unknown level",
            "2026-01-15T10:20:30Z INFO svc missing brackets",
            "2026-01-15T10:20:30Z INFO [] empty service",
            "2026-01-15T10:20:30Z INFO [bad service] space in service",
            "2026-01-15T10:20:30Z INFO [svc]   ",
        ]
        for line in bad_lines:
            self.assertIsNone(parse_line(line), f"Expected None for {line!r}")

    def test_parse_invalid_calendar_timestamp(self):
        self.assertIsNone(parse_line("2026-02-30T10:20:30Z ERROR [auth] impossible date"))
        self.assertIsNone(parse_line("2026-13-01T25:99:00Z INFO [auth] invalid month/hour"))

    def test_parse_lines_counts_and_line_numbers(self):
        raw = [
            "# header comment",
            "",
            "2026-01-15T10:00:00Z INFO [web] Started",
            "corrupted payload without format",
            "   ",
            "2026-01-15T10:00:05Z WARN [db] Slow query",
            "2026-01-15T10:00:06Z BOGUS [db] Bad level",
            "2026-01-15T10:00:09Z ERROR [web] Timeout",
        ]
        records, malformed = parse_lines(raw)
        self.assertEqual(malformed, 2)
        self.assertEqual(len(records), 3)
        self.assertEqual([r.line_no for r in records], [3, 6, 8])
        self.assertEqual([r.level for r in records], ["INFO", "WARNING", "ERROR"])

    def test_log_record_is_frozen_dataclass_and_constants_exported(self):
        self.assertEqual(VALID_LEVELS, ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"))
        self.assertEqual(LEVEL_ALIASES["WARN"], "WARNING")
        self.assertEqual(LEVEL_ALIASES["FATAL"], "CRITICAL")
        rec = LogRecord("2026-01-15T10:00:00Z", "INFO", "web", "ok", 1)
        with self.assertRaises(FrozenInstanceError):
            rec.level = "ERROR"  # type: ignore[misc]


class TestStats(unittest.TestCase):
    def _sample_records(self):
        return [
            LogRecord("2026-01-15T10:00:01Z", "INFO", "api", "Request ok", 1),
            LogRecord("2026-01-15T10:00:02Z", "ERROR", "auth", "DB timeout", 2),
            LogRecord("2026-01-15T10:00:03Z", "ERROR", "api", "DB timeout", 3),
            LogRecord("2026-01-15T10:00:04Z", "CRITICAL", "auth", "Disk full", 4),
            LogRecord("2026-01-15T10:00:05Z", "WARNING", "api", "Alpha retry", 5),
            LogRecord("2026-01-15T10:00:06Z", "INFO", "worker", "Beta done", 6),
        ]

    def test_summarize_full_aggregation_and_tie_breaking(self):
        summary = summarize_records(self._sample_records(), malformed_count=2, top_n=3)
        self.assertEqual(summary["total_valid"], 6)
        self.assertEqual(summary["malformed_count"], 2)
        self.assertEqual(
            summary["by_level"],
            {"DEBUG": 0, "INFO": 2, "WARNING": 1, "ERROR": 2, "CRITICAL": 1},
        )
        self.assertEqual(list(summary["by_service"].items()), [("api", 3), ("auth", 2), ("worker", 1)])
        self.assertEqual(summary["error_count"], 3)
        self.assertEqual(summary["error_rate"], 0.5)
        self.assertEqual(
            summary["top_messages"],
            [
                {"message": "DB timeout", "count": 2},
                {"message": "Alpha retry", "count": 1},
                {"message": "Beta done", "count": 1},
            ],
        )
        self.assertEqual(summary["first_timestamp"], "2026-01-15T10:00:01Z")
        self.assertEqual(summary["last_timestamp"], "2026-01-15T10:00:06Z")

    def test_summarize_empty_records(self):
        summary = summarize_records([], malformed_count=3, top_n=5)
        self.assertEqual(summary["total_valid"], 0)
        self.assertEqual(summary["malformed_count"], 3)
        self.assertEqual(
            summary["by_level"],
            {"DEBUG": 0, "INFO": 0, "WARNING": 0, "ERROR": 0, "CRITICAL": 0},
        )
        self.assertEqual(summary["by_service"], {})
        self.assertEqual(summary["error_count"], 0)
        self.assertEqual(summary["error_rate"], 0.0)
        self.assertEqual(summary["top_messages"], [])
        self.assertIsNone(summary["first_timestamp"])
        self.assertIsNone(summary["last_timestamp"])

    def test_summarize_level_filter_alias_and_top_zero(self):
        summary = summarize_records(self._sample_records(), malformed_count=1, top_n=0, level_filter="warn")
        self.assertEqual(summary["total_valid"], 1)
        self.assertEqual(summary["by_level"]["WARNING"], 1)
        self.assertEqual(summary["by_level"]["ERROR"], 0)
        self.assertEqual(summary["error_count"], 0)
        self.assertEqual(summary["error_rate"], 0.0)
        self.assertEqual(summary["top_messages"], [])
        self.assertEqual(summary["first_timestamp"], "2026-01-15T10:00:05Z")
        self.assertEqual(summary["last_timestamp"], "2026-01-15T10:00:05Z")

        err_summary = summarize_records(self._sample_records(), level_filter="fatal")
        self.assertEqual(err_summary["total_valid"], 1)
        self.assertEqual(err_summary["error_count"], 1)
        self.assertEqual(err_summary["error_rate"], 1.0)

    def test_summarize_validation_errors(self):
        with self.assertRaises(ValueError):
            summarize_records([], top_n=-1)
        with self.assertRaises(ValueError):
            summarize_records([], malformed_count=-2)
        with self.assertRaises(ValueError):
            summarize_records([], level_filter="TRACE")


class TestCli(unittest.TestCase):
    SAMPLE_LOG = (
        "# sample log\\n"
        "2026-01-15T10:00:01Z INFO [api] Ready\\n"
        "2026-01-15T10:00:02Z ERROR [auth] Denied\\n"
        "2026-01-15T10:00:03Z ERROR [auth] Denied\\n"
        "2026-01-15T10:00:04Z WARN [api] Slow\\n"
        "malformed line here\\n"
    )

    def test_cli_file_input_json_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "app.log"
            log_file.write_text(self.SAMPLE_LOG, encoding="utf-8")
            code, out, err = run_cli([str(log_file), "--top", "2", "--pretty"])
            self.assertEqual(code, 0, err)
            self.assertEqual(err, "")
            self.assertIn("\\n  ", out)
            data = json.loads(out)
            self.assertEqual(data["total_valid"], 4)
            self.assertEqual(data["malformed_count"], 1)
            self.assertEqual(data["error_count"], 2)
            self.assertEqual(data["error_rate"], 0.5)
            self.assertEqual(data["top_messages"][0], {"message": "Denied", "count": 2})
            self.assertEqual(len(data["top_messages"]), 2)

    def test_cli_stdin_input_with_level_filter(self):
        code, out, err = run_cli(["-", "--level", "error"], stdin_text=self.SAMPLE_LOG)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        data = json.loads(out)
        self.assertEqual(data["total_valid"], 2)
        self.assertEqual(data["by_level"]["ERROR"], 2)
        self.assertEqual(data["by_level"]["INFO"], 0)
        self.assertEqual(data["error_rate"], 1.0)

    def test_cli_subprocess_module_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "sub.log"
            log_file.write_text(self.SAMPLE_LOG, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "mini_logkit.cli", str(log_file), "--top", "1"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["total_valid"], 4)
            self.assertEqual(data["malformed_count"], 1)
            self.assertEqual(data["top_messages"], [{"message": "Denied", "count": 2}])

    def test_cli_missing_file_returns_error(self):
        code, out, err = run_cli(["nonexistent_file_12345.log"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(len(err.strip()) > 0)

    def test_cli_invalid_level_and_negative_top(self):
        code1, out1, err1 = run_cli(["-", "--level", "BOGUS"], stdin_text=self.SAMPLE_LOG)
        self.assertEqual(code1, 2)
        self.assertEqual(out1, "")
        self.assertTrue(len(err1.strip()) > 0)

        code2, out2, err2 = run_cli(["-", "--top", "-1"], stdin_text=self.SAMPLE_LOG)
        self.assertEqual(code2, 2)
        self.assertEqual(out2, "")
        self.assertTrue(len(err2.strip()) > 0)

        self.assertIsNotNone(build_parser())
        self.assertTrue(callable(main))


if __name__ == "__main__":
    unittest.main()
'''


# ---------------------------------------------------------------------------
# 2. Git Repo Setup & Helpers
# ---------------------------------------------------------------------------

def _run_git(cwd: Path, args: list[str]) -> str:
    return workspace_iso.run_git(cwd, args, timeout=30)


def init_scaffold_repo(repo_dir: Path) -> str:
    """Create the isolated mini_logkit Git repo with upfront protected acceptance tests."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, ["init"])
    _run_git(repo_dir, ["config", "user.name", "Synapse Pilot"])
    _run_git(repo_dir, ["config", "user.email", "pilot@synapse.local"])

    files = {
        ".gitignore": GITIGNORE_CONTENT,
        "mini_logkit/__init__.py": INIT_PY_CONTENT,
        "mini_logkit/parser.py": PARSER_STUB_CONTENT,
        "mini_logkit/stats.py": STATS_STUB_CONTENT,
        "mini_logkit/cli.py": CLI_STUB_CONTENT,
        "tests/__init__.py": '"""Acceptance tests for mini_logkit."""\n',
        "tests/test_logkit.py": PROTECTED_TESTS_CONTENT,
    }
    for rel, content in files.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    _run_git(repo_dir, ["add", "-A"])
    _run_git(repo_dir, ["commit", "-m", "scaffold: mini_logkit interfaces and protected acceptance tests"])
    return _run_git(repo_dir, ["rev-parse", "HEAD"])


# ---------------------------------------------------------------------------
# 3. Deterministic Python Code Extractor & Blueprint Builder
# ---------------------------------------------------------------------------

def _defined_symbols(code: str) -> set[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
    return names


def extract_python_code(output: str, expected_symbols: list[str] | tuple[str, ...] = ()) -> tuple[str, str]:
    """Deterministically extract the best Python module code block from model output."""
    text = (output or "").replace("\r\n", "\n").strip()
    if not text:
        return "", "模型输出为空，无法提取 Python 代码"

    expected = [s.strip() for s in expected_symbols if s.strip()]
    candidates: list[tuple[tuple[int, int, int, int], str]] = []

    for idx, match in enumerate(_CODE_FENCE_RE.finditer(text)):
        lang = match.group(1).strip().lower()
        if lang not in ("python", "py", ""):
            continue
        body = match.group(2).strip()
        if not body:
            continue
        try:
            ast.parse(body)
            ast_ok = 1
        except SyntaxError:
            ast_ok = 0
        syms = _defined_symbols(body)
        if syms:
            sym_hits = sum(1 for s in expected if s in syms)
        else:
            sym_hits = sum(
                1
                for s in expected
                if re.search(rf"^\s*(?:def|class)\s+{re.escape(s)}\b", body, re.MULTILINE)
            )
        # Prefer: most expected symbols defined -> valid AST -> longest code -> earliest block
        score = (sym_hits, ast_ok, len(body), -idx)
        candidates.append((score, body))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1].rstrip() + "\n", ""

    # Fallback: raw Python code without markdown fences
    try:
        ast.parse(text)
        return text.rstrip() + "\n", ""
    except SyntaxError:
        if re.search(r"^(?:from\s+\S+\s+import|import\s+\S+|def\s+\w+|class\s+\w+)", text, re.MULTILINE):
            return text.rstrip() + "\n", ""
    return "", "未能从模型输出中提取有效的 Python 代码块"


def build_blueprint(initial_t1_context: str) -> dict[str, Any]:
    """Construct the structured Synapse V2 L1 Engineering Blueprint (T1 -> T2 -> T3)."""
    return {
        "project": PROJECT_NAME,
        "version": PLAN_VERSION,
        "level": "L1",
        "title": "mini_logkit 日志解析、统计聚合与 CLI 工具链",
        "architecture": (
            "三层纯标准库模块：mini_logkit/parser.py（结构化日志解析与校验） -> "
            "mini_logkit/stats.py（聚合统计与错误率/Top消息计算） -> "
            "mini_logkit/cli.py（argparse 命令行与 JSON 输出）。"
        ),
        "risk_map": {
            "protected_paths": ["tests/*", "mini_logkit/__init__.py"],
        },
        "tasks": [
            {
                "ref": "T1",
                "title": "实现 mini_logkit/parser.py 结构化日志解析器",
                "kind": "code",
                "effort": "low",
                "priority": 5,
                "read_files": ["mini_logkit/__init__.py", "mini_logkit/parser.py"],
                "write_files": ["mini_logkit/parser.py"],
                "target_function": "LogRecord,parse_line,parse_lines",
                "checks": "VALID_LEVELS\nLEVEL_ALIASES\nclass LogRecord\ndef parse_line\ndef parse_lines",
                "test_command": "python -m unittest tests.test_logkit.TestParser -v",
                "context": initial_t1_context,
                "prompt": textwrap.dedent("""\
                    实现 `mini_logkit/parser.py` 完整源码，满足 stub 中的全部契约：
                    1. 保留并导出模块常量：
                       - `VALID_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")`
                       - `LEVEL_ALIASES = {"WARN": "WARNING", "FATAL": "CRITICAL"}`
                    2. 保留不可变数据类 `@dataclass(frozen=True) class LogRecord`（字段 `timestamp`, `level`, `service`, `message`, `line_no: int = 0`）。
                    3. 实现 `parse_line(line: str, line_no: int = 0) -> Optional[LogRecord]`：
                       - 先去除首尾空白；空行或以 `#` 开头的注释行返回 `None`。
                       - 格式必须为 `<timestamp> <LEVEL> [<service>] <message>`：
                         * `<timestamp>` 匹配 `^\\d{4}-\\d{2}-\\d{2}[T ]\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?(?:Z|[+-]\\d{2}:\\d{2})?$`，且必须通过 `datetime.fromisoformat(ts)` 合法日期时间校验（非法日期如 2026-02-30 返回 `None`）。
                         * `<LEVEL>` 忽略大小写，按 `LEVEL_ALIASES` 归一（`WARN`->`WARNING`, `FATAL`->`CRITICAL`），必须在 `VALID_LEVELS` 内。
                         * `[<service>]` 位于方括号内，非空且不含空白和方括号（`[^\\[\\]\\s]+`）。
                         * `<message>` 去除首尾空白后必须非空（消息正文允许包含空格或方括号）。
                       - 任何格式不符均返回 `None`，不得抛异常。
                    4. 实现 `parse_lines(lines: Iterable[str]) -> tuple[list[LogRecord], int]`：
                       - 按 1-based 行号遍历 `lines`；空白行与 `#` 注释行直接跳过，不计入 `malformed_count`。
                       - 其余行调用 `parse_line(line, line_no=line_no)`，有效结果加入列表，返回 `None` 时 `malformed_count += 1`。
                    仅使用 Python 3.12 标准库。请仅输出一个完整的 ```python ... ``` 代码块，可直接覆写 `mini_logkit/parser.py`。
                """).strip(),
            },
            {
                "ref": "T2",
                "title": "实现 mini_logkit/stats.py 日志聚合统计模块",
                "kind": "code",
                "effort": "low",
                "priority": 4,
                "depends_on_refs": ["T1"],
                "read_files": [
                    "mini_logkit/__init__.py",
                    "mini_logkit/parser.py",
                    "mini_logkit/stats.py",
                ],
                "write_files": ["mini_logkit/stats.py"],
                "target_function": "LogRecord,parse_line,parse_lines,summarize_records",
                "checks": "def summarize_records\nVALID_LEVELS",
                "test_command": "python -m unittest tests.test_logkit.TestParser tests.test_logkit.TestStats -v",
                "prompt": textwrap.dedent("""\
                    实现 `mini_logkit/stats.py` 完整源码，复用 `mini_logkit.parser` 中的 `LogRecord`, `VALID_LEVELS`, `LEVEL_ALIASES`：
                    1. 实现 `summarize_records(records: Iterable[LogRecord], malformed_count: int = 0, top_n: int = 3, level_filter: Optional[str] = None) -> dict[str, Any]`：
                       - 参数校验：`top_n < 0` 或 `malformed_count < 0` 时抛出 `ValueError`。
                       - 若 `level_filter` 非空：执行 `.strip().upper()` 并应用 `LEVEL_ALIASES`（`WARN`->`WARNING`, `FATAL`->`CRITICAL`）；若不在 `VALID_LEVELS` 中抛出 `ValueError`；仅保留 `record.level == normalized_level` 的记录。
                       - 计算并返回包含以下精确键的字典：
                         * `total_valid`: 过滤后的有效记录数（int）
                         * `malformed_count`: `int(malformed_count)`
                         * `by_level`: 包含全部 5 个 `VALID_LEVELS` 键（均初始化为 0）的计数字典
                         * `by_service`: `{service: count}`，按 `(-count, service)` 排序
                         * `error_count`: `by_level["ERROR"] + by_level["CRITICAL"]`
                         * `error_rate`: `round(error_count / total_valid, 4)`（当 `total_valid == 0` 时为 `0.0`）
                         * `top_messages`: 取前 `top_n` 条最高频消息，按 `(-count, message)` 确定性排序，每项为 `{"message": msg, "count": cnt}`；`top_n == 0` 时为 `[]`
                         * `first_timestamp`: 过滤后首条记录的 `timestamp`（无记录时为 `None`）
                         * `last_timestamp`: 过滤后末条记录的 `timestamp`（无记录时为 `None`）
                    仅使用 Python 3.12 标准库。请仅输出一个完整的 ```python ... ``` 代码块，可直接覆写 `mini_logkit/stats.py`。
                """).strip(),
            },
            {
                "ref": "T3",
                "title": "实现 mini_logkit/cli.py 命令行与 JSON 输出入口",
                "kind": "code",
                "effort": "low",
                "priority": 3,
                "depends_on_refs": ["T1", "T2"],
                "read_files": [
                    "mini_logkit/__init__.py",
                    "mini_logkit/parser.py",
                    "mini_logkit/stats.py",
                    "mini_logkit/cli.py",
                ],
                "write_files": ["mini_logkit/cli.py"],
                "target_function": "parse_lines,summarize_records,build_parser,run_cli,main",
                "checks": "def build_parser\ndef run_cli\ndef main",
                "test_command": "python -m unittest tests/test_logkit.py -v",
                "prompt": textwrap.dedent("""\
                    实现 `mini_logkit/cli.py` 完整源码，调用 `mini_logkit.parser.parse_lines` 与 `mini_logkit.stats.summarize_records`：
                    1. `build_parser() -> argparse.ArgumentParser`：
                       - 可选位置参数 `input`（`nargs="?"`, `default="-"`，`"-"` 或省略时从标准输入读取）
                       - `--top`（`type=int`, `default=3`）
                       - `--level`（`type=str`, `default=None`）
                       - `--pretty`（`action="store_true"`）
                    2. `run_cli(argv: Optional[Sequence[str]] = None, stdin_text: Optional[str] = None) -> tuple[int, str, str]`：
                       - 使用 `build_parser().parse_args(argv)` 解析参数。
                       - 当 `args.input` 为 `None` 或 `"-"` 时：若 `stdin_text is not None` 则读取 `stdin_text.splitlines()`，否则读取 `sys.stdin.read().splitlines()`。
                       - 当 `args.input` 为文件路径时：按 UTF-8 读取文件行；若发生 `OSError`，返回 `(2, "", f"Error reading file: {exc}\\n")`。
                       - 调用 `parse_lines(lines)` 与 `summarize_records(records, malformed_count=malformed, top_n=args.top, level_filter=args.level)`；若发生 `ValueError`，返回 `(2, "", f"Invalid argument: {exc}\\n")`。
                       - 使用 `json.dumps(summary, ensure_ascii=False, indent=2 if args.pretty else None) + "\\n"` 输出 JSON 并返回 `(0, json_out, "")`。
                    3. `main(argv: Optional[Sequence[str]] = None) -> int`：
                       - 调用 `run_cli(argv)`，将非空 stdout/stderr 分别写入 `sys.stdout`/`sys.stderr`，返回退出码。
                    4. 保留 `if __name__ == "__main__": raise SystemExit(main())`。
                    仅使用 Python 3.12 标准库。请仅输出一个完整的 ```python ... ``` 代码块，可直接覆写 `mini_logkit/cli.py`。
                """).strip(),
            },
        ],
    }


EXPECTED_SYMBOLS_BY_REF = {
    "T1": ["LogRecord", "parse_line", "parse_lines"],
    "T2": ["summarize_records"],
    "T3": ["build_parser", "run_cli", "main"],
}


# ---------------------------------------------------------------------------
# 4. Pilot Controller Helpers
# ---------------------------------------------------------------------------

def wait_for_services(engine: Engine, timeout_sec: float = 10.0) -> tuple[dict[str, Any], bool]:
    """Wait until Engine.monitor discovers the local worker and optional decision endpoint."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        info = dict(engine.info)
        if info.get("online") and int(info.get("context") or 0) > 0:
            if engine.jev:
                return info, True
            # Allow a brief moment for judge health check right after model discover
            time.sleep(0.15)
            return dict(engine.info), bool(engine.jev)
        time.sleep(0.1)
    return dict(engine.info), bool(engine.jev)


def wait_for_task_completion(engine: Engine, task_id: int, timeout_sec: float = TASK_WAIT_TIMEOUT_SEC) -> dict[str, Any]:
    """Poll pilot SQLite DB until a task leaves queued/running."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        with engine.connect() as db:
            task = get_task(db, task_id)
        if task["status"] not in ("queued", "running"):
            return task
        time.sleep(0.2)
    raise TimeoutError(f"Task #{task_id} did not finish within {timeout_sec:.0f}s")


def refresh_task_context(engine: Engine, task_id: int, repo_dir: Path) -> dict[str, Any]:
    """Assemble fresh AST-sliced context from repo_dir and store it on a queued task."""
    with engine.connect() as db:
        task = get_task(db, task_id)
    assembled, meta = context_assembler.assemble_files(
        task["read_files"],
        target_functions=task["target_function"],
        base_dir=repo_dir,
    )
    norm = cache_manager.normalize_context(assembled)
    ctx_hash = cache_manager.context_hash(norm)
    with engine.connect(True) as db:
        db.execute(
            "UPDATE tasks SET context=?, context_hash=? WHERE id=? AND status='queued'",
            (norm, ctx_hash, task_id),
        )
    return {
        "files": list(meta["files"]),
        "chars": len(norm),
        "context_hash": ctx_hash,
        "extracted": bool(meta["extracted"]),
        "cache_hits": int(meta["cache_hits"]),
        "cache_misses": int(meta["cache_misses"]),
    }


def rewire_downstream_depends_on(engine: Engine, old_dep_ids: set[int], new_dep_id: int) -> list[int]:
    """When a Solver retry child task resolves a failed root task, rewire queued dependents."""
    rewired: list[int] = []
    with engine.connect(True) as db:
        rows = db.execute("SELECT id, depends_on FROM tasks WHERE status='queued'").fetchall()
        for row in rows:
            tid = int(row["id"])
            try:
                deps = json.loads(row["depends_on"] or "[]")
            except ValueError:
                deps = []
            if not isinstance(deps, list) or not deps:
                continue
            changed = False
            new_deps: list[int] = []
            for dep in deps:
                dep_int = int(dep)
                if dep_int in old_dep_ids:
                    changed = True
                    if new_dep_id not in new_deps:
                        new_deps.append(new_dep_id)
                elif dep_int not in new_deps:
                    new_deps.append(dep_int)
            if changed:
                db.execute(
                    "UPDATE tasks SET depends_on=? WHERE id=? AND status='queued'",
                    (json.dumps(new_deps), tid),
                )
                rewired.append(tid)
    return rewired


def update_attempt_test_counts(engine: Engine, root_id: int, attempt_no: int, passed: int, total: int) -> None:
    """Record real L2 unit-test counts on the latest attempt row so Loop Guard tracks test progress."""
    with engine.connect(True) as db:
        db.execute(
            """UPDATE attempts SET tests_passed=?, tests_total=?
               WHERE id = (
                   SELECT id FROM attempts WHERE task_id=? AND attempt_no=?
                   ORDER BY id DESC LIMIT 1
               )""",
            (max(0, int(passed)), max(0, int(total)), int(root_id), int(attempt_no)),
        )


def format_gate_failure_evidence(l1: dict[str, Any] | None, l2: dict[str, Any] | None, extract_err: str = "") -> str:
    """Build concise, high-signal failure evidence for Solver feedback."""
    if extract_err:
        return f"SyntaxError: {extract_err}"
    if l1 is not None and not l1["ok"]:
        details = [l1["summary"]]
        for v in l1.get("violations") or ():
            details.append(f"- [{v['type']}] {v['message']}")
        for err in l1.get("syntax_errors") or ():
            loc = f"{err['path']}:{err['line']}" if err.get("line") else err["path"]
            details.append(f"- SyntaxError at {loc}: {err['message']} ({err.get('text', '')})")
        return "\n".join(details)[:2000]
    if l2 is not None and not l2["ok"]:
        combined = ((l2.get("stderr") or "") + "\n" + (l2.get("stdout") or "")).strip()
        tail_lines = combined.splitlines()[-28:]
        excerpt = "\n".join(tail_lines)
        return f"{l2['summary']}\n{excerpt}"[:2400]
    return "门禁验证未通过"


def apply_code_to_worktree(wt_path: Path, write_files: list[str], code: str) -> Path:
    """Write extracted code strictly to the single declared target file inside wt_path."""
    if len(write_files) != 1:
        raise ValueError(f"Expected exactly 1 declared write_file, got {write_files!r}")
    rel = quality_gates.normalize_path(write_files[0])
    wt_root = wt_path.resolve()
    target = (wt_root / rel).resolve()
    try:
        target.relative_to(wt_root)
    except ValueError as exc:
        raise ValueError(f"Refusing write outside worktree: {target}") from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8", newline="\n")
    return target


# ---------------------------------------------------------------------------
# 5. Main End-to-End Pilot Execution
# ---------------------------------------------------------------------------

def run_pilot(worker="local", judge=None) -> dict[str, Any]:
    cfg, generation, decision = endpoints.local_run(worker, judge)
    mode = "async" if decision else "rules"
    wall_start = time.monotonic()
    started_at = utc_now()
    print("=== Synapse V2 Level 1 Mini-Project Autonomous Pilot ===", flush=True)

    with tempfile.TemporaryDirectory(prefix="synapse_pilot_l1_", ignore_cleanup_errors=True) as tmp_str:
        tmp_dir = Path(tmp_str)
        repo_dir = tmp_dir / "mini_logkit_repo"
        db_path = tmp_dir / "synapse_pilot.sqlite3"
        wt_root = tmp_dir / "worktrees"

        # Step 1: Scaffold isolated real Git repo with upfront protected acceptance tests
        initial_commit = init_scaffold_repo(repo_dir)
        print(f"[1/5] Initialized isolated Git repo at {repo_dir} (HEAD={initial_commit[:8]})", flush=True)

        # Verify protected acceptance tests fail against stubs upfront (real baseline!)
        baseline_l5 = quality_gates.run_test_gate(
            "L5", repo_dir, "python -m unittest discover -s tests -v", timeout=60
        )
        print(
            f"      Baseline stub test check: ok={baseline_l5['ok']} "
            f"({baseline_l5['passed_count']} passed, {baseline_l5['failed_count']} failed)",
            flush=True,
        )

        # Initialize isolated V2 Engine
        engine = Engine(db_path)
        with engine.connect(True) as db:
            endpoints.configure_engine(db, cfg, worker, judge, mode)
        engine.notify_providers_changed()
        engine.start()

        try:
            model_info, jev_online = wait_for_services(engine, timeout_sec=12.0)
            print(
                f"      Live services: model={model_info.get('id')} online={model_info.get('online')} "
                f"ctx={model_info.get('context')} | jev_online={jev_online}",
                flush=True,
            )
            if not model_info.get("online"):
                raise RuntimeError(
                    f"Local model is offline at {generation['url']}: {model_info.get('error')}"
                )

            # Step 2: Assemble T1 AST context, validate blueprint, import via Engine.import_plan
            context_assembler.clear_parse_cache()
            t1_assembled, t1_meta = context_assembler.assemble_files(
                ["mini_logkit/__init__.py", "mini_logkit/parser.py"],
                target_functions="LogRecord,parse_line,parse_lines",
                base_dir=repo_dir,
            )
            blueprint = build_blueprint(t1_assembled)
            validation = planner.validate_blueprint(blueprint)
            if not validation["ok"]:
                raise RuntimeError(f"Blueprint validation failed: {validation['errors']}")

            import_res = engine.import_plan(blueprint)
            initial_buffer = engine.buffer_status(project=PROJECT_NAME)
            ref_to_id = dict(import_res["ref_to_id"])
            order = list(validation["order"])
            print(
                f"[2/5] Imported Blueprint plan_id={import_res['plan_id']} order={order} "
                f"ref_to_id={ref_to_id} buffer(ready={initial_buffer['ready_count']}, "
                f"blocked={initial_buffer['blocked_count']})",
                flush=True,
            )

            # Record AST assembly metadata per ref
            ctx_meta_by_ref: dict[str, dict[str, Any]] = {
                "T1": {
                    "files": list(t1_meta["files"]),
                    "chars": len(t1_assembled),
                    "context_hash": cache_manager.context_hash(t1_assembled),
                    "extracted": bool(t1_meta["extracted"]),
                    "cache_hits": int(t1_meta["cache_hits"]),
                    "cache_misses": int(t1_meta["cache_misses"]),
                }
            }

            # Step 3: Run autonomous local DAG loop (T1 -> T2 -> T3)
            print("[3/5] Running autonomous local DAG loop (LOCAL_FIRST / single / async / low)...", flush=True)
            task_reports: list[dict[str, Any]] = []
            halted_by_escalation = False
            tasks_by_ref_spec = {spec["ref"]: spec for spec in blueprint["tasks"]}

            for step_idx, ref in enumerate(order):
                spec = tasks_by_ref_spec[ref]
                root_id = int(ref_to_id[ref])
                expected_syms = EXPECTED_SYMBOLS_BY_REF.get(ref, [])

                if halted_by_escalation:
                    task_reports.append({
                        "ref": ref,
                        "title": spec["title"],
                        "root_task_id": root_id,
                        "final_task_id": root_id,
                        "write_files": list(spec["write_files"]),
                        "read_files": list(spec["read_files"]),
                        "target_function": spec["target_function"],
                        "test_command": spec["test_command"],
                        "passed": False,
                        "pass_type": "blocked",
                        "local_attempts": 0,
                        "strategies_used": [],
                        "context_assembly": ctx_meta_by_ref.get(ref),
                        "attempts": [],
                        "merged": False,
                        "escalation": None,
                    })
                    print(f"      [{ref}] Blocked because upstream dependency escalated.", flush=True)
                    continue

                current_id = root_id
                chain_ids: set[int] = {root_id}
                attempt_logs: list[dict[str, Any]] = []
                strategies_used: list[str] = []
                step_passed = False
                step_merged = False
                step_escalation = None
                local_attempts = 0

                while True:
                    task = wait_for_task_completion(engine, current_id, timeout_sec=TASK_WAIT_TIMEOUT_SEC)
                    local_attempts += 1
                    strategy = task.get("strategy") or "direct"
                    strategies_used.append(strategy)

                    print(
                        f"      [{ref}] Attempt {local_attempts} (task #{current_id}, strategy={strategy}): "
                        f"status={task['status']} ms={task['ms']} tokens={task['tokens']} "
                        f"prompt_tok={task['prompt_tokens']} cached_tok={task['cached_tokens']}",
                        flush=True,
                    )

                    attempt_entry: dict[str, Any] = {
                        "task_id": current_id,
                        "attempt_no": int(task.get("attempt_no") or local_attempts),
                        "strategy": strategy,
                        "engine_status": task["status"],
                        "ms": int(task.get("ms") or 0),
                        "tokens": int(task.get("tokens") or 0),
                        "prompt_tokens": task.get("prompt_tokens"),
                        "cached_tokens": task.get("cached_tokens"),
                        "reason": task.get("reason") or "",
                        "engine_error": task.get("error") or "",
                        "l1_gate": None,
                        "l2_gate": None,
                        "solver_decision": None,
                    }

                    gate_passed = False
                    failure_evidence = ""

                    if task["status"] == "review":
                        code, extract_err = extract_python_code(task.get("output") or "", expected_syms)
                        if extract_err:
                            failure_evidence = format_gate_failure_evidence(None, None, extract_err=extract_err)
                            print(f"           Extraction failed: {extract_err}", flush=True)
                        else:
                            wt_info = workspace_iso.create_worktree(repo_dir, current_id, root_dir=wt_root)
                            wt_path = Path(wt_info["path"])
                            try:
                                apply_code_to_worktree(wt_path, task["write_files"], code)
                                l1 = quality_gates.run_l1_gate(wt_path, write_files=task["write_files"])
                                attempt_entry["l1_gate"] = {
                                    "ok": l1["ok"],
                                    "error_type": l1["error_type"],
                                    "summary": l1["summary"],
                                    "changed_files": l1["changed_files"],
                                    "checked_files": l1["checked_files"],
                                    "violations": l1["violations"],
                                    "syntax_errors": l1["syntax_errors"],
                                    "ms": l1["ms"],
                                }
                                print(f"           L1 Gate: {l1['summary']}", flush=True)

                                l2 = None
                                if l1["ok"]:
                                    l2 = quality_gates.run_test_gate(
                                        "L2", wt_path, task["test_command"], timeout=60
                                    )
                                    attempt_entry["l2_gate"] = {
                                        "ok": l2["ok"],
                                        "exit_code": l2["exit_code"],
                                        "timed_out": l2["timed_out"],
                                        "passed_count": l2["passed_count"],
                                        "failed_count": l2["failed_count"],
                                        "error_type": l2["error_type"],
                                        "summary": l2["summary"],
                                        "ms": l2["ms"],
                                    }
                                    print(f"           L2 Gate: {l2['summary']}", flush=True)
                                    total_tests = l2["passed_count"] + l2["failed_count"]
                                    update_attempt_test_counts(
                                        engine, root_id, attempt_entry["attempt_no"], l2["passed_count"], total_tests
                                    )

                                if l1["ok"] and l2 is not None and l2["ok"]:
                                    merge_res = workspace_iso.merge_worktree(
                                        repo_dir,
                                        current_id,
                                        root_dir=wt_root,
                                        commit_message=f"pilot({ref}): task #{current_id} [{strategy}]",
                                    )
                                    workspace_iso.cleanup_worktree(
                                        repo_dir, current_id, root_dir=wt_root, delete_branch=True
                                    )
                                    step_merged = bool(merge_res.get("merged"))
                                    gate_passed = True

                                    # If solved via retry child, rewire downstream queued tasks to depend on current_id
                                    if current_id != root_id:
                                        rewired = rewire_downstream_depends_on(engine, chain_ids - {current_id}, current_id)
                                        if rewired:
                                            print(f"           Rewired downstream DAG tasks {rewired} -> #{current_id}", flush=True)

                                    # Refresh AST-assembled context for the next DAG task BEFORE approving (unlocking) it!
                                    if step_idx + 1 < len(order):
                                        next_ref = order[step_idx + 1]
                                        next_id = int(ref_to_id[next_ref])
                                        ctx_meta_by_ref[next_ref] = refresh_task_context(engine, next_id, repo_dir)
                                        print(
                                            f"           Assembled AST context for {next_ref}: "
                                            f"{ctx_meta_by_ref[next_ref]['chars']} chars, "
                                            f"extracted={ctx_meta_by_ref[next_ref]['extracted']}, "
                                            f"parse_cache_hits={ctx_meta_by_ref[next_ref]['cache_hits']}",
                                            flush=True,
                                        )

                                    approve_evidence = f"{l1['summary']} | {l2['summary']}"
                                    engine.action(current_id, "approve", {"evidence": approve_evidence})
                                    attempt_entry["final_status"] = "passed"
                                    step_passed = True
                                    print(f"      [{ref}] APPROVED & MERGED (task #{current_id})", flush=True)
                                else:
                                    workspace_iso.cleanup_worktree(
                                        repo_dir, current_id, root_dir=wt_root, delete_branch=True
                                    )
                                    failure_evidence = format_gate_failure_evidence(l1, l2)
                            except Exception:
                                workspace_iso.cleanup_worktree(
                                    repo_dir, current_id, root_dir=wt_root, delete_branch=True
                                )
                                raise

                        if not gate_passed:
                            engine.action(current_id, "reject", {"evidence": failure_evidence})
                            attempt_entry["final_status"] = "failed"
                    else:
                        attempt_entry["final_status"] = task["status"]
                        failure_evidence = task.get("error") or f"status={task['status']}"

                    if gate_passed:
                        attempt_logs.append(attempt_entry)
                        break

                    # L1/L2 or engine failed -> invoke Synapse V2 Solver Engine!
                    solve_payload: dict[str, Any] = {}
                    if local_attempts >= MAX_LOCAL_ATTEMPTS_PER_TASK:
                        # Enforce pilot's 3-attempt local budget via BALANCED cap (max_local_attempts=3)
                        solve_payload["strategy_mode"] = "BALANCED"

                    solve_res = engine.action(current_id, "solve", solve_payload)
                    attempt_entry["solver_decision"] = {
                        "solver_action": solve_res.get("solver_action"),
                        "next_strategy": (solve_res.get("decision") or {}).get("strategy"),
                        "reason": (solve_res.get("decision") or {}).get("reason"),
                        "loop_detected": bool((solve_res.get("progress") or {}).get("loop_detected")),
                        "next_task_id": solve_res["id"] if solve_res.get("solver_action") == "retry" else None,
                    }
                    attempt_logs.append(attempt_entry)

                    if solve_res.get("solver_action") == "retry":
                        next_tid = int(solve_res["id"])
                        chain_ids.add(next_tid)
                        current_id = next_tid
                        print(
                            f"      [{ref}] Solver retry -> task #{next_tid} "
                            f"(strategy={solve_res['strategy']}, reason={attempt_entry['solver_decision']['reason']})",
                            flush=True,
                        )
                        continue

                    # Escalated (Loop Guard, Decomposition signal, or 3-attempt local cap)
                    esc = solve_res.get("escalation") or {}
                    step_escalation = {
                        "id": esc.get("id"),
                        "status": esc.get("status"),
                        "unblocks_count": solve_res.get("unblocks_count"),
                        "downstream_task_ids": solve_res.get("downstream_task_ids"),
                        "reason": attempt_entry["solver_decision"]["reason"],
                        "loop_detected": attempt_entry["solver_decision"]["loop_detected"],
                    }
                    halted_by_escalation = True
                    print(
                        f"      [{ref}] ESCALATED (esc #{esc.get('id')}, "
                        f"unblocks={solve_res.get('unblocks_count')}): {step_escalation['reason']}",
                        flush=True,
                    )
                    break

                pass_type = (
                    "first_pass"
                    if (step_passed and local_attempts == 1)
                    else ("repaired_pass" if step_passed else "escalated")
                )
                task_reports.append({
                    "ref": ref,
                    "title": spec["title"],
                    "root_task_id": root_id,
                    "final_task_id": current_id,
                    "write_files": list(spec["write_files"]),
                    "read_files": list(spec["read_files"]),
                    "target_function": spec["target_function"],
                    "test_command": spec["test_command"],
                    "passed": step_passed,
                    "pass_type": pass_type,
                    "local_attempts": local_attempts,
                    "strategies_used": strategies_used,
                    "context_assembly": ctx_meta_by_ref.get(ref),
                    "attempts": attempt_logs,
                    "merged": step_merged,
                    "escalation": step_escalation,
                })

            # Step 4: L5 Full Regression Test, Protected Test Audit, Recovery Check, Analytics & Export
            print("[4/5] Running L5 full regression gate on merged main repo...", flush=True)
            l5 = quality_gates.run_test_gate(
                "L5", repo_dir, "python -m unittest discover -s tests -v", timeout=90
            )
            print(f"      L5 Gate: {l5['summary']}", flush=True)

            tests_diff = _run_git(repo_dir, ["diff", f"{initial_commit}..HEAD", "--", "tests"])
            protected_tests_intact = tests_diff == ""
            final_commit = _run_git(repo_dir, ["rev-parse", "HEAD"])
            changed_since_scaffold = _run_git(
                repo_dir, ["diff", "--name-only", f"{initial_commit}..HEAD"]
            ).splitlines()
            changed_since_scaffold = [p.strip() for p in changed_since_scaffold if p.strip()]

            with engine.connect(True) as db:
                recovery_check = quality_gates.recover_workspace(
                    db, worktrees_dir=wt_root, repo_dir=repo_dir, prune_orphans=False
                )

            final_buffer = engine.buffer_status(project=PROJECT_NAME)
            wall_time_ms = round((time.monotonic() - wall_start) * 1000)

            # Aggregate summary metrics strictly from real observed execution
            tasks_total = len(task_reports)
            tasks_passed = sum(1 for r in task_reports if r["passed"])
            first_pass_count = sum(1 for r in task_reports if r["pass_type"] == "first_pass")
            repaired_pass_count = sum(1 for r in task_reports if r["pass_type"] == "repaired_pass")
            escalated_count = sum(1 for r in task_reports if r["pass_type"] == "escalated")
            blocked_count = sum(1 for r in task_reports if r["pass_type"] == "blocked")
            total_local_attempts = sum(r["local_attempts"] for r in task_reports)

            all_attempts = [a for r in task_reports for a in r["attempts"]]
            total_model_ms = sum(int(a["ms"] or 0) for a in all_attempts)
            total_tokens = sum(int(a["tokens"] or 0) for a in all_attempts)
            prompt_tok_samples = [
                int(a["prompt_tokens"]) for a in all_attempts if isinstance(a.get("prompt_tokens"), int)
            ]
            cached_tok_samples = [
                int(a["cached_tokens"]) for a in all_attempts if isinstance(a.get("cached_tokens"), int)
            ]
            total_prompt_tokens = sum(prompt_tok_samples)
            total_cached_tokens = sum(cached_tok_samples)
            kv_cache_hit_rate = (
                round(total_cached_tokens / total_prompt_tokens, 4) if total_prompt_tokens > 0 else None
            )

            # Flush telemetry & compute full V2 analytics + JSON export
            analytics_pre = engine.analytics({"project": PROJECT_NAME})
            remote_worker_calls = int(
                (analytics_pre.get("overview", {}).get("high_end_ai_calls") or {}).get("remote_worker_calls") or 0
            )
            total_escalations = int(analytics_pre.get("solver", {}).get("escalation_count") or 0)
            high_end_planning_units = 1
            total_high_end_calls = high_end_planning_units + total_escalations + remote_worker_calls
            real_hie = round(tasks_passed / total_high_end_calls, 4) if total_high_end_calls > 0 else None

            summary_metrics = {
                "tasks_total": tasks_total,
                "tasks_passed": tasks_passed,
                "first_pass_count": first_pass_count,
                "repaired_pass_count": repaired_pass_count,
                "escalated_count": escalated_count,
                "blocked_count": blocked_count,
                "total_local_attempts": total_local_attempts,
                "total_escalations": total_escalations,
                "wall_time_ms": wall_time_ms,
                "wall_time_sec": round(wall_time_ms / 1000.0, 2),
                "total_model_ms": total_model_ms,
                "total_tokens": total_tokens,
                "total_prompt_tokens": total_prompt_tokens,
                "total_cached_tokens": total_cached_tokens,
                "kv_cache_hit_rate": kv_cache_hit_rate,
                "l5_passed": bool(l5["ok"]),
                "l5_tests_passed": l5["passed_count"],
                "l5_tests_failed": l5["failed_count"],
                "protected_tests_intact": protected_tests_intact,
                "hie": {
                    "verified_tasks": tasks_passed,
                    "high_end_ai_planning_units": high_end_planning_units,
                    "high_end_ai_escalations": total_escalations,
                    "remote_worker_calls": remote_worker_calls,
                    "total_high_end_ai_calls": total_high_end_calls,
                    "real_hie": real_hie,
                    "formula": "verified_tasks / (1 planning_blueprint + escalations + remote_worker_calls)",
                },
            }

            with engine.connect(True) as db:
                experiment_record = telemetry.save_experiment(
                    db,
                    name="pilot_level1_mini_logkit",
                    kind="autonomous_pilot_l1",
                    payload=summary_metrics,
                    summary=(
                        f"Level 1 Pilot: {tasks_passed}/{tasks_total} passed "
                        f"(first_pass={first_pass_count}, repaired={repaired_pass_count}, "
                        f"attempts={total_local_attempts}, escalations={total_escalations}, "
                        f"L5={'PASS' if l5['ok'] else 'FAIL'}, HIE={real_hie})"
                    ),
                )

            analytics = engine.analytics({"project": PROJECT_NAME})
            export_mime, export_filename, export_bytes = engine.export_analytics(
                "json", {"project": PROJECT_NAME}
            )
            exported_telemetry = json.loads(export_bytes.decode("utf-8"))
            recent_events = engine.recent_events(limit=100)
            escalations_list = engine.list_escalations(project=PROJECT_NAME)

            report: dict[str, Any] = {
                "pilot_meta": {
                    "name": "level1_mini_logkit_autonomous_pilot",
                    "project": PROJECT_NAME,
                    "started_at": started_at,
                    "finished_at": utc_now(),
                    "wall_time_ms": wall_time_ms,
                    "wall_time_sec": round(wall_time_ms / 1000.0, 2),
                    "config": {
                        "strategy_mode": "LOCAL_FIRST",
                        "pool_mode": "single",
                        "mode": mode,
                        "effort": "low",
                        "max_local_attempts_per_task": MAX_LOCAL_ATTEMPTS_PER_TASK,
                    },
                    "runtime_services": {
                        "model": model_info,
                        "jev_online": jev_online,
                        "judge_url": decision["url"] if decision else "",
                    },
                    "workspace": {
                        "isolated_temp_repo": True,
                        "isolated_temp_db": True,
                        "initial_commit": initial_commit,
                        "final_commit": final_commit,
                        "changed_files_since_scaffold": changed_since_scaffold,
                        "protected_tests_intact": protected_tests_intact,
                    },
                },
                "baseline_stub_gate": {
                    "ok": baseline_l5["ok"],
                    "passed_count": baseline_l5["passed_count"],
                    "failed_count": baseline_l5["failed_count"],
                    "summary": baseline_l5["summary"],
                    "ms": baseline_l5["ms"],
                },
                "blueprint": {
                    "project": blueprint["project"],
                    "version": blueprint["version"],
                    "level": blueprint["level"],
                    "title": blueprint["title"],
                    "validation": validation,
                    "import_result": import_res,
                    "initial_buffer_status": initial_buffer,
                    "final_buffer_status": final_buffer,
                },
                "tasks": task_reports,
                "l5_regression_gate": {
                    "command": "python -m unittest discover -s tests -v",
                    "ok": l5["ok"],
                    "exit_code": l5["exit_code"],
                    "timed_out": l5["timed_out"],
                    "passed_count": l5["passed_count"],
                    "failed_count": l5["failed_count"],
                    "error_type": l5["error_type"],
                    "summary": l5["summary"],
                    "ms": l5["ms"],
                },
                "recovery_check": recovery_check,
                "summary_metrics": summary_metrics,
                "experiment_record": experiment_record,
                "escalations": escalations_list,
                "events": recent_events,
                "analytics": analytics,
                "exported_telemetry": {
                    "mime_type": export_mime,
                    "filename": export_filename,
                    "payload": exported_telemetry,
                },
            }

            REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
            REPORT_PATH.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            print(f"[5/5] Wrote honest pilot report to {REPORT_PATH}", flush=True)
            print(
                f"      RESULT: {tasks_passed}/{tasks_total} tasks passed "
                f"(first_pass={first_pass_count}, repaired={repaired_pass_count}, "
                f"local_attempts={total_local_attempts}, escalations={total_escalations}) | "
                f"L5={'PASS' if l5['ok'] else 'FAIL'} ({l5['passed_count']} passed, {l5['failed_count']} failed) | "
                f"wall={summary_metrics['wall_time_sec']}s | tokens={total_tokens} "
                f"(prompt={total_prompt_tokens}, cached={total_cached_tokens}) | "
                f"HIE={real_hie}",
                flush=True,
            )
            return report
        finally:
            engine.stop(timeout=10)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run pilot on the selected loopback endpoints")
    parser.add_argument("--worker", default="local", help="本机生成端点 ID")
    parser.add_argument("--judge", help="可选本机决策端点 ID，省略时使用 Python 规则")
    args = parser.parse_args()
    run_pilot(args.worker, args.judge)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
