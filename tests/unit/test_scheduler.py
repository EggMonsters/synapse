"""Acceptance and regression tests for the async scheduler."""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import synapse_core.providers.adapter as adapter_mod
import synapse_core.providers.config as providers
import synapse_core.scheduling.judge as judge_mod
import synapse_core.scheduling.scheduler as scheduler
from synapse_core.core.engine import Engine
from synapse_core.scheduling.circuit_breaker import CircuitBreaker


REAL_DECISION = judge_mod.decision
REAL_GENERATE = adapter_mod.generate


class CircuitBreakerTests(unittest.TestCase):
    def test_success_resets_streak_and_cooldown_expires_per_key(self):
        breaker = CircuitBreaker()
        for now in (1, 2):
            self.assertFalse(breaker.record_failure("a", now))
        breaker.record_success("a")
        for now in (3, 4):
            self.assertFalse(breaker.record_failure("a", now))
        self.assertTrue(breaker.record_failure("a", 5))
        self.assertEqual(breaker.cooldown_remaining("a", 5), 60)
        self.assertFalse(breaker.is_open("b", 5))
        self.assertTrue(breaker.is_open("a", 64.9))
        self.assertFalse(breaker.is_open("a", 65))
        self.assertFalse(breaker.record_failure("a", 66))


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env_patch = patch.object(os, "environ", {**os.environ, "SYNAPSE_JEV_URL": "http://127.0.0.1:19002"})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.discover = self._patch("synapse_core.providers.discovery.discover", return_value=dict(
            id=os.getenv("SYNAPSE_MODEL", ""), url=os.getenv("SYNAPSE_MODEL_URL", "").rstrip("/"),
            online=True, context=8192, error="", revision="local", effort=True))
        self.judge_online = self._patch("synapse_core.providers.discovery.judge_online", return_value=True)
        self.decision = self._patch("synapse_core.scheduling.judge.decision", return_value=("fix", 0.95, 42))
        self.generate = self._patch("synapse_core.providers.adapter.generate", return_value=dict(
            output="ok", tokens=10, ms=5, error=""))
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")
        self.addCleanup(self._stop_engine)
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"mode": "async"})

    def _patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def _stop_engine(self):
        self.engine.stopping.set()
        self.engine.wake.set()
        self.engine.scheduler.event.set()
        for thread in (self.engine.worker, self.engine.scheduler.worker):
            if isinstance(thread, threading.Thread) and thread.is_alive():
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())

    def _task(self, task_id):
        with self.engine.connect() as db:
            return dict(db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def test_nonblocking_classifier_and_late_response_ignored(self):
        t1 = self.engine.submit({"prompt": "Add parser module"})
        t2 = self.engine.submit({"prompt": "Add lexer module"})
        self.assertEqual((t1["kind"], t1["mode"]), ("auto", "async"))
        self.assertEqual((t2["kind"], t2["mode"]), ("auto", "async"))

        gen1_started = threading.Event()
        allow_gen1 = threading.Event()
        decision_started = threading.Event()
        release_decision = threading.Event()
        t2_finished = threading.Event()
        after_release = threading.Event()
        self.addCleanup(allow_gen1.set)
        self.addCleanup(release_decision.set)

        def slow_decision(prompt, timeout, provider):
            decision_started.set()
            self.assertTrue(release_decision.wait(timeout=5))
            return ("fix", 0.95, 42)

        def controlled_generate(task, context, provider):
            if task["id"] == t1["id"]:
                gen1_started.set()
                self.assertTrue(allow_gen1.wait(timeout=5))
            return dict(output="ok", tokens=10, ms=5, error="")

        self.decision.side_effect = slow_decision
        self.generate.side_effect = controlled_generate

        orig_execute = self.engine.execute
        def tracked_execute(task):
            try:
                return orig_execute(task)
            finally:
                if task["id"] == t2["id"]:
                    t2_finished.set()

        orig_next_task = self.engine.scheduler.next_task
        def tracked_next_task():
            if release_decision.is_set():
                after_release.set()
            return orig_next_task()

        self.engine.execute = tracked_execute
        self.engine.scheduler.next_task = tracked_next_task
        self.engine.start()

        self.assertTrue(gen1_started.wait(timeout=5))
        self.assertTrue(decision_started.wait(timeout=5))
        allow_gen1.set()

        self.assertTrue(t2_finished.wait(timeout=5))
        self.assertFalse(release_decision.is_set())
        before = self._task(t2["id"])
        self.assertEqual(before["status"], "review")
        self.assertEqual(before["kind"], "code")
        self.assertEqual(before["planned"], "")
        self.assertEqual(before["output"], "ok")
        self.assertIn("回退 Python", before["reason"])

        release_decision.set()
        self.assertTrue(after_release.wait(timeout=5))
        after = self._task(t2["id"])
        self.assertEqual(after["status"], "review")
        self.assertEqual(after["kind"], before["kind"])
        self.assertEqual(after["planned"], "")
        self.assertEqual(after["reason"], before["reason"])
        self.assertEqual(after["output"], "ok")

    def test_lookahead_bounded_to_four(self):
        tasks = [self.engine.submit({"prompt": f"Add module {i}"}) for i in range(6)]
        self.assertEqual(self.engine.claim()["id"], tasks[0]["id"])
        prepared = []
        for _ in range(6):
            task = self.engine.scheduler.next_task()
            if task is None:
                break
            kind, reason = self.engine.scheduler.prepare(task)
            with self.engine.connect(True) as db:
                db.execute("UPDATE tasks SET planned=?,reason=? WHERE id=?",
                           (kind, reason, task["id"]))
            prepared.append(task["id"])
        self.assertEqual(prepared, [t["id"] for t in tasks[1:5]])
        self.assertNotIn(tasks[5]["id"], prepared)
        self.assertIsNone(self.engine.scheduler.next_task())
        self.assertEqual(self.decision.call_count, 4)

    def test_timeout_fallback_and_breaker_after_three_failures(self):
        self.decision.side_effect = TimeoutError("timeout")
        task = self.engine.submit({"prompt": "Add parser helper"})
        for _ in range(3):
            kind, reason = self.engine.scheduler.prepare(task)
            self.assertEqual(kind, "code")
            self.assertIn("决策超时", reason)
            self.assertIn("回退 Python", reason)
        kind, reason = self.engine.scheduler.prepare(task)
        self.assertEqual(kind, "code")
        self.assertIn("决策暂时熔断", reason)
        self.assertIn("回退 Python", reason)
        self.assertEqual(self.decision.call_count, 3)
        self.assertEqual(self.engine.scheduler.stats["calls"], 3)
        self.assertEqual(self.engine.scheduler.stats["failures"], 3)

    def test_explicit_kind_bypasses_classifier(self):
        self.engine.submit({"prompt": "Add parser"})
        explicit = self.engine.submit({"prompt": "Add parser", "kind": "docs"})
        self.engine.claim()
        self.assertIsNone(self.engine.scheduler.next_task())
        self.assertEqual(self.engine.scheduler.prepare(explicit), ("docs", "指定类型"))
        self.assertEqual(self.engine.scheduler.classify(explicit), ("docs", "指定类型"))
        self.decision.assert_not_called()

    def test_verified_same_project_approved_classification_cache(self):
        t1 = self.engine.submit({"prompt": "Add parser", "project": "alpha", "kind": "fix"})
        self.engine.execute(self.engine.claim())
        t2 = self.engine.submit({"prompt": "Add parser", "project": "alpha"})
        with self.engine.connect() as db:
            self.assertIsNone(scheduler.shortcut(db, t2))

        self.engine.action(t1["id"], "approve", {"evidence": "verified"})
        expected = ("fix", f"已验收分类缓存 #{t1['id']}")
        self.assertEqual(self.engine.scheduler.prepare(t2), expected)
        self.assertEqual(self.engine.scheduler.classify(t2), expected)
        self.assertEqual(self.engine.scheduler.stats["hits"], 1)
        self.decision.assert_not_called()

        other = self.engine.submit({"prompt": "Add parser", "project": "beta"})
        kind, reason = self.engine.scheduler.prepare(other)
        self.assertEqual(kind, "fix")
        self.assertFalse(reason.startswith("已验收分类缓存"))
        self.assertEqual(self.decision.call_count, 1)

    def test_low_confidence_without_margin_rejected(self):
        self.decision.return_value = ("review", 0.51, 30)
        task = self.engine.submit({"prompt": "核查余额扣减接口的并发与越权隐患"})
        kind, reason = self.engine.scheduler.prepare(task)
        self.assertEqual(kind, "code")
        self.assertIn("置信度不足 51%", reason)
        self.assertIn("回退 Python", reason)

    def _prepare_with_jev(self, choice, probs):
        confidence = probs[choice]
        response = {"answers": {"kind": {"type": "choice", "choice": choice,
                                         "confidence": confidence, "probabilities": probs}},
                    "usage": {"input_tokens": 200, "output_tokens": 0}}
        task = self.engine.submit({"prompt": "核查余额扣减接口的并发与越权隐患"})
        self.decision.side_effect = REAL_DECISION
        with patch("synapse_core.providers.http.request_json", return_value=response):
            return self.engine.scheduler.prepare(task)

    def test_jev_strong_margin_accepts_low_confidence(self):
        probs = dict(plan=0.1607, code=0.0893, fix=0.203, review=0.5096, docs=0.0374)
        probs["review"] = 0.51
        kind, reason = self._prepare_with_jev("review", probs)
        self.assertEqual(kind, "review")
        self.assertIn("预分析", reason)
        self.assertNotIn("回退 Python", reason)

    def test_jev_weak_margin_or_low_confidence_rejected(self):
        weak = dict(plan=0.05, code=0.05, fix=0.37, review=0.51, docs=0.02)  # margin 0.14
        kind, reason = self._prepare_with_jev("review", weak)
        self.assertEqual(kind, "code")
        self.assertIn("置信度不足", reason)
        floor = dict(plan=0.3, code=0.1, fix=0.1, review=0.44, docs=0.06)  # conf < 0.45
        kind, reason = self._prepare_with_jev("review", floor)
        self.assertIn("置信度不足", reason)

    def test_jev_accept_helper(self):
        self.assertTrue(judge_mod.jev_accept(None))
        self.assertTrue(judge_mod.jev_accept(0.55))
        self.assertFalse(judge_mod.jev_accept(0.51))
        self.assertFalse(judge_mod.jev_accept(0.51, 0.19))
        self.assertTrue(judge_mod.jev_accept(0.51, 0.20))
        self.assertFalse(judge_mod.jev_accept(0.44, 0.50))
        self.assertAlmostEqual(judge_mod.decision_margin(
            {"choice": "a", "probabilities": {"a": 0.6, "b": 0.3, "c": 0.1}}), 0.3)
        self.assertIsNone(judge_mod.decision_margin({"choice": "a"}))
        self.assertIsNone(judge_mod.decision_margin({"choice": "z", "probabilities": {"a": 0.6, "b": 0.4}}))

    def test_direct_mode_bypasses_python_middleware_and_jev(self):
        # Even if prompt has explicit "修复" keyword (which Python rule_kind would classify as fix),
        # direct mode skips Python rules, Jev, caches, and layered prompt.
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"mode": "direct"})
        task = self.engine.submit({"prompt": "修复解析器空输入崩溃问题", "project": "alpha"})
        self.assertEqual(task["mode"], "direct")
        kind, reason = self.engine.scheduler.classify(task)
        self.assertEqual(kind, "code")
        self.assertIn("无中间层直连", reason)
        self.assertEqual(self.decision.call_count, 0)

        captured_messages = []
        def fake_chat(provider, messages, effort, max_tokens, timeout):
            captured_messages.append(messages)
            return {
                "choices": [{"message": {"content": "raw direct reply"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 20, "prompt_tokens": 10},
            }

        claimed = self.engine.claim()
        self.generate.side_effect = REAL_GENERATE
        with patch("synapse_core.providers.adapter.chat", side_effect=fake_chat):
            self.engine._execute_and_release(claimed)
        self.assertEqual(len(captured_messages), 1)
        # Raw single user message without Synapse system wrapper
        self.assertEqual(len(captured_messages[0]), 1)
        self.assertEqual(captured_messages[0][0]["role"], "user")
        self.assertEqual(captured_messages[0][0]["content"], "修复解析器空输入崩溃问题")

    def test_jev_only_mode_uses_raw_jev_without_python_fallback_or_cache(self):
        # Seed a passed task so Python decision cache would normally match
        first = self.engine.submit({"prompt": "审查并发锁问题", "project": "alpha", "kind": "review"})
        with self.engine.connect(True) as db:
            db.execute("UPDATE tasks SET status='passed', scored=1 WHERE id=?", (first["id"],))
            providers.change(db, "select", {"mode": "jev_only"})

        # Low-confidence Jev output (0.42) is STILL accepted in jev_only mode (no Python confidence gate)
        self.decision.return_value = ("plan", 0.42, 25)
        t1 = self.engine.submit({"prompt": "审查并发锁问题", "project": "alpha"})
        kind1, reason1 = self.engine.scheduler.classify(t1)
        self.assertEqual(kind1, "plan")
        self.assertIn("独立决策", reason1)
        self.assertEqual(self.decision.call_count, 1)

        # If Jev fails, jev_only does NOT silently fall back to Python rule_kind ("fix")
        self.decision.side_effect = RuntimeError("jev down")
        t2 = self.engine.submit({"prompt": "修复内存泄漏 bug", "project": "alpha", "mode": "jev_only"})
        kind2, reason2 = self.engine.scheduler.classify(t2)
        self.assertEqual(kind2, "code")
        self.assertIn("不回退 Python", reason2)

    def test_per_task_mode_override_validation(self):
        t = self.engine.submit({"prompt": "hello", "mode": "direct"})
        self.assertEqual(t["mode"], "direct")
        with self.assertRaises(ValueError):
            self.engine.submit({"prompt": "hello", "mode": "nonexistent_mode"})


if __name__ == "__main__":
    unittest.main()
