"""Reproducible controlled experiments EXP-001 & EXP-002 for Synapse V2.1.

EXP-001 (High-End AI Amplification):
  Group A (Control): Cloud high-end model (explicitly selected provider) handles
    planning + all 5 implementation tasks + error-guided repairs end-to-end.
  Group B (Experiment): Cloud high-end model performs 1 planning call only, then
    Python Controller + local model execute all 5 tasks in isolated Git worktrees
    with AST context assembly, L1/L2 gates, and Solver multi-strategy repair
    (escalating to cloud ONLY if local exhausts all attempts).
  Both groups are graded against the exact same 18 protected L5 unit tests.

EXP-002 (Does Jev Improve Autonomous Development?):
  Strictly controlled variables: identical 10-task implicit engineering suite (zero
  explicit kind keywords in prefix), identical local model, effort="auto"
  (adaptive thinking budget), identical deterministic objective verification, identical
  Solver retry loop (max 2 local attempts before escalation), identical hardware.
  Arms:
    - Group A (Control): `rules` (Pure Python rule scheduling, no Jev)
    - Group B (Experiment): `async` (Python + classifier adaptive async scheduling)
    - Group B-sync (Reference): `sync` (Python + classifier sync scheduling, no cold-start miss)

All results are persisted to:
  - .synapse/exp001_report.json
  - .synapse/exp002_report.json
  - .synapse/tasks.sqlite3 (`experiments` table via telemetry.save_experiment)
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)

import argparse
import hashlib
import itertools
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import experiments.benchmarks.compare as compare
import experiments.benchmarks.pilot_level1 as pilot_level1
import experiments.common.config as endpoints
import synapse_core.context.assembler as context_assembler
import synapse_core.core.engine as engine_mod
import synapse_core.execution.worktree as workspace_iso
import synapse_core.providers.adapter as adapter_mod
import synapse_core.solver as solver
import synapse_core.solver.planner as planner
import synapse_core.telemetry.telemetry_core as telemetry
import synapse_core.verification.gates as quality_gates
from synapse_core.common import get_repo_root, utc_now

ROOT = get_repo_root()
LIVE_DB = endpoints.DATA / "tasks.sqlite3"
EXP001_OUT = endpoints.DATA / "exp001_report.json"
EXP002_OUT = endpoints.DATA / "exp002_report.json"

MAX_LOCAL_ATTEMPTS_EXP001 = 3
MAX_CLOUD_ATTEMPTS_EXP001 = 3
MAX_LOCAL_ATTEMPTS_EXP002 = 2


_WT_SEQ = itertools.count(1001)


# =============================================================================
# EXP-001: Isolated mini_taskflow project (5 modules, 18 protected L5 tests)
# =============================================================================

TASKFLOW_INIT = '''"""mini_taskflow: lightweight DAG workflow toolkit (EXP-001 benchmark project)."""
'''

TASKFLOW_SCHEMA_STUB = '''"""Task specification normalization and validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TaskSpec:
    id: str
    title: str
    priority: int = 0
    depends_on: list[str] = field(default_factory=list)
    timeout_s: float = 30.0
    tags: list[str] = field(default_factory=list)


def normalize_task(raw: dict[str, Any]) -> TaskSpec:
    """Validate and normalize a raw task dictionary into a TaskSpec.

    Requirements:
    - raw must be a dict.
    - id: required non-empty stripped string (no whitespace inside).
    - title: optional stripped string; defaults to id if empty/missing.
    - priority: int (not bool) clamped/validated in [-5, 10]; raise ValueError if out of range or wrong type.
    - depends_on: optional list/tuple of non-empty stripped task IDs, deduplicated preserving order;
      cannot contain self id (raise ValueError).
    - timeout_s: int/float (not bool) > 0; default 30.0; raise ValueError otherwise.
    - tags: optional list/tuple of non-empty stripped lowercase strings, deduplicated preserving order.
    """
    raise NotImplementedError
'''

TASKFLOW_DAG_STUB = '''"""Deterministic Kahn topological sort and transitive downstream lookup."""

from __future__ import annotations

from typing import Iterable, Sequence

from taskflow.schema import TaskSpec


def topo_sort(specs: Sequence[TaskSpec]) -> list[str]:
    """Return deterministic lexicographical Kahn topological order of task IDs.

    Requirements:
    - Raise ValueError on duplicate task IDs.
    - Raise ValueError if any depends_on references an unknown task ID.
    - Raise ValueError if a dependency cycle exists (include 'cycle' or '环' in message).
    - When multiple tasks are ready simultaneously, always pick the lexicographically smallest ID.
    """
    raise NotImplementedError


def downstream_dependents(specs: Sequence[TaskSpec], root_ids: Iterable[str]) -> list[str]:
    """Return sorted unique list of all task IDs transitively depending on any ID in root_ids.

    Requirements:
    - Exclude IDs that are already in root_ids themselves.
    - Ignore unknown root_ids cleanly.
    """
    raise NotImplementedError
'''

TASKFLOW_RETRY_STUB = '''"""Exponential backoff calculator and deterministic retry policy."""

from __future__ import annotations

from typing import Any

NON_RETRYABLE_ERRORS = frozenset({"syntax", "permission", "security"})


def compute_backoff_ms(attempt: int, base_ms: int = 100, max_ms: int = 5000) -> int:
    """Compute bounded exponential backoff in milliseconds.

    Requirements:
    - attempt must be int (not bool) >= 1, else raise ValueError.
    - base_ms must be int (not bool) > 0, else raise ValueError.
    - max_ms must be int (not bool) >= base_ms, else raise ValueError.
    - Return min(max_ms, base_ms * (2 ** (attempt - 1))).
    """
    raise NotImplementedError


def next_retry_decision(
    attempt: int,
    max_attempts: int,
    error_type: str,
    *,
    cancelled: bool = False,
    base_ms: int = 100,
    max_ms: int = 5000,
) -> dict[str, Any]:
    """Decide next action after a failed attempt.

    Requirements:
    - Validate attempt >= 1 and max_attempts >= 1 (int, not bool), else raise ValueError.
    - If cancelled is True: return {"action": "cancelled", "delay_ms": 0, "reason": "cancelled"}.
    - Normalize error_type = str(error_type or "").strip().lower().
    - If error_type in NON_RETRYABLE_ERRORS:
        return {"action": "escalate", "delay_ms": 0, "reason": f"non_retryable:{error_type}"}.
    - If attempt >= max_attempts:
        return {"action": "escalate", "delay_ms": 0, "reason": "max_attempts_exhausted"}.
    - Otherwise:
        return {"action": "retry", "delay_ms": compute_backoff_ms(attempt, base_ms, max_ms), "reason": "transient_retry"}.
    """
    raise NotImplementedError
'''

TASKFLOW_STORE_STUB = '''"""In-memory and JSON file task state store."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class TaskStore:
    """Simple task execution state store with JSON snapshot save/load."""

    def __init__(self) -> None:
        self._records: dict[str, dict[str, Any]] = {}

    def put(self, task_id: str, status: str, *, attempts: int = 0, result: Any = None, error: str = "") -> dict[str, Any]:
        """Insert or update a task state record and return a shallow copy.

        Requirements:
        - task_id and status must be non-empty stripped strings (else raise ValueError).
        - attempts must be int >= 0 (not bool).
        - Store {"id": task_id, "status": status, "attempts": attempts, "result": result, "error": str(error or "")}.
        """
        raise NotImplementedError

    def get(self, task_id: str) -> dict[str, Any] | None:
        """Return a copy of the stored record for task_id, or None if absent."""
        raise NotImplementedError

    def list_by_status(self, status: str | None = None) -> list[dict[str, Any]]:
        """Return records sorted by task id; filter by status if status is not None."""
        raise NotImplementedError

    def save_json(self, path: str | Path) -> Path:
        """Write all records as UTF-8 JSON object {"records": {...}} to path, creating parent dirs."""
        raise NotImplementedError

    @classmethod
    def load_json(cls, path: str | Path) -> "TaskStore":
        """Load a TaskStore from a JSON file written by save_json."""
        raise NotImplementedError
'''

TASKFLOW_RUNNER_STUB = '''"""End-to-end DAG workflow runner combining schema, dag, retry, and store."""

from __future__ import annotations

from typing import Any, Callable, Sequence

from taskflow.dag import topo_sort
from taskflow.retry import next_retry_decision
from taskflow.schema import TaskSpec, normalize_task
from taskflow.store import TaskStore


def run_workflow(
    raw_specs: Sequence[TaskSpec | dict[str, Any]],
    handler: Callable[[TaskSpec, int], Any],
    *,
    store: TaskStore | None = None,
    max_attempts: int = 2,
    base_ms: int = 100,
) -> dict[str, Any]:
    """Execute workflow specs in deterministic topological order with retry and failure blocking.

    Requirements:
    - Convert dict items via normalize_task; accept existing TaskSpec instances directly.
    - Compute execution order with topo_sort(specs).
    - Use provided store or create a new TaskStore().
    - For each task in order:
      * If any dependency's status in store is not "passed", mark task as "blocked"
        (attempts=0, error="dependency_failed") without calling handler.
      * Otherwise invoke handler(spec, attempt_no) for attempt_no = 1..max_attempts.
      * If handler returns normally, store status="passed", attempts=attempt_no, result=val, error="".
      * If handler raises an exception:
        - Determine error_type = getattr(exc, "error_type", "") or ("syntax" if isinstance(exc, SyntaxError) else "runtime").
        - Call next_retry_decision(attempt_no, max_attempts, error_type, base_ms=base_ms).
        - If decision["action"] == "retry", continue to next attempt (do NOT actually time.sleep).
        - Otherwise store status="failed", attempts=attempt_no, error=str(exc) and stop retrying this task.
    - Return dict:
      {
        "order": order,
        "passed": <list of passed task ids in order>,
        "failed": <list of failed task ids in order>,
        "blocked": <list of blocked task ids in order>,
        "attempts_total": <sum of attempts across all tasks>,
        "results": {task_id: store.get(task_id) for task_id in order},
      }
    """
    raise NotImplementedError
'''

TASKFLOW_PROTECTED_TESTS = '''"""Protected L5 acceptance test suite for mini_taskflow (18 tests)."""

import tempfile
import unittest
from pathlib import Path

from taskflow.dag import downstream_dependents, topo_sort
from taskflow.retry import compute_backoff_ms, next_retry_decision
from taskflow.runner import run_workflow
from taskflow.schema import TaskSpec, normalize_task
from taskflow.store import TaskStore


class TestSchema(unittest.TestCase):
    def test_normalize_valid_defaults_and_dedup(self):
        spec = normalize_task({
            "id": " T1 ",
            "priority": 3,
            "depends_on": ["T0", " T0 ", "T2"],
            "tags": [" Core ", "core", "API"],
        })
        self.assertIsInstance(spec, TaskSpec)
        self.assertEqual(spec.id, "T1")
        self.assertEqual(spec.title, "T1")
        self.assertEqual(spec.priority, 3)
        self.assertEqual(spec.depends_on, ["T0", "T2"])
        self.assertEqual(spec.timeout_s, 30.0)
        self.assertEqual(spec.tags, ["core", "api"])

    def test_normalize_rejects_bad_id_and_self_dep(self):
        with self.assertRaises(ValueError):
            normalize_task({"id": ""})
        with self.assertRaises(ValueError):
            normalize_task({"id": "bad id"})
        with self.assertRaises(ValueError):
            normalize_task({"id": "T1", "depends_on": ["T1"]})

    def test_normalize_rejects_bad_priority_and_timeout(self):
        with self.assertRaises(ValueError):
            normalize_task({"id": "T1", "priority": True})
        with self.assertRaises(ValueError):
            normalize_task({"id": "T1", "priority": 11})
        with self.assertRaises(ValueError):
            normalize_task({"id": "T1", "timeout_s": 0})
        with self.assertRaises(ValueError):
            normalize_task({"id": "T1", "timeout_s": False})


class TestDag(unittest.TestCase):
    def test_topo_sort_lexicographical(self):
        specs = [
            TaskSpec(id="C", title="C", depends_on=["A"]),
            TaskSpec(id="B", title="B", depends_on=[]),
            TaskSpec(id="A", title="A", depends_on=[]),
            TaskSpec(id="D", title="D", depends_on=["B", "C"]),
        ]
        self.assertEqual(topo_sort(specs), ["A", "B", "C", "D"])

    def test_topo_sort_detects_unknown_and_duplicate(self):
        with self.assertRaises(ValueError):
            topo_sort([TaskSpec(id="A", title="A", depends_on=["MISSING"])])
        with self.assertRaises(ValueError):
            topo_sort([TaskSpec(id="A", title="A"), TaskSpec(id="A", title="A2")])

    def test_topo_sort_detects_cycle(self):
        specs = [
            TaskSpec(id="A", title="A", depends_on=["B"]),
            TaskSpec(id="B", title="B", depends_on=["A"]),
        ]
        with self.assertRaises(ValueError):
            topo_sort(specs)

    def test_downstream_dependents_transitive(self):
        specs = [
            TaskSpec(id="A", title="A"),
            TaskSpec(id="B", title="B", depends_on=["A"]),
            TaskSpec(id="C", title="C", depends_on=["B"]),
            TaskSpec(id="D", title="D"),
        ]
        self.assertEqual(downstream_dependents(specs, ["A"]), ["B", "C"])
        self.assertEqual(downstream_dependents(specs, ["UNKNOWN"]), [])


class TestRetry(unittest.TestCase):
    def test_compute_backoff_exponential_and_cap(self):
        self.assertEqual(compute_backoff_ms(1, 100, 500), 100)
        self.assertEqual(compute_backoff_ms(2, 100, 500), 200)
        self.assertEqual(compute_backoff_ms(3, 100, 500), 400)
        self.assertEqual(compute_backoff_ms(4, 100, 500), 500)

    def test_compute_backoff_validation(self):
        with self.assertRaises(ValueError):
            compute_backoff_ms(0)
        with self.assertRaises(ValueError):
            compute_backoff_ms(True)
        with self.assertRaises(ValueError):
            compute_backoff_ms(1, base_ms=0)
        with self.assertRaises(ValueError):
            compute_backoff_ms(1, base_ms=500, max_ms=100)

    def test_next_retry_decision_paths(self):
        r1 = next_retry_decision(1, 3, "runtime", base_ms=100, max_ms=1000)
        self.assertEqual(r1["action"], "retry")
        self.assertEqual(r1["delay_ms"], 100)
        r2 = next_retry_decision(3, 3, "runtime")
        self.assertEqual(r2["action"], "escalate")
        r3 = next_retry_decision(1, 3, "SYNTAX")
        self.assertEqual(r3["action"], "escalate")
        r4 = next_retry_decision(1, 3, "runtime", cancelled=True)
        self.assertEqual(r4["action"], "cancelled")
        self.assertEqual(r4["delay_ms"], 0)


class TestStore(unittest.TestCase):
    def test_put_get_list_and_defensive_copy(self):
        st = TaskStore()
        rec = st.put("B", "passed", attempts=1, result={"x": 1})
        rec["status"] = "mutated"
        self.assertEqual(st.get("B")["status"], "passed")
        st.put("A", "failed", attempts=2, error="boom")
        self.assertEqual([r["id"] for r in st.list_by_status()], ["A", "B"])
        self.assertEqual([r["id"] for r in st.list_by_status("failed")], ["A"])
        self.assertIsNone(st.get("NOPE"))

    def test_store_validation(self):
        st = TaskStore()
        with self.assertRaises(ValueError):
            st.put("", "passed")
        with self.assertRaises(ValueError):
            st.put("A", "passed", attempts=-1)
        with self.assertRaises(ValueError):
            st.put("A", "passed", attempts=True)

    def test_store_save_and_load_json(self):
        st = TaskStore()
        st.put("T1", "passed", attempts=1, result=42)
        st.put("T2", "blocked", attempts=0, error="dependency_failed")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "state.json"
            st.save_json(p)
            loaded = TaskStore.load_json(p)
        self.assertEqual(loaded.get("T1")["result"], 42)
        self.assertEqual(loaded.get("T2")["status"], "blocked")


class TestRunner(unittest.TestCase):
    def test_runner_happy_path_and_dict_input(self):
        seen = []
        def handler(spec, attempt):
            seen.append((spec.id, attempt))
            return f"ok:{spec.id}"
        res = run_workflow(
            [{"id": "T2", "depends_on": ["T1"]}, {"id": "T1"}],
            handler,
            max_attempts=2,
        )
        self.assertEqual(res["order"], ["T1", "T2"])
        self.assertEqual(res["passed"], ["T1", "T2"])
        self.assertEqual(res["failed"], [])
        self.assertEqual(res["blocked"], [])
        self.assertEqual(res["attempts_total"], 2)
        self.assertEqual(seen, [("T1", 1), ("T2", 1)])

    def test_runner_transient_retry_then_pass(self):
        calls = {"T1": 0}
        def handler(spec, attempt):
            calls[spec.id] += 1
            if attempt == 1:
                raise RuntimeError("transient glitch")
            return "recovered"
        res = run_workflow([{"id": "T1"}], handler, max_attempts=3)
        self.assertEqual(res["passed"], ["T1"])
        self.assertEqual(res["attempts_total"], 2)
        self.assertEqual(res["results"]["T1"]["result"], "recovered")

    def test_runner_failure_blocks_downstream(self):
        ran = []
        def handler(spec, attempt):
            ran.append(spec.id)
            if spec.id == "T1":
                raise RuntimeError("hard fail")
            return "ok"
        res = run_workflow(
            [{"id": "T1"}, {"id": "T2", "depends_on": ["T1"]}, {"id": "T3"}],
            handler,
            max_attempts=2,
        )
        self.assertEqual(res["failed"], ["T1"])
        self.assertEqual(res["blocked"], ["T2"])
        self.assertEqual(res["passed"], ["T3"])
        self.assertNotIn("T2", ran)

    def test_runner_non_retryable_syntax_stops_immediately(self):
        calls = {"n": 0}
        def handler(spec, attempt):
            calls["n"] += 1
            raise SyntaxError("bad syntax")
        res = run_workflow([{"id": "T1"}], handler, max_attempts=5)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(res["failed"], ["T1"])

    def test_runner_persists_into_supplied_store(self):
        store = TaskStore()
        run_workflow([{"id": "T1"}], lambda s, a: 99, store=store)
        self.assertEqual(store.get("T1")["result"], 99)


if __name__ == "__main__":
    unittest.main()
'''


def init_taskflow_repo(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    files = {
        ".gitignore": "__pycache__/\n*.pyc\n.synapse/\n",
        "taskflow/__init__.py": TASKFLOW_INIT,
        "taskflow/schema.py": TASKFLOW_SCHEMA_STUB,
        "taskflow/dag.py": TASKFLOW_DAG_STUB,
        "taskflow/retry.py": TASKFLOW_RETRY_STUB,
        "taskflow/store.py": TASKFLOW_STORE_STUB,
        "taskflow/runner.py": TASKFLOW_RUNNER_STUB,
        "tests/__init__.py": "",
        "tests/test_taskflow.py": TASKFLOW_PROTECTED_TESTS,
    }
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    workspace_iso.run_git(repo_dir, ["init"])
    workspace_iso.run_git(repo_dir, ["config", "user.email", "exp001@synapse.local"])
    workspace_iso.run_git(repo_dir, ["config", "user.name", "Synapse EXP-001"])
    workspace_iso.run_git(repo_dir, ["add", "."])
    workspace_iso.run_git(repo_dir, ["commit", "-m", "chore: scaffold mini_taskflow"])
    commit = workspace_iso.run_git(repo_dir, ["rev-parse", "HEAD"])
    test_sha = hashlib.sha256((repo_dir / "tests/test_taskflow.py").read_bytes()).hexdigest()
    return commit, test_sha


def taskflow_blueprint(plan_guidance: str = "") -> dict[str, Any]:
    note = f"\n\n架构师规划指引：\n{plan_guidance.strip()}" if plan_guidance.strip() else ""
    return {
        "project": "mini_taskflow_exp001",
        "version": "1.0.0",
        "level": "L1",
        "title": "mini_taskflow DAG 工作流引擎（EXP-001 对照工程）",
        "architecture_summary": "5 模块轻量 Python 标准库工作流包，含 18 项受保护 L5 验收测试。",
        "risk_map": {"protected_paths": ["tests/test_taskflow.py"]},
        "tasks": [
            {
                "ref": "T1",
                "title": "实现 taskflow/schema.py 任务规范校验与归一化",
                "kind": "code",
                "complexity": "low",
                "depends_on_refs": [],
                "read_files": ["taskflow/schema.py"],
                "write_files": ["taskflow/schema.py"],
                "target_function": "TaskSpec,normalize_task",
                "test_command": "python -m unittest tests.test_taskflow.TestSchema -v",
                "checks": ["class TaskSpec", "def normalize_task"],
                "prompt": (
                    "完整实现 taskflow/schema.py（保留 TaskSpec dataclass 与 normalize_task 签名），"
                    "严格满足 docstring 中全部字段校验、bool 类型拒绝、自依赖检测与去重保序规则。"
                    "只输出完整可运行的 Python 源码（可用单个 ```python 代码块），不要修改其他文件。"
                    + note
                ),
            },
            {
                "ref": "T2",
                "title": "实现 taskflow/dag.py 确定性拓扑排序与下游依赖检索",
                "kind": "code",
                "complexity": "medium",
                "depends_on_refs": ["T1"],
                "read_files": ["taskflow/schema.py", "taskflow/dag.py"],
                "write_files": ["taskflow/dag.py"],
                "target_function": "topo_sort,downstream_dependents",
                "test_command": "python -m unittest tests.test_taskflow.TestDag -v",
                "checks": ["def topo_sort", "def downstream_dependents"],
                "prompt": (
                    "完整实现 taskflow/dag.py 的 topo_sort 与 downstream_dependents，"
                    "严格满足字典序 Kahn 排序（可用 heapq）、重复 ID/未知依赖/环检测抛 ValueError，以及传递下游依赖排除自身并排序。"
                    "只输出 taskflow/dag.py 的完整 Python 源码。"
                    + note
                ),
            },
            {
                "ref": "T3",
                "title": "实现 taskflow/retry.py 指数退避与重试决策状态机",
                "kind": "code",
                "complexity": "low",
                "depends_on_refs": [],
                "read_files": ["taskflow/retry.py"],
                "write_files": ["taskflow/retry.py"],
                "target_function": "compute_backoff_ms,next_retry_decision",
                "test_command": "python -m unittest tests.test_taskflow.TestRetry -v",
                "checks": ["def compute_backoff_ms", "def next_retry_decision"],
                "prompt": (
                    "完整实现 taskflow/retry.py 的 NON_RETRYABLE_ERRORS、compute_backoff_ms 与 next_retry_decision，"
                    "严格满足参数校验（含拒绝 bool）、指数退避上限裁剪、cancelled/non_retryable/max_attempts_exhausted/transient_retry 返回字典。"
                    "只输出 taskflow/retry.py 的完整 Python 源码。"
                    + note
                ),
            },
            {
                "ref": "T4",
                "title": "实现 taskflow/store.py 任务状态内存与 JSON 持久化存储",
                "kind": "code",
                "complexity": "low",
                "depends_on_refs": [],
                "read_files": ["taskflow/store.py"],
                "write_files": ["taskflow/store.py"],
                "target_function": "TaskStore",
                "test_command": "python -m unittest tests.test_taskflow.TestStore -v",
                "checks": ["class TaskStore", "def save_json", "def load_json"],
                "prompt": (
                    "完整实现 taskflow/store.py 的 TaskStore（put/get/list_by_status/save_json/load_json），"
                    "严格满足参数校验（含拒绝 bool/负 attempts）、防御性浅拷贝返回、按 id 排序、以及 JSON 读写与自动建父目录。"
                    "只输出 taskflow/store.py 的完整 Python 源码。"
                    + note
                ),
            },
            {
                "ref": "T5",
                "title": "实现 taskflow/runner.py 端到端 DAG 执行器",
                "kind": "code",
                "complexity": "medium",
                "depends_on_refs": ["T1", "T2", "T3", "T4"],
                "read_files": [
                    "taskflow/schema.py",
                    "taskflow/dag.py",
                    "taskflow/retry.py",
                    "taskflow/store.py",
                    "taskflow/runner.py",
                ],
                "write_files": ["taskflow/runner.py"],
                "target_function": "run_workflow",
                "test_command": "python -m unittest tests.test_taskflow.TestRunner -v",
                "checks": ["def run_workflow"],
                "prompt": (
                    "完整实现 taskflow/runner.py 的 run_workflow，串联 normalize_task、topo_sort、next_retry_decision 与 TaskStore，"
                    "严格满足依赖失败阻塞 downstream（status='blocked', error='dependency_failed'）、瞬时失败按 retry 决策重试（不调用 sleep）、"
                    "SyntaxError 立即失败不重试、以及返回 order/passed/failed/blocked/attempts_total/results 字典。"
                    "只输出 taskflow/runner.py 的完整 Python 源码。"
                    + note
                ),
            },
        ],
    }


TASKFLOW_EXPECTED_SYMBOLS = {
    "T1": ("TaskSpec", "normalize_task"),
    "T2": ("topo_sort", "downstream_dependents"),
    "T3": ("compute_backoff_ms", "next_retry_decision"),
    "T4": ("TaskStore",),
    "T5": ("run_workflow",),
}


def load_cloud_provider(provider_id: str) -> tuple[str, dict[str, Any]]:
    # Never pick a paid endpoint by iteration order.
    return provider_id, endpoints.selected(endpoints.saved_config(), provider_id)


def run_cloud_planning_call(cloud_provider: dict[str, Any]) -> dict[str, Any]:
    """Single high-end AI batch planning call producing implementation guidance for all 5 modules."""
    prompt = (
        "你是软件架构师。请为 Python 标准库包 `mini_taskflow`（5 个模块："
        "schema.py, dag.py, retry.py, store.py, runner.py，共 18 项单测）输出简明工程施工指引（不超过 300 字）：\n"
        "1) 模块间依赖顺序与边界契约；\n"
        "2) 关键边界陷阱（bool 是 int 子类、Kahn 字典序 heapq、防御性拷贝、SyntaxError 不重试、依赖失败阻塞下游）；\n"
        "3) 每个模块的实现要点。只输出简明要点列表，不要输出整文件代码。"
    )
    t0 = time.monotonic()
    resp = adapter_mod.chat(
        cloud_provider,
        [
            {"role": "system", "content": "你是严谨的软件架构师，只输出简洁精准的工程实现要点。"},
            {"role": "user", "content": prompt},
        ],
        "default",
        800,
        90,
    )
    ms = round((time.monotonic() - t0) * 1000)
    usage = resp.get("usage") or {}
    text = (resp["choices"][0]["message"].get("content") or "").strip()
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    tt = int(usage.get("total_tokens") or (pt + ct))
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    return {
        "ms": ms,
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": tt,
        "cached_tokens": cached,
        "guidance": text,
    }


def _execute_code_task_direct_provider(
    repo_dir: Path,
    task_spec: dict[str, Any],
    provider: dict[str, Any],
    *,
    effort: str,
    max_attempts: int,
    strategy_sequence: tuple[str, ...],
    protected_tests: list[str],
    tier_label: str,
) -> dict[str, Any]:
    """Run one task inside an isolated Git worktree with L1/L2 quality gates and multi-strategy retry."""
    ref = task_spec["ref"]
    write_files = list(task_spec["write_files"])
    read_files = list(task_spec["read_files"])
    target_fns = [s.strip() for s in str(task_spec.get("target_function") or "").split(",") if s.strip()]
    expected_syms = TASKFLOW_EXPECTED_SYMBOLS.get(ref, ())
    test_cmd = task_spec["test_command"]

    ctx_text, ctx_meta = context_assembler.assemble_files(
        read_files, target_functions=target_fns, base_dir=repo_dir, max_chars=24000
    )

    attempts: list[dict[str, Any]] = []
    last_feedback = ""
    passed = False

    for attempt_no in range(1, max_attempts + 1):
        strat = strategy_sequence[min(attempt_no - 1, len(strategy_sequence) - 1)]
        user_parts = [task_spec["prompt"], f"相关文件上下文：\n{ctx_text}"]
        if last_feedback:
            directive = solver.strategy_directive(
                strat,
                prior_attempt={"error_type": attempts[-1]["error_type"], "summary": last_feedback[:800]},
            )
            user_parts.append(f"上次失败反馈：\n{last_feedback}\n\n{directive}")

        sys_msg = (
            "你是资深 Python 工程师。请严格遵守函数签名与 docstring 规格，"
            "仅使用 Python 标准库，输出目标文件的完整可运行 Python 源码。"
        )
        t0 = time.monotonic()
        resp = adapter_mod.chat(
            provider,
            [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ],
            effort,
            4096,
            180,
        )
        gen_ms = round((time.monotonic() - t0) * 1000)
        usage = resp.get("usage") or {}
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        tt = int(usage.get("total_tokens") or (pt + ct))
        cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        raw_out = (resp["choices"][0]["message"].get("content") or "").strip()

        wt_id = next(_WT_SEQ)
        wt_info = workspace_iso.create_worktree(repo_dir, wt_id)
        wt_path = Path(wt_info["path"])
        try:
            code, extract_err = pilot_level1.extract_python_code(raw_out, expected_syms)
            l1 = None
            l2 = None
            if extract_err:
                error_type = "syntax"
                last_feedback = f"源码提取失败：{extract_err}"
            else:
                pilot_level1.apply_code_to_worktree(wt_path, write_files, code)
                l1 = quality_gates.run_l1_gate(
                    wt_path,
                    write_files=write_files,
                    protected_tests=protected_tests,
                    changed_files=write_files,
                )
                if not l1["ok"]:
                    error_type = "syntax"
                    last_feedback = pilot_level1.format_gate_failure_evidence(l1, None)
                else:
                    l2 = quality_gates.run_test_gate("L2", wt_path, test_cmd, timeout=45)
                    if l2["ok"]:
                        merge_res = workspace_iso.merge_worktree(repo_dir, wt_id, commit_message=f"feat({ref}): {tier_label}")
                        if merge_res.get("ok"):
                            passed = True
                            error_type = ""
                            last_feedback = ""
                        else:
                            error_type = "merge_conflict"
                            last_feedback = f"合并失败：{merge_res}"
                    else:
                        error_type = l2.get("error_type") or "assertion"
                        last_feedback = pilot_level1.format_gate_failure_evidence(l1, l2)
        finally:
            try:
                workspace_iso.cleanup_worktree(repo_dir, wt_id)
            except Exception:
                pass

        attempts.append({
            "attempt_no": attempt_no,
            "tier": tier_label,
            "model": provider["model"],
            "strategy": strat,
            "passed": passed,
            "error_type": error_type,
            "gen_ms": gen_ms,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": tt,
            "cached_tokens": cached,
            "l2_passed": (l2 or {}).get("passed_count"),
            "l2_failed": (l2 or {}).get("failed_count"),
        })
        if passed:
            break

    return {
        "ref": ref,
        "title": task_spec["title"],
        "passed": passed,
        "attempts_count": len(attempts),
        "first_pass": passed and len(attempts) == 1,
        "context_chars": len(ctx_text),
        "context_files": ctx_meta["files"],
        "attempts": attempts,
    }


def run_exp001(provider_id, worker="local") -> dict[str, Any]:
    """Run EXP-001: Group A (Cloud High-End Direct) vs Group B (1 Cloud Plan + Local Worker)."""
    _, local_provider, _ = endpoints.local_run(worker)
    _, cloud_provider = load_cloud_provider(provider_id)

    results: dict[str, Any] = {}

    for group_key in ("A_cloud_direct", "B_plan_plus_local"):
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"synapse-exp001-{group_key}-"))
        repo_dir = tmp_dir / "repo"
        try:
            _, baseline_test_sha = init_taskflow_repo(repo_dir)
            baseline_l5 = quality_gates.run_test_gate(
                "L5", repo_dir, "python -m unittest discover -s tests -v", timeout=45
            )

            wall_t0 = time.monotonic()
            # Both groups perform 1 high-end planning call on the exact same requirement
            plan_res = run_cloud_planning_call(cloud_provider)
            bp = taskflow_blueprint(plan_res["guidance"])
            bp_check = planner.validate_blueprint(bp)
            assert bp_check["ok"], bp_check
            order_map = {t["ref"]: t for t in bp["tasks"]}
            ordered_tasks = [order_map[ref] for ref in bp_check["order"]]

            task_results = []
            high_end_calls = 1  # planning call
            high_end_prompt_tokens = plan_res["prompt_tokens"]
            high_end_completion_tokens = plan_res["completion_tokens"]
            high_end_total_tokens = plan_res["total_tokens"]
            high_end_cached_tokens = plan_res["cached_tokens"]
            local_calls = 0
            local_total_tokens = 0
            local_prompt_tokens = 0
            local_cached_tokens = 0
            escalations = 0
            local_solved_count = 0

            for spec in ordered_tasks:
                if group_key == "A_cloud_direct":
                    tr = _execute_code_task_direct_provider(
                        repo_dir,
                        spec,
                        cloud_provider,
                        effort="default",
                        max_attempts=MAX_CLOUD_ATTEMPTS_EXP001,
                        strategy_sequence=("direct", "debug_loop", "rollback_retry"),
                        protected_tests=["tests/test_taskflow.py"],
                        tier_label="cloud",
                    )
                    for a in tr["attempts"]:
                        high_end_calls += 1
                        high_end_prompt_tokens += a["prompt_tokens"]
                        high_end_completion_tokens += a["completion_tokens"]
                        high_end_total_tokens += a["total_tokens"]
                        high_end_cached_tokens += a["cached_tokens"]
                    tr["solved_locally"] = False
                    tr["escalated"] = False
                else:
                    tr = _execute_code_task_direct_provider(
                        repo_dir,
                        spec,
                        local_provider,
                        effort="low",
                        max_attempts=MAX_LOCAL_ATTEMPTS_EXP001,
                        strategy_sequence=("direct", "debug_loop", "plan_first"),
                        protected_tests=["tests/test_taskflow.py"],
                        tier_label="local",
                    )
                    for a in tr["attempts"]:
                        local_calls += 1
                        local_prompt_tokens += a["prompt_tokens"]
                        local_total_tokens += a["total_tokens"]
                        local_cached_tokens += a["cached_tokens"]
                    if tr["passed"]:
                        local_solved_count += 1
                        tr["solved_locally"] = True
                        tr["escalated"] = False
                    else:
                        # Escalate to high-end cloud model ONLY after exhausting local strategies
                        escalations += 1
                        esc_tr = _execute_code_task_direct_provider(
                            repo_dir,
                            spec,
                            cloud_provider,
                            effort="default",
                            max_attempts=2,
                            strategy_sequence=("debug_loop", "rollback_retry"),
                            protected_tests=["tests/test_taskflow.py"],
                            tier_label="cloud_escalation",
                        )
                        for a in esc_tr["attempts"]:
                            high_end_calls += 1
                            high_end_prompt_tokens += a["prompt_tokens"]
                            high_end_completion_tokens += a["completion_tokens"]
                            high_end_total_tokens += a["total_tokens"]
                            high_end_cached_tokens += a["cached_tokens"]
                        tr["passed"] = esc_tr["passed"]
                        tr["attempts"].extend(esc_tr["attempts"])
                        tr["attempts_count"] = len(tr["attempts"])
                        tr["solved_locally"] = False
                        tr["escalated"] = True
                task_results.append(tr)

            l5 = quality_gates.run_test_gate(
                "L5", repo_dir, "python -m unittest discover -s tests -v", timeout=45
            )
            final_test_sha = hashlib.sha256((repo_dir / "tests/test_taskflow.py").read_bytes()).hexdigest()
            wall_s = round(time.monotonic() - wall_t0, 2)

            verified_tasks = sum(1 for t in task_results if t["passed"])
            first_pass_tasks = sum(1 for t in task_results if t["first_pass"])
            total_attempts = sum(t["attempts_count"] for t in task_results)
            results[group_key] = {
                "group": group_key,
                "label": (
                    "A 组（对照组：云端强模型全流程规划+编码+修复）"
                    if group_key == "A_cloud_direct"
                    else "B 组（实验组：1次云端规划 + Python/本地 生成模型 自主执行与修复）"
                ),
                "high_end_model": cloud_provider["model"],
                "local_model": local_provider["model"] if group_key == "B_plan_plus_local" else None,
                "baseline_l5_passed": baseline_l5["passed_count"],
                "baseline_l5_failed": baseline_l5["failed_count"],
                "tasks_total": len(ordered_tasks),
                "verified_tasks": verified_tasks,
                "first_pass_tasks": first_pass_tasks,
                "total_attempts": total_attempts,
                "rework_attempts": total_attempts - len(ordered_tasks),
                "local_solved_without_escalation": local_solved_count,
                "local_independent_rate": round(local_solved_count / len(ordered_tasks), 4),
                "escalations": escalations,
                "human_interventions": 0,
                "planning_call": {
                    "ms": plan_res["ms"],
                    "prompt_tokens": plan_res["prompt_tokens"],
                    "completion_tokens": plan_res["completion_tokens"],
                    "total_tokens": plan_res["total_tokens"],
                },
                "high_end_consumption": {
                    "api_calls": high_end_calls,
                    "prompt_tokens": high_end_prompt_tokens,
                    "completion_tokens": high_end_completion_tokens,
                    "total_tokens": high_end_total_tokens,
                    "cached_tokens": high_end_cached_tokens,
                },
                "local_consumption": {
                    "api_calls": local_calls,
                    "prompt_tokens": local_prompt_tokens,
                    "total_tokens": local_total_tokens,
                    "cached_tokens": local_cached_tokens,
                },
                "wall_s": wall_s,
                "l5_regression": {
                    "ok": l5["ok"],
                    "passed": l5["passed_count"],
                    "failed": l5["failed_count"],
                    "ms": l5["ms"],
                    "protected_tests_intact": final_test_sha == baseline_test_sha,
                },
                "hie": {
                    "verified_per_highend_call": round(verified_tasks / high_end_calls, 3) if high_end_calls else None,
                    "verified_per_1k_highend_tokens": round(verified_tasks / (high_end_total_tokens / 1000.0), 3)
                    if high_end_total_tokens
                    else None,
                },
                "tasks": task_results,
            }
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    a = results["A_cloud_direct"]
    b = results["B_plan_plus_local"]
    a_tok = a["high_end_consumption"]["total_tokens"]
    b_tok = b["high_end_consumption"]["total_tokens"]
    a_calls = a["high_end_consumption"]["api_calls"]
    b_calls = b["high_end_consumption"]["api_calls"]

    comparison = {
        "high_end_calls_a": a_calls,
        "high_end_calls_b": b_calls,
        "high_end_calls_reduction_pct": round((a_calls - b_calls) / a_calls * 100.0, 2) if a_calls else None,
        "high_end_tokens_a": a_tok,
        "high_end_tokens_b": b_tok,
        "high_end_tokens_reduction_pct": round((a_tok - b_tok) / a_tok * 100.0, 2) if a_tok else None,
        "hie_amplification_factor_calls": round(
            (b["hie"]["verified_per_highend_call"] or 0.0) / (a["hie"]["verified_per_highend_call"] or 1.0), 2
        ) if a["hie"]["verified_per_highend_call"] else None,
        "hie_amplification_factor_tokens": round(
            (b["hie"]["verified_per_1k_highend_tokens"] or 0.0) / (a["hie"]["verified_per_1k_highend_tokens"] or 1.0), 2
        ) if a["hie"]["verified_per_1k_highend_tokens"] else None,
        "local_independent_rate_b": b["local_independent_rate"],
        "quality_parity": bool(
            a["l5_regression"]["ok"]
            and b["l5_regression"]["ok"]
            and a["l5_regression"]["passed"] == b["l5_regression"]["passed"]
            and a["l5_regression"]["protected_tests_intact"]
            and b["l5_regression"]["protected_tests_intact"]
        ),
        "wall_time_a_s": a["wall_s"],
        "wall_time_b_s": b["wall_s"],
        "wall_time_ratio_b_over_a": round(b["wall_s"] / a["wall_s"], 2) if a["wall_s"] > 0 else None,
    }

    return {
        "experiment_id": "EXP-001",
        "title": "高端智能能否被低成本算力放大？（云端强模型直做 vs 云端规划 + 本地 生成模型 自主求解）",
        "timestamp": utc_now(),
        "methodology_note": (
            "本机无法通过 Python 自动驱动订阅制 Codex 客户端，故使用本机已配置且实测可计 Token 的云端模型 "
            f"{cloud_provider['model']} 作为高端 AI 对照代理（严格记录真实 prompt/completion/total tokens，不虚构任何额度）。"
        ),
        "controlled_variables": {
            "project": "mini_taskflow (5 modules, 18 protected L5 tests)",
            "high_end_proxy_model": cloud_provider["model"],
            "local_model": local_provider["model"],
            "protected_tests_count": 18,
            "workspace_isolation": "Git Worktree + L1/L2/L5 Quality Gates",
        },
        "comparison": comparison,
        "groups": results,
    }


# =============================================================================
# EXP-002: Does Jev Improve Autonomous Engineering? (rules vs async vs sync)
# =============================================================================

def build_exp002_cases() -> list[dict[str, Any]]:
    """10 implicit engineering tasks (0 explicit trigger keywords in prefix) with objective grading."""
    # Reuses the 10 keyword-free implicit cases from compare.JEV_IMPLICIT_CASES
    # and attaches deterministic format/structure acceptance criteria so Solver retry can genuinely run!
    return list(compare.JEV_IMPLICIT_CASES)


def run_exp002_arm(mode: str, cases: list[dict[str, Any]], cfg, worker, judge) -> dict[str, Any]:
    """Run one strictly controlled EXP-002 arm with effort='auto' and Solver retry loop (max 2 attempts)."""
    tempdir = Path(tempfile.mkdtemp(prefix=f"synapse-exp002-{mode}-"))
    eng = None
    try:
        eng = engine_mod.Engine(tempdir / "tasks.sqlite3")
        with eng.connect(True) as db:
            endpoints.configure_engine(db, cfg, worker, judge, mode)

        submitted = []
        for c in cases:
            t = eng.submit({
                "title": c["title"],
                "prompt": c["prompt"],
                "kind": "auto",
                "effort": "auto",  # CRITICAL: tests adaptive thinking budget (low vs medium)!
                "project": "EXP-002",
            })
            submitted.append((t["id"], c))

        cpu_start = compare.cpu_sample()
        wall_start = time.monotonic()
        eng.start()

        # Track each case through up to MAX_LOCAL_ATTEMPTS_EXP002 with real objective grading
        active_id_by_case = {c["case_id"]: tid for tid, c in submitted}
        case_by_id = {c["case_id"]: c for _, c in submitted}
        attempts_by_case: dict[str, list[dict[str, Any]]] = {c["case_id"]: [] for _, c in submitted}
        done_cases: set[str] = set()
        escalated_cases: list[str] = []

        deadline = wall_start + 1800
        while len(done_cases) < len(cases):
            state = eng.state()
            by_id = {t["id"]: t for t in state["tasks"]}
            for cid, tid in list(active_id_by_case.items()):
                if cid in done_cases:
                    continue
                t = by_id.get(tid)
                if not t:
                    continue
                st = t["status"]
                if st not in ("review", "failed", "passed", "cancelled"):
                    continue
                case = case_by_id[cid]
                out = t.get("output") or ""
                align = compare.check_implicit_alignment(case["expected_kind"], out)
                passed = (st in ("review", "passed")) and not t.get("error") and align["aligned"]
                # Also penalize severe format drift: non-code tasks dumping raw fenced code instead of analysis/plan/docs
                if passed and case["expected_kind"] in ("plan", "review", "docs") and align["has_code_fence"] and len(out) > 2200:
                    passed = False
                    fail_reason = "输出偏离任务类型：非编码任务出现冗长代码块"
                elif not passed:
                    fail_reason = t.get("error") or f"输出未满足 {case['expected_kind']} 目标结构信号（signals={align['signals']}）"
                else:
                    fail_reason = ""

                attempts_by_case[cid].append({
                    "task_id": tid,
                    "attempt_no": len(attempts_by_case[cid]) + 1,
                    "expected_kind": case["expected_kind"],
                    "actual_kind": t["kind"],
                    "kind_correct": t["kind"] == case["expected_kind"],
                    "selected_effort": t.get("selected") or "",
                    "expected_auto_effort": compare.auto_baseline_effort(case["expected_kind"]),
                    "passed": passed,
                    "ms": t.get("ms") or 0,
                    "tokens": t.get("tokens") or 0,
                    "prompt_tokens": t.get("prompt_tokens"),
                    "cached_tokens": t.get("cached_tokens"),
                    "reason": t.get("reason") or "",
                    "fail_reason": fail_reason,
                    "output_chars": len(out),
                    "has_code_fence": align["has_code_fence"],
                })

                if passed:
                    if st == "review":
                        eng.action(tid, "approve", {"evidence": f"EXP-002 objective check passed ({case['expected_kind']})"})
                    done_cases.add(cid)
                else:
                    if st == "review":
                        eng.action(tid, "reject", {"evidence": fail_reason})
                    if len(attempts_by_case[cid]) < MAX_LOCAL_ATTEMPTS_EXP002:
                        # Trigger real Solver retry!
                        solve_res = eng.action(tid, "solve", {"strategy_mode": "LOCAL_FIRST"})
                        if solve_res.get("solver_action") == "retry" and solve_res.get("id"):
                            active_id_by_case[cid] = int(solve_res["id"])
                        else:
                            escalated_cases.append(cid)
                            done_cases.add(cid)
                    else:
                        eng.action(tid, "solve", {"strategy_mode": "LOCAL_FIRST"})
                        escalated_cases.append(cid)
                        done_cases.add(cid)
            if time.monotonic() >= deadline:
                raise TimeoutError(f"EXP-002 arm={mode} timed out")
            time.sleep(0.15)

        wall_s = round(time.monotonic() - wall_start, 2)
        cpu_pct = compare.cpu_percent(cpu_start)
        final_state = eng.state()
        sched = final_state.get("scheduler") or {}

        first_attempts = [attempts_by_case[c["case_id"]][0] for c in cases]
        all_attempts = [a for cid in attempts_by_case for a in attempts_by_case[cid]]
        first_pass = sum(1 for a in first_attempts if a["passed"])
        final_pass = sum(1 for c in cases if attempts_by_case[c["case_id"]][-1]["passed"])
        rework_attempts = len(all_attempts) - len(cases)
        kind_correct_first = sum(1 for a in first_attempts if a["kind_correct"])
        effort_match_first = sum(1 for a in first_attempts if a["selected_effort"] == a["expected_auto_effort"])

        effort_breakdown: dict[str, dict[str, int]] = {}
        for a in first_attempts:
            eff = a["selected_effort"] or "unknown"
            slot = effort_breakdown.setdefault(eff, {"total": 0, "passed": 0})
            slot["total"] += 1
            if a["passed"]:
                slot["passed"] += 1

        prompt_tok = sum(a["prompt_tokens"] for a in all_attempts if isinstance(a.get("prompt_tokens"), int))
        cached_tok = sum(a["cached_tokens"] for a in all_attempts if isinstance(a.get("cached_tokens"), int))
        gen_tok = sum(a["tokens"] for a in all_attempts)
        dec_tok = int(sched.get("decision_tokens") or 0)
        gen_ms_sum = sum(a["ms"] for a in all_attempts)
        non_code_fences = sum(
            1 for a in first_attempts if a["expected_kind"] != "code" and a["has_code_fence"]
        )

        return {
            "mode": mode,
            "label": {
                "rules": "A 组（对照组：纯 Python 规则调度）",
                "async": "B 组（实验组：Python + 决策模型 异步自适应调度）",
                "sync": "B-sync 参考组（Python + 决策模型 同步自适应调度）",
            }[mode],
            "tasks_total": len(cases),
            "first_pass_count": first_pass,
            "first_pass_rate": round(first_pass / len(cases), 4),
            "final_pass_count": final_pass,
            "final_pass_rate": round(final_pass / len(cases), 4),
            "rework_attempts": rework_attempts,
            "total_attempts": len(all_attempts),
            "escalations": len(escalated_cases),
            "escalated_case_ids": escalated_cases,
            "kind_accuracy_first": {
                "correct": kind_correct_first,
                "total": len(cases),
                "rate": round(kind_correct_first / len(cases), 4),
            },
            "adaptive_effort": {
                "auto_effort_match_count": effort_match_first,
                "auto_effort_match_rate": round(effort_match_first / len(cases), 4),
                "by_selected_effort": effort_breakdown,
            },
            "non_code_with_code_fence": non_code_fences,
            "wall_s": wall_s,
            "gen_ms_sum": gen_ms_sum,
            "jev_decision_ms": int(sched.get("decision_ms") or 0),
            "jev_overhead_pct_of_wall": round((int(sched.get("decision_ms") or 0) / 1000.0) / wall_s * 100.0, 2)
            if wall_s > 0
            else None,
            "system_cpu_pct": cpu_pct,
            "tokens": {
                "generation_tokens": gen_tok,
                "decision_tokens": dec_tok,
                "total_tokens": gen_tok + dec_tok,
                "prompt_tokens": prompt_tok,
                "cached_tokens": cached_tok,
                "kv_cache_fraction": round(cached_tok / prompt_tok, 4) if prompt_tok > 0 else None,
            },
            "scheduler": {
                "calls": int(sched.get("calls") or 0),
                "used": int(sched.get("used") or 0),
                "fallback": int(sched.get("fallback") or 0),
                "failures": int(sched.get("failures") or 0),
                "hits": int(sched.get("hits") or 0),
                "artifact_hits": int(sched.get("artifact_hits") or 0),
            },
            "cases": attempts_by_case,
        }
    finally:
        if eng is not None:
            compare.stop_engine(eng)
        shutil.rmtree(tempdir, ignore_errors=True)


def run_exp002(worker="local", judge="jev") -> dict[str, Any]:
    cfg, generation, decision = endpoints.local_run(worker, judge)
    cases = build_exp002_cases()
    arms = {m: run_exp002_arm(m, cases, cfg, worker, judge) for m in ("rules", "async", "sync")}
    a = arms["rules"]
    b = arms["async"]
    bs = arms["sync"]

    def delta_summary(ctrl: dict[str, Any], treat: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind_accuracy_delta": round(treat["kind_accuracy_first"]["rate"] - ctrl["kind_accuracy_first"]["rate"], 4),
            "auto_effort_match_delta": round(
                treat["adaptive_effort"]["auto_effort_match_rate"] - ctrl["adaptive_effort"]["auto_effort_match_rate"], 4
            ),
            "first_pass_rate_delta": round(treat["first_pass_rate"] - ctrl["first_pass_rate"], 4),
            "final_pass_rate_delta": round(treat["final_pass_rate"] - ctrl["final_pass_rate"], 4),
            "rework_attempts_delta": treat["rework_attempts"] - ctrl["rework_attempts"],
            "escalations_delta": treat["escalations"] - ctrl["escalations"],
            "non_code_code_fence_delta": treat["non_code_with_code_fence"] - ctrl["non_code_with_code_fence"],
            "wall_s_delta": round(treat["wall_s"] - ctrl["wall_s"], 2),
            "gen_ms_delta": treat["gen_ms_sum"] - ctrl["gen_ms_sum"],
            "jev_decision_ms": treat["jev_decision_ms"],
            "system_cpu_pct_delta": (
                round(treat["system_cpu_pct"] - ctrl["system_cpu_pct"], 1)
                if treat["system_cpu_pct"] is not None and ctrl["system_cpu_pct"] is not None
                else None
            ),
            "total_tokens_delta": treat["tokens"]["total_tokens"] - ctrl["tokens"]["total_tokens"],
        }

    return {
        "experiment_id": "EXP-002",
        "title": "决策模型 Jev 能否提高自主开发能力？（纯 Python 规则 vs Python + Jev 自适应调度）",
        "timestamp": utc_now(),
        "controlled_variables": {
            "tasks_count": len(cases),
            "task_kinds": "2 plan + 2 code + 2 fix + 2 review + 2 docs (keyword-free implicit wording)",
            "model": generation["model"],
            "effort": "auto (adaptive: code/docs->low, plan/fix/review->medium)",
            "strategy_mode": "LOCAL_FIRST",
            "max_local_attempts": MAX_LOCAL_ATTEMPTS_EXP002,
            "judge_endpoint": decision["url"],
        },
        "deltas": {
            "async_vs_rules": delta_summary(a, b),
            "sync_vs_rules": delta_summary(a, bs),
        },
        "arms": arms,
    }


def persist_experiment_to_db(exp_name: str, kind: str, summary_payload: dict[str, Any]) -> int:
    with sqlite3.connect(str(LIVE_DB), timeout=10) as db:
        db.row_factory = sqlite3.Row
        telemetry.init(db)
        row = telemetry.save_experiment(db, exp_name, kind, summary_payload)
        db.commit()
        return int(row["id"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Synapse controlled experiments EXP-001 and EXP-002")
    parser.add_argument("--only", choices=("exp001", "exp002", "all"), default="all")
    parser.add_argument("--provider", help="EXP-001 对照端点 ID，会产生实际 API 调用")
    parser.add_argument("--worker", default="local", help="本机生成端点 ID")
    parser.add_argument("--judge", default="jev", help="EXP-002 本机决策端点 ID")
    args = parser.parse_args()
    if args.only != "exp002" and not args.provider:
        parser.error("EXP-001 需要 --provider，禁止自动选择付费端点")
    if args.only != "exp001":
        endpoints.local_run(args.worker, args.judge)

    out: dict[str, Any] = {}
    if args.only in ("exp001", "all"):
        r1 = run_exp001(args.provider, args.worker)
        EXP001_OUT.parent.mkdir(parents=True, exist_ok=True)
        EXP001_OUT.write_text(json.dumps(r1, ensure_ascii=False, indent=2), encoding="utf-8")
        exp1_db_id = persist_experiment_to_db(
            "EXP-001",
            "high_end_amplification",
            {
                "timestamp": r1["timestamp"],
                "controlled_variables": r1["controlled_variables"],
                "comparison": r1["comparison"],
                "group_a": {k: v for k, v in r1["groups"]["A_cloud_direct"].items() if k != "tasks"},
                "group_b": {k: v for k, v in r1["groups"]["B_plan_plus_local"].items() if k != "tasks"},
            },
        )
        out["EXP-001"] = {"db_experiment_id": exp1_db_id, "report": str(EXP001_OUT), "comparison": r1["comparison"]}

    if args.only in ("exp002", "all"):
        r2 = run_exp002(args.worker, args.judge)
        EXP002_OUT.parent.mkdir(parents=True, exist_ok=True)
        EXP002_OUT.write_text(json.dumps(r2, ensure_ascii=False, indent=2), encoding="utf-8")
        exp2_db_id = persist_experiment_to_db(
            "EXP-002",
            "jev_adaptive_scheduling",
            {
                "timestamp": r2["timestamp"],
                "controlled_variables": r2["controlled_variables"],
                "deltas": r2["deltas"],
                "arms": {m: {k: v for k, v in d.items() if k != "cases"} for m, d in r2["arms"].items()},
            },
        )
        out["EXP-002"] = {"db_experiment_id": exp2_db_id, "report": str(EXP002_OUT), "deltas": r2["deltas"]}

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    try:
        raise SystemExit(main())
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
