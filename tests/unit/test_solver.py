"""Comprehensive deterministic unit tests for Synapse V2 solver.py."""

import json
import sqlite3
import unittest
from unittest.mock import patch

import synapse_core.providers.adapter as adapter_mod
import synapse_core.solver as solver
import synapse_core.solver.planner as planner


def _make_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    solver.init(db)
    return db


class SchemaAndModePolicyTests(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.addCleanup(self.db.close)

    def test_init_is_idempotent_and_creates_expected_columns(self):
        solver.init(self.db)  # second call must be a no-op

        expected_tables = {
            "attempts": {
                "id", "task_id", "attempt_no", "strategy", "worker", "model", "revision",
                "context_hash", "error_type", "error_hash", "output_hash",
                "checks_passed", "checks_total", "tests_passed", "tests_total",
                "ms", "tokens", "status", "summary", "created",
            },
            "escalations": {
                "id", "fingerprint", "project", "cluster_key", "task_ids", "title",
                "status", "report", "resolution", "created", "updated",
            },
            "experiences": {
                "id", "project", "kind", "error_type", "strategy", "model", "revision",
                "successes", "failures", "note", "updated",
            },
            "events": {
                "id", "ts", "level", "event_type", "task_id", "worker", "detail",
            },
        }
        for table, expected_cols in expected_tables.items():
            cols = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            self.assertEqual(cols, expected_cols, f"schema mismatch for table {table}")

    def test_mode_policy_values_defaults_and_validation(self):
        self.assertEqual(solver.STRATEGY_MODES, ("LOCAL_FIRST", "BALANCED", "FAST"))

        default_pol = solver.mode_policy()
        self.assertEqual(default_pol["mode"], "LOCAL_FIRST")
        self.assertEqual(default_pol["max_local_attempts"], 5)
        self.assertTrue(default_pol["prefer_local"])
        self.assertFalse(default_pol["allow_remote_fallback"])
        self.assertEqual(default_pol["high_end_budget_mode"], "escalate_only")

        # Empty/None defaults to LOCAL_FIRST; case-insensitive lookup works
        self.assertEqual(solver.mode_policy(None), default_pol)
        self.assertEqual(solver.mode_policy(""), default_pol)
        self.assertEqual(solver.mode_policy("local_first"), default_pol)

        bal = solver.mode_policy("BALANCED")
        self.assertEqual(bal["max_local_attempts"], 3)
        self.assertTrue(bal["prefer_local"])
        self.assertTrue(bal["allow_remote_fallback"])

        fast = solver.mode_policy("FAST")
        self.assertEqual(fast["max_local_attempts"], 1)
        self.assertFalse(fast["prefer_local"])
        self.assertTrue(fast["allow_remote_fallback"])
        self.assertEqual(fast["high_end_budget_mode"], "prefer_high_end")

        # Mutating returned dict must not corrupt module policy table
        fast["max_local_attempts"] = 99
        self.assertEqual(solver.mode_policy("FAST")["max_local_attempts"], 1)

        with self.assertRaises(ValueError):
            solver.mode_policy("TURBO")
        with self.assertRaises(ValueError):
            solver.mode_policy(123)


class StrategyErrorAndSignalTests(unittest.TestCase):
    def test_all_strategies_generate_distinct_chinese_directives(self):
        expected = {
            "direct", "plan_first", "test_first", "example_guided", "multi_candidate",
            "debug_loop", "decompose", "rollback_retry", "experience_reuse",
        }
        self.assertEqual(set(solver.STRATEGIES), expected)

        directives = {s: solver.strategy_directive(s) for s in solver.STRATEGIES}
        self.assertEqual(len(set(directives.values())), len(solver.STRATEGIES))
        for strat, text in directives.items():
            self.assertIn("【执行策略：", text, f"missing header for {strat}")

        with_prior = solver.strategy_directive(
            "debug_loop",
            prior_attempt={
                "attempt_no": 2,
                "strategy": "direct",
                "error_type": "type_error",
                "checks_passed": 1,
                "checks_total": 3,
                "tests_passed": 2,
                "tests_total": 4,
                "summary": "TypeError: expected str",
            },
            experience_note="检查可选字段为 None 时的默认回退",
        )
        self.assertIn("第 2 次", with_prior)
        self.assertIn("type_error", with_prior)
        self.assertIn("检查 1/3", with_prior)
        self.assertIn("测试 2/4", with_prior)
        self.assertIn("同项目有效经验：检查可选字段为 None", with_prior)

        with self.assertRaises(ValueError):
            solver.strategy_directive("nonexistent_strategy")

    def test_classify_error_covers_entire_taxonomy_deterministically(self):
        cases = [
            ("SyntaxError: invalid syntax (parser.py, line 12)", "", "syntax"),
            ("IndentationError: unexpected indent", "", "syntax"),
            ("ModuleNotFoundError: No module named 'yaml'", "", "import_error"),
            ("ImportError: cannot import name 'foo'", "", "import_error"),
            ("TypeError: unsupported operand type(s) for +: 'int' and 'NoneType'", "", "type_error"),
            ("AssertionError: expected 3 != 2", "", "assertion"),
            ("FAIL: test_empty (test_mod.Cases)\nAssertionError: '超时' != '失败'", "", "assertion"),
            ("缺少必需内容：def parse、return []", "raise TypeError('bad')", "missing_check"),
            ("TimeoutError: read operation timed out", "", "timeout"),
            ("测试命令超时 (120s)", "", "timeout"),
            ("输出达到 token 上限，请拆分任务后重试", "", "context_overflow"),
            ("HTTP 400 · maximum context length exceeded", "", "context_overflow"),
            ("", "NEEDS_DECOMPOSITION: 涉及跨模块重构\n- 拆分1\n- 拆分2", "needs_decomposition"),
            ("ValueError: invalid literal for int() with base 10", "", "runtime"),
            ("KeyError: 'task_id'", "", "runtime"),
            ("模型没有返回正文", "", "empty_output"),
            ("", "", "empty_output"),
            ("exit code 1", "Traceback (most recent call last):\n  File 'a.py', line 4\nAssertionError: boom", "assertion"),
            ("mystery glitch", "normal output without traceback", "unknown"),
        ]
        for err, out, expected in cases:
            with self.subTest(err=err, out=out[:40]):
                self.assertEqual(solver.classify_error(err, out), expected)

    def test_parse_worker_signal_handles_structured_formats_and_avoids_false_positives(self):
        decomp_out = """
        NEEDS_DECOMPOSITION: 任务横跨存储层与接口层，建议拆分
        1. 先补充 SQLite 表结构迁移与单元测试
        2. 再更新调度器接口并验证并发
        - 补充 CLI 展示参数
        ## 备注
        - 非子任务说明不应并入
        """
        sig = solver.parse_worker_signal(decomp_out)
        self.assertEqual(sig["signal"], "NEEDS_DECOMPOSITION")
        self.assertTrue(sig["needs_decomposition"])
        self.assertFalse(sig["blocked"])
        self.assertIn("任务横跨存储层", sig["reason"])
        self.assertEqual(
            sig["subtasks"],
            [
                "先补充 SQLite 表结构迁移与单元测试",
                "再更新调度器接口并验证并发",
                "补充 CLI 展示参数",
            ],
        )

        blocked_out = "SIGNAL: BLOCKED - 缺少第三方 webhook 鉴权规范"
        bsig = solver.parse_worker_signal(blocked_out)
        self.assertEqual(bsig["signal"], "BLOCKED")
        self.assertTrue(bsig["blocked"])
        self.assertFalse(bsig["needs_decomposition"])
        self.assertIn("webhook", bsig["reason"])

        json_out = json.dumps({
            "signal": "NEEDS_DECOMPOSITION",
            "reason": "context too wide",
            "subtasks": ["part A", "part B"],
        })
        jsig = solver.parse_worker_signal(json_out)
        self.assertTrue(jsig["needs_decomposition"])
        self.assertEqual(jsig["subtasks"], ["part A", "part B"])

        zh_out = (
            "NEEDS_DECOMPOSITION\n"
            "原因：单个任务修改超过 5 个文件\n"
            "子任务 1：拆分模型层\n"
            "子任务 2：更新控制器\n"
        )
        zsig = solver.parse_worker_signal(zh_out)
        self.assertTrue(zsig["needs_decomposition"])
        self.assertEqual(zsig["reason"], "单个任务修改超过 5 个文件")
        self.assertEqual(zsig["subtasks"], ["拆分模型层", "更新控制器"])

        # Mentioning NEEDS_DECOMPOSITION in prose or inside a Python code block must NOT trigger
        code_out = (
            "本模块支持检测 NEEDS_DECOMPOSITION 信号。\n"
            "```python\n"
            "NEEDS_DECOMPOSITION\n"
            "BLOCKED\n"
            "```\n"
            "处理完成。"
        )
        nsig = solver.parse_worker_signal(code_out)
        self.assertEqual(nsig["signal"], "")
        self.assertFalse(nsig["needs_decomposition"])
        self.assertFalse(nsig["blocked"])


class ProgressDetectorAndLoopGuardTests(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.addCleanup(self.db.close)
        self.task = {
            "id": 101,
            "project": "Synapse",
            "kind": "fix",
            "worker": "local",
            "model": "neutrino-2",
            "revision": "local",
            "context_hash": "abc123",
            "checks": "def parse\nreturn []",
        }

    def test_error_hash_normalizes_volatile_tokens(self):
        e1 = "2026-12-28T10:00:01.123Z RuntimeError at 0x7f12ab34 took 124ms in /tmp/tmp111/a.py"
        e2 = "2026-12-29T12:34:56.789Z RuntimeError at 0xdeadbeef took 999ms in /tmp/tmp999/a.py"
        self.assertEqual(solver.hash_error(e1, "runtime"), solver.hash_error(e2, "runtime"))
        self.assertNotEqual(
            solver.hash_error("ValueError: bad x", "runtime"),
            solver.hash_error("ValueError: bad y", "runtime"),
        )

    def test_record_attempt_auto_computes_checks_and_attempt_numbers(self):
        a1 = solver.record_attempt(
            self.db, self.task, strategy="direct", status="failed",
            error="缺少必需内容：return []", output="def parse(x): pass",
        )
        self.assertEqual(a1["attempt_no"], 1)
        self.assertEqual(a1["error_type"], "missing_check")
        self.assertEqual(a1["checks_passed"], 1)
        self.assertEqual(a1["checks_total"], 2)
        self.assertTrue(a1["error_hash"])
        self.assertTrue(a1["output_hash"])

        a2 = solver.record_attempt(
            self.db, self.task, strategy="debug_loop", status="review",
            error="", output="def parse(x):\n    return []",
        )
        self.assertEqual(a2["attempt_no"], 2)
        self.assertEqual(a2["checks_passed"], 2)
        self.assertEqual(a2["checks_total"], 2)
        self.assertEqual(a2["error_type"], "")

    def test_progress_by_checks_tests_stage_and_distinct_error(self):
        # Empty history
        p0 = solver.evaluate_progress(self.db, 101)
        self.assertEqual(p0["attempts_count"], 0)
        self.assertFalse(p0["loop_detected"])

        # Attempt 1: syntax error
        solver.record_attempt(
            self.db, self.task, strategy="direct", status="failed",
            error="SyntaxError: invalid syntax", output="def parse(:",
            checks_passed=0, checks_total=2, tests_passed=0, tests_total=4,
        )
        p1 = solver.evaluate_progress(self.db, 101)
        self.assertFalse(p1["progressed"])
        self.assertFalse(p1["loop_detected"])
        self.assertEqual(p1["no_progress_streak"], 0)

        # Attempt 2: syntax -> assertion (error stage advanced!)
        solver.record_attempt(
            self.db, self.task, strategy="debug_loop", status="failed",
            error="AssertionError: expected [] got None", output="def parse(x): return None",
            checks_passed=0, checks_total=2, tests_passed=0, tests_total=4,
        )
        p2 = solver.evaluate_progress(self.db, 101)
        self.assertTrue(p2["progressed"])
        self.assertFalse(p2["loop_detected"])
        self.assertEqual(p2["no_progress_streak"], 0)

        # Attempt 3: strictly more tests passed (0 -> 2)
        solver.record_attempt(
            self.db, self.task, strategy="plan_first", status="failed",
            error="AssertionError: expected [] got None", output="def parse(x): return [] if x else None",
            checks_passed=1, checks_total=2, tests_passed=2, tests_total=4,
        )
        p3 = solver.evaluate_progress(self.db, 101)
        self.assertTrue(p3["progressed"])
        self.assertFalse(p3["loop_detected"])

        # Attempt 4: distinct error_hash with distinct output_hash
        solver.record_attempt(
            self.db, self.task, strategy="example_guided", status="failed",
            error="AssertionError: edge case whitespace failed", output="def parse(x): return x.split()",
            checks_passed=1, checks_total=2, tests_passed=2, tests_total=4,
        )
        p4 = solver.evaluate_progress(self.db, 101)
        self.assertTrue(p4["progressed"])
        self.assertFalse(p4["loop_detected"])

    def test_loop_guard_triggers_on_repeated_strategy_and_error(self):
        solver.record_attempt(
            self.db, self.task, strategy="direct", status="failed",
            error="TypeError: bad arg", output="out_v1",
        )
        solver.record_attempt(
            self.db, self.task, strategy="direct", status="failed",
            error="TypeError: bad arg", output="out_v2",
        )
        ev = solver.evaluate_progress(self.db, 101)
        self.assertTrue(ev["loop_detected"])
        self.assertFalse(ev["progressed"])
        self.assertIn("相同策略", ev["reason"])

    def test_loop_guard_triggers_on_consecutive_duplicate_output(self):
        solver.record_attempt(
            self.db, self.task, strategy="direct", status="failed",
            error="AssertionError: fail 1", output="identical_code_body",
        )
        solver.record_attempt(
            self.db, self.task, strategy="debug_loop", status="failed",
            error="AssertionError: fail 2", output="identical_code_body",
        )
        ev = solver.evaluate_progress(self.db, 101)
        self.assertTrue(ev["loop_detected"])
        self.assertIn("连续两次输出完全重复", ev["reason"])

    def test_loop_guard_triggers_on_two_consecutive_no_progress_attempts_and_resets(self):
        # Attempt 1: baseline
        solver.record_attempt(
            self.db, self.task, strategy="direct", status="failed",
            error="AssertionError: stuck_err", output="v1", tests_passed=1, tests_total=4,
        )
        # Attempt 2: different strategy & output, but same error & no test gain -> streak=1 (no loop yet)
        solver.record_attempt(
            self.db, self.task, strategy="debug_loop", status="failed",
            error="AssertionError: stuck_err", output="v2", tests_passed=1, tests_total=4,
        )
        ev2 = solver.evaluate_progress(self.db, 101)
        self.assertFalse(ev2["loop_detected"])
        self.assertEqual(ev2["no_progress_streak"], 1)

        # Attempt 3: progress resets streak back to 0!
        solver.record_attempt(
            self.db, self.task, strategy="plan_first", status="failed",
            error="AssertionError: stuck_err_2", output="v3", tests_passed=2, tests_total=4,
        )
        ev3 = solver.evaluate_progress(self.db, 101)
        self.assertTrue(ev3["progressed"])
        self.assertFalse(ev3["loop_detected"])
        self.assertEqual(ev3["no_progress_streak"], 0)

        # Attempt 4 & 5: two consecutive non-progressing attempts -> streak=2 -> loop_detected!
        solver.record_attempt(
            self.db, self.task, strategy="example_guided", status="failed",
            error="AssertionError: stuck_err_2", output="v4", tests_passed=2, tests_total=4,
        )
        self.assertEqual(solver.evaluate_progress(self.db, 101)["no_progress_streak"], 1)

        solver.record_attempt(
            self.db, self.task, strategy="rollback_retry", status="failed",
            error="AssertionError: stuck_err_2", output="v5", tests_passed=1, tests_total=4,
        )
        ev5 = solver.evaluate_progress(self.db, 101)
        self.assertTrue(ev5["loop_detected"])
        self.assertEqual(ev5["no_progress_streak"], 2)
        self.assertIn("连续 2 次", ev5["reason"])

    def test_import_to_runtime_progress_and_empty_output_loop_and_clean_pass_reset(self):
        t = dict(self.task, id=102)
        solver.record_attempt(
            self.db, t, strategy="direct", status="failed",
            error="ImportError: cannot import name 'x'", output="import x",
        )
        solver.record_attempt(
            self.db, t, strategy="debug_loop", status="failed",
            error="KeyError: 'missing'", output="d['missing']",
        )
        ev = solver.evaluate_progress(self.db, 102)
        self.assertTrue(ev["progressed"])
        self.assertFalse(ev["loop_detected"])

        # Passing final attempt must never trigger loop_detected
        solver.record_attempt(
            self.db, t, strategy="plan_first", status="passed",
            error="", output="d.get('missing')",
        )
        ev_pass = solver.evaluate_progress(self.db, 102)
        self.assertTrue(ev_pass["progressed"])
        self.assertFalse(ev_pass["loop_detected"])
        self.assertEqual(ev_pass["no_progress_streak"], 0)

        # Two consecutive empty outputs trigger duplicate output loop guard
        t_empty = dict(self.task, id=103)
        solver.record_attempt(self.db, t_empty, strategy="direct", status="failed", error="模型没有返回正文", output="")
        solver.record_attempt(self.db, t_empty, strategy="debug_loop", status="failed", error="模型没有返回正文", output="")
        ev_empty = solver.evaluate_progress(self.db, 103)
        self.assertTrue(ev_empty["loop_detected"])
        self.assertIn("连续两次输出完全重复", ev_empty["reason"])


class ChooseNextStepAndExperienceTests(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.addCleanup(self.db.close)

    def _task(self, tid=1, **overrides):
        base = {
            "id": tid,
            "project": "Billing",
            "kind": "fix",
            "worker": "local",
            "model": "neutrino-2",
            "revision": "local",
            "status": "failed",
            "error": "",
            "output": "",
        }
        base.update(overrides)
        return base

    def test_deterministic_escalation_ladder_and_mode_attempt_caps(self):
        task = self._task(10)
        # Before any attempt -> direct
        step0 = solver.choose_next_step(self.db, task, strategy_mode="LOCAL_FIRST")
        self.assertEqual(step0["action"], "retry")
        self.assertEqual(step0["strategy"], "direct")

        # Progress through ladder: direct -> debug_loop -> plan_first -> example_guided -> rollback_retry -> escalate (at 5)
        expected_seq = ["debug_loop", "plan_first", "example_guided", "rollback_retry"]
        current_strat = "direct"
        for idx, next_expected in enumerate(expected_seq, 1):
            solver.record_attempt(
                self.db, task, strategy=current_strat, status="failed",
                error=f"AssertionError: case {idx}", output=f"code_v{idx}",
                tests_passed=idx, tests_total=10,
            )
            step = solver.choose_next_step(self.db, task, strategy_mode="LOCAL_FIRST")
            self.assertEqual(step["action"], "retry")
            self.assertEqual(step["strategy"], next_expected)
            self.assertIn("【执行策略：", step["directive"])
            current_strat = next_expected

        # 5th attempt fails -> LOCAL_FIRST (max 5) escalates
        solver.record_attempt(
            self.db, task, strategy="rollback_retry", status="failed",
            error="AssertionError: case 5", output="code_v5", tests_passed=5, tests_total=10,
        )
        final_step = solver.choose_next_step(self.db, task, strategy_mode="LOCAL_FIRST")
        self.assertEqual(final_step["action"], "escalate")

        # FAST mode escalates after just 1 attempt
        t_fast = self._task(11)
        solver.record_attempt(self.db, t_fast, strategy="direct", status="failed", error="ValueError: x", output="o1")
        self.assertEqual(solver.choose_next_step(self.db, t_fast, strategy_mode="FAST")["action"], "escalate")

        # BALANCED mode escalates after 3 attempts
        t_bal = self._task(12)
        for i, strat in enumerate(("direct", "debug_loop", "plan_first"), 1):
            solver.record_attempt(
                self.db, t_bal, strategy=strat, status="failed",
                error=f"AssertionError: b{i}", output=f"bo{i}", tests_passed=i, tests_total=5,
            )
        self.assertEqual(solver.choose_next_step(self.db, t_bal, strategy_mode="BALANCED")["action"], "escalate")

    def test_experience_store_verified_only_and_prioritized_over_jev_hint_and_ladder(self):
        # Task 20 fails with type_error then succeeds with test_first
        t20 = self._task(20, status="review")
        solver.record_attempt(self.db, t20, strategy="direct", status="failed", error="TypeError: bad int", output="a")
        solver.record_attempt(self.db, t20, strategy="test_first", status="review", error="", output="fixed")

        # Unverified 'review' status must NOT be recorded as a successful experience
        self.assertIsNone(solver.record_experience(self.db, t20, "test_first", succeeded=True, note="unverified"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM experiences").fetchone()[0], 0)

        # Once approved ('passed'), experience IS persisted
        t20["status"] = "passed"
        exp = solver.record_experience(
            self.db, t20, "test_first", succeeded=True, note="先写类型边界断言可一次修好"
        )
        self.assertIsNotNone(exp)
        self.assertEqual(exp["error_type"], "type_error")
        self.assertEqual(exp["successes"], 1)
        self.assertEqual(exp["failures"], 0)

        # New task 21 hits same (project, kind, error_type): experience beats both jev_hint and ladder!
        t21 = self._task(21)
        solver.record_attempt(self.db, t21, strategy="direct", status="failed", error="TypeError: NoneType", output="b")
        step = solver.choose_next_step(self.db, t21, strategy_mode="LOCAL_FIRST", jev_hint="plan_first")
        self.assertEqual(step["action"], "retry")
        self.assertEqual(step["strategy"], "test_first")
        self.assertIn("同项目有效经验：先写类型边界断言", step["directive"])

        # After test_first is tried on task 21 (with progress), jev_hint is honored next!
        solver.record_attempt(
            self.db, t21, strategy="test_first", status="failed",
            error="AssertionError: edge", output="b2", tests_passed=2, tests_total=4,
        )
        step2 = solver.choose_next_step(self.db, t21, strategy_mode="LOCAL_FIRST", jev_hint="plan_first")
        self.assertEqual(step2["action"], "retry")
        self.assertEqual(step2["strategy"], "plan_first")

        # Already-tried jev_hint is ignored, falling back cleanly to escalation ladder
        solver.record_attempt(
            self.db, t21, strategy="plan_first", status="failed",
            error="AssertionError: edge2", output="b3", tests_passed=3, tests_total=4,
        )
        step3 = solver.choose_next_step(self.db, t21, strategy_mode="LOCAL_FIRST", jev_hint="plan_first")
        self.assertEqual(step3["action"], "retry")
        self.assertEqual(step3["strategy"], "debug_loop")

        # Recording repeated failures degrades experience so net <= 0 is no longer recommended
        solver.record_experience(self.db, t20, "test_first", succeeded=False, error_type="type_error")
        self.assertIsNone(solver.lookup_experience(self.db, "Billing", "fix", "type_error"))

    def test_decomposition_and_blocked_signals_and_loop_escalation(self):
        t30 = self._task(30, output="NEEDS_DECOMPOSITION: 涉及 5 个模块\n- 子任务 A\n- 子任务 B")
        solver.record_attempt(self.db, t30, strategy="direct", status="failed", error="", output=t30["output"])
        step = solver.choose_next_step(self.db, t30, strategy_mode="LOCAL_FIRST")
        self.assertEqual(step["action"], "decompose")
        self.assertEqual(step["strategy"], "decompose")

        # If decompose itself fails, do not loop decomposition — escalate!
        solver.record_attempt(self.db, t30, strategy="decompose", status="failed", error="NEEDS_DECOMPOSITION", output="still too big")
        self.assertEqual(solver.choose_next_step(self.db, t30, strategy_mode="LOCAL_FIRST")["action"], "escalate")

        # Context overflow triggers decompose on LOCAL_FIRST
        t31 = self._task(31)
        solver.record_attempt(
            self.db, t31, strategy="direct", status="failed",
            error="输出达到 token 上限，请拆分任务后重试", output="partial...",
        )
        step31 = solver.choose_next_step(self.db, t31, strategy_mode="LOCAL_FIRST")
        self.assertEqual(step31["action"], "decompose")
        self.assertEqual(step31["strategy"], "decompose")

        # BLOCKED signal escalates immediately
        t32 = self._task(32, output="BLOCKED: 缺少接口鉴权文档")
        solver.record_attempt(self.db, t32, strategy="direct", status="failed", error="blocked", output=t32["output"])
        self.assertEqual(solver.choose_next_step(self.db, t32, strategy_mode="LOCAL_FIRST")["action"], "escalate")

        # Loop guard stall triggers immediate escalate even below max_local_attempts
        t33 = self._task(33)
        solver.record_attempt(self.db, t33, strategy="direct", status="failed", error="AssertionError: same", output="same_out")
        solver.record_attempt(self.db, t33, strategy="debug_loop", status="failed", error="AssertionError: same", output="same_out")
        step33 = solver.choose_next_step(self.db, t33, strategy_mode="LOCAL_FIRST")
        self.assertEqual(step33["action"], "escalate")
        self.assertIn("循环保护", step33["reason"])

        # Dict jev_hint, decompose hint, and invalid jev_hint handling
        t34 = self._task(34)
        s_dict = solver.choose_next_step(self.db, t34, jev_hint={"strategy": "multi_candidate"})
        self.assertEqual(s_dict["action"], "retry")
        self.assertEqual(s_dict["strategy"], "multi_candidate")

        s_dec = solver.choose_next_step(self.db, t34, jev_hint="decompose")
        self.assertEqual(s_dec["action"], "decompose")
        self.assertEqual(s_dec["strategy"], "decompose")

        s_bad = solver.choose_next_step(self.db, t34, jev_hint="bogus_strategy")
        self.assertEqual(s_bad["strategy"], "direct")

    def test_parent_linked_experience_and_sqlite_row_inputs(self):
        # Create a minimal tasks table matching engine.py to test sqlite3.Row inputs & parent fallback
        self.db.execute(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY, project TEXT, title TEXT, prompt TEXT, kind TEXT,
                status TEXT, worker TEXT, model TEXT, revision TEXT, context TEXT,
                context_hash TEXT, checks TEXT, error TEXT, output TEXT,
                write_files TEXT, read_files TEXT, target_function TEXT, parent INTEGER, lab INTEGER
            )
            """
        )
        self.db.execute(
            """
            INSERT INTO tasks VALUES (
                70, 'Core', '', '   ', 'fix', 'failed', 'local', 'neutrino-2', 'local',
                '--- 文件: app/mod.py (AST:run) ---\ndef run(): pass', 'ctx70', '',
                'ImportError: cannot import name foo', 'out70', '["app/mod.py"]', '[]', 'run', NULL, 0
            )
            """
        )
        self.db.execute(
            """
            INSERT INTO tasks VALUES (
                71, 'Core', '重试修复导入', '修复导入路径', 'fix', 'passed', 'local', 'neutrino-2', 'local',
                '--- 文件: app/mod.py (L1-L20) ---\ndef run(): pass', 'ctx70', '',
                '', 'fixed', '["app/mod.py"]', '[]', 'run', 70, 0
            )
            """
        )
        row70 = self.db.execute("SELECT * FROM tasks WHERE id=70").fetchone()
        row71 = self.db.execute("SELECT * FROM tasks WHERE id=71").fetchone()

        att = solver.record_attempt(self.db, row70, strategy="direct")
        self.assertEqual(att["error_type"], "import_error")

        # Experience on child task #71 resolves error_type from parent #70's attempts
        exp = solver.record_experience(self.db, row71, "example_guided", succeeded=True, note="核对同目录导入")
        self.assertIsNotNone(exp)
        self.assertEqual(exp["error_type"], "import_error")
        self.assertEqual(exp["strategy"], "example_guided")

        # Escalation with sqlite3.Row and blank title/prompt falls back cleanly to task ID title
        esc = solver.escalate_task(self.db, row70, reason="row test")
        self.assertEqual(esc["title"], "任务 #70")
        self.assertEqual(esc["report"]["affected"]["write_files"], ["app/mod.py"])


class EscalationQueueAndEventLogTests(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.addCleanup(self.db.close)

    def test_escalations_deduplicate_cluster_generate_minimal_report_and_resolve(self):
        huge_ctx = "--- 文件: core/parser.py ---\n" + ("x = 1\n" * 4000)
        t1 = {
            "id": 50,
            "project": "Synapse",
            "title": "修复解析器空值异常",
            "prompt": "修复 core/parser.py 的空输入解析崩溃问题",
            "kind": "fix",
            "write_files": ["./core/parser.py", "core\\util.py"],
            "read_files": ["core/schema.py"],
            "target_function": "parse_tokens",
            "context": huge_ctx,
            "error": 'File "core/parser.py", line 42, in parse_tokens\nTypeError: NoneType not iterable',
        }
        solver.record_attempt(
            self.db, t1, strategy="direct", status="failed",
            error=t1["error"], output="bad1", checks_passed=1, checks_total=2,
        )
        solver.record_attempt(
            self.db, t1, strategy="debug_loop", status="failed",
            error=t1["error"], output="bad2", checks_passed=1, checks_total=2,
        )

        esc1 = solver.escalate_task(self.db, t1, reason="循环保护触发")
        self.assertFalse(esc1["deduplicated"])
        self.assertEqual(esc1["status"], "open")
        self.assertEqual(esc1["task_ids"], [50])
        self.assertIsInstance(esc1["report"], dict)
        self.assertEqual(esc1["report"]["problem"]["error_type"], "type_error")
        self.assertEqual(esc1["report"]["affected"]["write_files"], ["core/parser.py", "core/util.py"])
        self.assertEqual(len(esc1["report"]["progression"]), 2)
        self.assertTrue(esc1["report"]["questions"])
        self.assertIn("core/parser.py:42", "\n".join(esc1["report"]["code_references"]))
        self.assertIn("## 待架构师确认的问题", esc1["report_markdown"])
        # Minimal-context guarantee: never dump raw 24KB context body into escalation report
        self.assertLess(len(json.dumps(esc1["report"], ensure_ascii=False)), 5000)

        # Related task #51 with same (project, error_type, write_files in different order/separators) clusters into esc1!
        t2 = {
            "id": 51,
            "project": "Synapse",
            "title": "修复解析器边界类型错误",
            "prompt": "修复 core/parser.py 的空列表处理",
            "kind": "fix",
            "write_files": ["core/util.py", "core/parser.py"],
            "error": "TypeError: expected list",
        }
        solver.record_attempt(self.db, t2, strategy="direct", status="failed", error=t2["error"], output="bad3")
        esc2 = solver.escalate_task(self.db, t2, reason="达到重试上限")
        self.assertTrue(esc2["deduplicated"])
        self.assertEqual(esc2["id"], esc1["id"])
        self.assertEqual(esc2["task_ids"], [50, 51])
        self.assertEqual(len(esc2["report"]["progression"]), 3)

        # Unrelated module produces a separate escalation row
        t3 = {
            "id": 52,
            "project": "Synapse",
            "title": "修复认证模块语法错误",
            "prompt": "修复 auth.py 语法",
            "kind": "fix",
            "write_files": ["core/auth.py"],
            "error": "SyntaxError: invalid syntax",
        }
        esc3 = solver.escalate_task(self.db, t3, reason="语法错误")
        self.assertNotEqual(esc3["id"], esc1["id"])
        self.assertEqual(len(solver.list_escalations(self.db, status="open")), 2)

        # Resolve escalation #1
        with self.assertRaises(ValueError):
            solver.resolve_escalation(self.db, esc1["id"], "")
        with self.assertRaises(KeyError):
            solver.resolve_escalation(self.db, 99999, "fix it")

        resolved = solver.resolve_escalation(self.db, esc1["id"], "改用空列表兜底并补充单元测试")
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["resolution"], "改用空列表兜底并补充单元测试")

        open_list = solver.list_escalations(self.db, status="open")
        self.assertEqual([e["id"] for e in open_list], [esc3["id"]])
        all_list = solver.list_escalations(self.db)
        self.assertEqual(all_list[0]["status"], "open")
        self.assertEqual(all_list[1]["status"], "resolved")

        # Re-escalating the same fingerprint cleanly re-opens without UNIQUE constraint failure
        t4 = dict(t2, id=53)
        reopened = solver.escalate_task(self.db, t4, reason="回归复现")
        self.assertEqual(reopened["id"], esc1["id"])
        self.assertEqual(reopened["status"], "open")
        self.assertEqual(reopened["task_ids"], [50, 51, 53])

    def test_event_log_appends_filters_and_trims_to_500_rows(self):
        for i in range(1, 555):
            lvl = "warning" if i % 10 == 0 else "info"
            solver.log_event(
                self.db,
                "attempt_recorded" if i % 2 else "loop_guard",
                detail={"seq": i},
                level=lvl,
                task_id=i % 7,
                worker="local",
            )

        total = self.db.execute("SELECT count(*) FROM events").fetchone()[0]
        self.assertEqual(total, solver.EVENT_RETENTION)

        newest = solver.recent_events(self.db, limit=5)
        self.assertEqual(len(newest), 5)
        self.assertEqual(json.loads(newest[0]["detail"])["seq"], 554)
        self.assertEqual(json.loads(newest[-1]["detail"])["seq"], 550)
        self.assertEqual(newest[-1]["level"], "warn")  # 'warning' normalized to 'warn'

        # Oldest remaining event should be seq=55 (554 - 500 + 1)
        oldest_detail = self.db.execute("SELECT detail FROM events ORDER BY id ASC LIMIT 1").fetchone()[0]
        self.assertEqual(json.loads(oldest_detail)["seq"], 55)

        # Filters work cleanly
        filtered = solver.recent_events(self.db, limit=20, task_id=0, level="warn", event_type="loop_guard")
        self.assertTrue(filtered)
        for ev in filtered:
            self.assertEqual(ev["task_id"], 0)
            self.assertEqual(ev["level"], "warn")
            self.assertEqual(ev["event_type"], "loop_guard")

        snap = solver.snapshot(self.db, "BALANCED")
        self.assertEqual(snap["strategy_mode"], "BALANCED")
        self.assertEqual(snap["events_count"], 500)


class AutoDecomposeTempFallbackAndModelsTests(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.addCleanup(self.db.close)

    def _task(self, tid=200, **overrides):
        base = {
            "id": tid,
            "project": "AutoProj",
            "title": "复杂改造任务",
            "prompt": "实现模块改造",
            "kind": "code",
            "worker": "local",
            "model": "neutrino-2",
            "revision": "local",
            "status": "failed",
            "error": "",
            "output": "",
        }
        base.update(overrides)
        return base

    def test_models_chat_and_generate_temperature_and_finish_reason_fields(self):
        captured = []

        def fake_request(url, body=None, timeout=5, key=""):
            captured.append(body)
            return {
                "choices": [{"message": {"content": "def ok(): return 1"}, "finish_reason": "length"}],
                "usage": {"total_tokens": 180, "prompt_tokens": 100, "completion_tokens": 80},
            }

        builtin_prov = {
            "model": "neutrino-2",
            "url": "http://127.0.0.1:8765/v1",
            "key": "",
            "effort": True,
            "builtin": True,
            "timeout": 60,
        }
        ext_prov = dict(builtin_prov, builtin=False)

        with patch("synapse_core.providers.http.request_json", side_effect=fake_request):
            # Default temperature=None preserves builtin temperature=0 and omits for external
            adapter_mod.chat(builtin_prov, [{"role": "user", "content": "hi"}], "low", 256, 30)
            self.assertEqual(captured[-1]["temperature"], 0)
            adapter_mod.chat(ext_prov, [{"role": "user", "content": "hi"}], "low", 256, 30)
            self.assertNotIn("temperature", captured[-1])
            # Explicit temperature=0.3 overrides builtin default
            adapter_mod.chat(builtin_prov, [{"role": "user", "content": "hi"}], "low", 256, 30, temperature=0.3)
            self.assertAlmostEqual(captured[-1]["temperature"], 0.3)

            task = {
                "lab": False,
                "kind": "code",
                "selected": "low",
                "prompt": "实现 ok()",
                "checks": "",
                "context": "",
                "_temperature": 0.3,
            }
            res = adapter_mod.generate(task, "", builtin_prov)
            self.assertAlmostEqual(captured[-1]["temperature"], 0.3)
            self.assertEqual(res["finish_reason"], "length")
            self.assertEqual(res["completion_tokens"], 80)
            self.assertIn("token 上限", res["error"])
            for k in ("output", "tokens", "ms", "error", "prompt_tokens", "cached_tokens", "budget_note"):
                self.assertIn(k, res)

    def test_build_auto_subtasks_all_branches_and_planner_integration(self):
        # 1. Priority 1: signal_info["subtasks"]
        t_sig = self._task(
            201,
            write_files=["a.py", "b.py"],
            read_files=["schema.py"],
            test_command="python -m unittest test_ab.py",
        )
        subs_sig = solver.build_auto_subtasks(
            t_sig,
            signal_info={"subtasks": ["先改造 a.py 接口", "再改造 b.py 实现"], "reason": "文件较多"},
        )
        self.assertEqual(len(subs_sig), 2)
        self.assertEqual(subs_sig[0]["write_files"], ["a.py"])
        self.assertEqual(subs_sig[1]["write_files"], ["b.py"])

        # 2. Priority 2: write_files >= 2 -> one atomic subtask per file inheriting metadata
        t_files = self._task(
            202,
            write_files=["mod/a.py", "mod/b.py", "mod/c.py"],
            read_files=["mod/base.py"],
            context="--- 文件: mod/base.py ---\nclass Base: pass",
            test_command="python -m unittest test_mod.py",
        )
        subs_files = solver.build_auto_subtasks(t_files, reason="预估超限")
        self.assertEqual(len(subs_files), 3)
        self.assertEqual([s["write_files"] for s in subs_files], [["mod/a.py"], ["mod/b.py"], ["mod/c.py"]])
        for sub in subs_files:
            self.assertEqual(sub["read_files"], ["mod/base.py"])
            self.assertEqual(sub["project"], "AutoProj")
            self.assertEqual(sub["kind"], "code")
            self.assertEqual(sub["test_command"], "python -m unittest test_mod.py")
            self.assertIn("class Base", sub["context"])

        # 3a. target_function multiple symbols
        t_sym = self._task(203, write_files=["core.py"], target_function="parse, validate, serialize, export")
        subs_sym = solver.build_auto_subtasks(t_sym)
        self.assertIn(len(subs_sym), (2, 3))
        self.assertIn("parse", subs_sym[0]["target_function"])

        # 3b. context_files >= 2
        t_ctx = self._task(
            204,
            write_files=[],
            context="--- 文件: alpha.py ---\nx=1\n\n--- 文件: beta.py ---\ny=2",
        )
        subs_ctx = solver.build_auto_subtasks(t_ctx)
        self.assertEqual(len(subs_ctx), 2)

        # 3c. multi-segment prompt
        t_seg = self._task(
            205,
            write_files=["single.py"],
            prompt="1. 添加数据校验函数\n2. 补齐异常转换逻辑\n3. 补充边界单元测试",
        )
        subs_seg = solver.build_auto_subtasks(t_seg)
        self.assertEqual(len(subs_seg), 3)

        # 4. Fallback: 2 steps ("骨架与接口确认" -> "核心实现与验证")
        t_fb = self._task(206, write_files=["app.py"], prompt="实现单文件功能")
        subs_fb = solver.build_auto_subtasks(t_fb, reason="输出截断")
        self.assertEqual(len(subs_fb), 2)
        self.assertIn("骨架与接口确认", subs_fb[0]["title"])
        self.assertIn("核心实现与验证", subs_fb[1]["title"])
        self.assertEqual(subs_fb[1]["write_files"], ["app.py"])

        # Verify direct compatibility with planner.split_task_into_subtasks
        plan_db = sqlite3.connect(":memory:")
        self.addCleanup(plan_db.close)
        planner.init(plan_db)
        seq = {"id": 500}

        def mock_insert(_db, task_dict):
            seq["id"] += 1
            return seq["id"]

        for parent, subs in ((t_files, subs_files), (t_fb, subs_fb)):
            res = planner.split_task_into_subtasks(plan_db, mock_insert, parent, subs)
            self.assertEqual(len(res["child_ids"]), len(subs))

    def test_choose_next_step_finish_reason_length_and_strict_temp_fallback(self):
        # Always includes temperature=None on standard deterministic paths
        t0 = self._task(210)
        s0 = solver.choose_next_step(self.db, t0, strategy_mode="LOCAL_FIRST")
        self.assertEqual(s0["action"], "retry")
        self.assertIsNone(s0["temperature"])

        # finish_reason == "length" prioritizes decompose when can_decompose=True
        t_len = self._task(211, finish_reason="length", error="输出截断")
        solver.record_attempt(self.db, t_len, strategy="direct", status="failed", error="partial", output="cut")
        s_len = solver.choose_next_step(self.db, t_len, strategy_mode="LOCAL_FIRST", can_decompose=True)
        self.assertEqual(s_len["action"], "decompose")
        self.assertEqual(s_len["strategy"], "decompose")
        self.assertIsNone(s_len["temperature"])

        # finish_reason == "length" with can_decompose=False escalates cleanly
        s_len_no = solver.choose_next_step(self.db, t_len, strategy_mode="LOCAL_FIRST", can_decompose=False)
        self.assertEqual(s_len_no["action"], "escalate")
        self.assertIsNone(s_len_no["temperature"])

        # P2 non-zero temperature fallback: ONLY when decompose is unavailable!
        t_loop = self._task(212)
        solver.record_attempt(self.db, t_loop, strategy="direct", status="failed", error="AssertionError: x", output="same")
        solver.record_attempt(self.db, t_loop, strategy="debug_loop", status="failed", error="AssertionError: x", output="same")

        # (a) can_decompose=True & decompose untried -> decompose IS available -> must NOT use non-zero temp!
        s_avail = solver.choose_next_step(self.db, t_loop, strategy_mode="LOCAL_FIRST", can_decompose=True, allow_temp_fallback=True)
        self.assertEqual(s_avail["action"], "escalate")
        self.assertIsNone(s_avail["temperature"])

        # (b) can_decompose=False & allow_temp_fallback=False -> must NOT use non-zero temp
        s_disabled = solver.choose_next_step(self.db, t_loop, strategy_mode="LOCAL_FIRST", can_decompose=False, allow_temp_fallback=False)
        self.assertEqual(s_disabled["action"], "escalate")
        self.assertIsNone(s_disabled["temperature"])

        # (c) can_decompose=False & allow_temp_fallback=True & within max_attempts -> triggers temp=0.3!
        s_temp = solver.choose_next_step(self.db, t_loop, strategy_mode="LOCAL_FIRST", can_decompose=False, allow_temp_fallback=True)
        self.assertEqual(s_temp["action"], "retry")
        self.assertEqual(s_temp["strategy"], "rollback_retry")
        self.assertAlmostEqual(s_temp["temperature"], 0.3)
        self.assertIn("拆分策略不可用，启用非零温度(0.3)换路评估", s_temp["reason"])

        # (d) Once a non-zero temp attempt is recorded ([temp=0.3] in summary), MUST NOT trigger a second time
        solver.record_attempt(
            self.db, t_loop, strategy="rollback_retry", status="failed",
            error="AssertionError: x", output="same",
            summary="[temp=0.3] AssertionError: x",
        )
        s_after_temp = solver.choose_next_step(self.db, t_loop, strategy_mode="LOCAL_FIRST", can_decompose=False, allow_temp_fallback=True)
        self.assertEqual(s_after_temp["action"], "escalate")
        self.assertIsNone(s_after_temp["temperature"])

        # (e) decompose already tried + loop detected -> triggers temp=0.3
        t_dec_tried = self._task(213)
        solver.record_attempt(self.db, t_dec_tried, strategy="decompose", status="failed", error="AssertionError: y", output="dup")
        solver.record_attempt(self.db, t_dec_tried, strategy="debug_loop", status="failed", error="AssertionError: y", output="dup")
        s_dec_temp = solver.choose_next_step(self.db, t_dec_tried, strategy_mode="LOCAL_FIRST", can_decompose=True, allow_temp_fallback=True)
        self.assertEqual(s_dec_temp["action"], "retry")
        self.assertEqual(s_dec_temp["strategy"], "rollback_retry")
        self.assertAlmostEqual(s_dec_temp["temperature"], 0.3)


if __name__ == "__main__":
    unittest.main()
