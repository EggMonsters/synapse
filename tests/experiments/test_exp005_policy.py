import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import synapse_core.providers.adapter as adapter_mod
from experiments.exp005.policy import EvaluationError, PublicResult, Stage, Workflow


class PolicyTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.work = self.root / "public"
        (self.work / "src").mkdir(parents=True)
        self.files = ("src/a.py", "src/b.py")
        for name in self.files:
            (self.work / name).write_text("x=1", encoding="utf8")
        self.calls = []
        self.times = 0
        self.worker = dict(name="Offline", url="http://127.0.0.1:1/v1",
                           model="offline-fixture", context_limit=16384)
        deny = patch("urllib.request.urlopen", side_effect=AssertionError("Network disabled"))
        deny.start()
        self.addCleanup(deny.stop)

    def generate(self, task, parent, provider, *, output_cap):
        self.calls.append((task, parent, output_cap))
        return dict(output="answer", error="", tokens=120, completion_tokens=100,
                    prompt_tokens=20, finish_reason="stop", ms=12)

    def workflow(self, arm="B", generate=None):
        return Workflow(self.root / arm, self.work, arm, self.files, worker=self.worker,
                        clock=lambda: self.times, generate=generate or self.generate)

    @staticmethod
    def run_public(w, evaluate, stage=1, review=False, accept=True):
        return w.run_stage(stage, "Change the interface", context=lambda: "public context",
                           evaluate=evaluate, verify=lambda role, answer: accept,
                           review_prompt="Check public contracts." if review else None)

    @staticmethod
    def passed(*args):
        return PublicResult("final", True, "public ok", tests_run=2)

    def test_real_queue_solver_joint_repair_and_single_baseline(self):
        def evaluator():
            replies = iter([PublicResult(str(i), False, "contract error",
                                         (("test_api", "AssertionError"),), tests_run=1)
                            for i in range(2)] + [self.passed()])
            return lambda *_: next(replies)
        for arm, roles in [("A", ["draft", "repair", "repair"]),
                           ("B", ["draft", "repair", "diagnose", "repair"])]:
            self.calls.clear()
            w = self.workflow(arm)
            result = self.run_public(w, evaluator())
            self.assertTrue(result["public_passed"])
            self.assertFalse(result["first_public"])
            self.assertEqual([x["role"] for x in result["events"]], roles)
            self.assertEqual(result["output_tokens"], len(roles) * 100)
            self.assertEqual(result["events"][-1]["attempts"], 3)
            self.assertEqual(self.calls[-1][0]["write_files"], list(self.files))
            if arm == "B":
                self.assertEqual(self.calls[2][0]["write_files"], [])
                self.assertEqual(self.calls[2][2], 2048)
                self.assertIn("Independent diagnosis", self.calls[-1][0]["prompt"])
                self.assertEqual(result["events"][-1]["parent"], result["events"][1]["task_id"])

    def test_distinct_snapshots_identical_sets_and_budget(self):
        def obs(key, errors):
            return PublicResult(key, False, "failed", tuple((e, "Error") for e in errors), tests_run=2)
        s = Stage("B")
        for key, sig in [("a","xy"), ("a","yx"), ("b","x"), ("c",""), ("d","xy")]:
            self.assertEqual(s.observe(obs(key, sig)), "repair")
        self.assertEqual(s.observe(obs("e", "yx")), "diagnose")
        s.diagnosed = True
        self.assertEqual(s.observe(obs("f","xy")), "repair")
        for override in ({"calls":4}, {"tokens":15000}, {"deadline":0}):
            s = Stage("B")
            s.observe(obs("a", "x"))
            vars(s).update(override)
            self.assertNotEqual(s.observe(obs("b","x")), "diagnose")

    def test_cache_hit_revalidated_and_change_invalidates(self):
        w = self.workflow()
        r = self.run_public(w, self.passed, review=True)
        self.assertTrue(r["first_public"])
        self.assertEqual(r["calls"], 2)
        r = self.run_public(w, self.passed, stage=2, review=True, accept=False)
        self.assertTrue(r["events"][0]["hit"])
        self.assertFalse(r["events"][0]["accepted"])
        self.assertEqual(r["calls"], 1)
        self.assertNotIn("answer", self.calls[-1][0]["prompt"])

    def test_changed_source_misses_even_with_identical_prompt(self):
        w = self.workflow()
        self.run_public(w, self.passed, review=True)
        (self.work / self.files[1]).write_text("x=2", encoding="utf8")
        r = self.run_public(w, self.passed, stage=2, review=True)
        self.assertFalse(r["events"][0]["hit"])
        self.assertEqual(r["calls"], 2)

    def test_rejected_answer_never_reused(self):
        w = self.workflow()
        self.run_public(w, self.passed, review=True, accept=False)
        r = self.run_public(w, self.passed, stage=2, review=True)
        self.assertFalse(r["events"][0]["hit"])

    def test_truncation_and_cost_exhaustion(self):
        def truncated(*args, **kw):
            return dict(self.generate(*args, **kw), finish_reason="length",
                        completion_tokens=kw["output_cap"])
        w = self.workflow(generate=truncated)
        result = self.run_public(w, lambda *_: self.fail("incomplete candidate"))
        self.assertEqual(result["calls"], 2)
        self.assertFalse(result["public_passed"])
        self.assertEqual(result["output_tokens"], 16384)
        self.assertFalse(result["first_public"])

    def test_no_patch_and_timeout_do_not_skip_second_stage(self):
        w = self.workflow()
        def empty(*args):
            return PublicResult("", False, "no patch", complete=False)
        first = self.run_public(w, empty)
        self.assertEqual(first["calls"], 5)
        self.assertFalse(first["diagnosed"])
        def late(*args):
            self.times += 1201
            return self.passed()
        self.assertFalse(self.run_public(w, late, 2)["public_passed"])

    def test_infra_exception_blocks_further_grading(self):
        for arm in ("A", "B"):
            w = self.workflow(arm)
            def unavailable(*args):
                if arm == "A":
                    raise EvaluationError("sandbox unavailable")
                return PublicResult("snapshot", True, "no tests", tests_run=0)
            with self.assertRaises(EvaluationError):
                self.run_public(w, unavailable)
            with self.assertRaises(EvaluationError):
                self.run_public(w, self.passed, 2)

    def test_unknown_usage_retains_reservation(self):
        w = self.workflow(generate=lambda *a, **k: {})
        with self.assertRaises(EvaluationError):
            self.run_public(w, self.passed)
        self.assertEqual(w.engine.stage.tokens, 8192)
        with w.engine.connect() as db:
            event = db.execute("SELECT data FROM exp005_events").fetchone()[0]
        self.assertIn("reserved", event)

    def test_timeout_reserves_tokens_without_reporting_generation(self):
        def timeout(*args, **kwargs):
            raise TimeoutError()
        w = self.workflow(generate=timeout)
        result = self.run_public(w, self.passed)
        self.assertFalse(result["public_passed"])
        self.assertEqual(result["calls"], 1)
        self.assertEqual(result["output_tokens"], 0)
        self.assertEqual(result["reserved_tokens"], 8192)

    def test_async_queue_fallback_with_mock_transport(self):
        response = {"choices": [{"message": {"content": "candidate"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60}}
        with patch.object(adapter_mod, "chat", return_value=response) as chat:
            w = self.workflow(generate=adapter_mod.generate)
            result = self.run_public(w, self.passed)
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(chat.call_args.args[3], 8192)
        self.assertIn("Python", result["events"][0]["route"])
        self.assertEqual(result["output_tokens"], 20)
        self.assertTrue(result["public_passed"])

    def test_model_limit_default_and_override(self):
        task = dict(selected="low", _raw_direct=True, prompt="p", lab=False)
        response = {"choices":[{"message":{"content":"ok"}, "finish_reason":"stop"}]}
        with patch.object(adapter_mod, "chat", return_value=response) as chat:
            for kw, expected in [({},4096), ({"output_cap":8192},8192), ({"output_cap":123},123)]:
                adapter_mod.generate(task, "", {}, **kw)
                self.assertEqual(chat.call_args.args[3], expected)
            with self.assertRaises(ValueError):
                adapter_mod.generate(task, "", {}, output_cap=8193)

    def test_existing_state_and_out_of_order_rejected(self):
        w = self.workflow()
        with self.assertRaises(FileExistsError):
            self.workflow()
        with self.assertRaises(EvaluationError):
            self.run_public(w, self.passed, 2)
        with self.assertRaises(ValueError):
            Workflow(self.root / "bad", self.work, "A", ["src/../tests/a.py"],
                     worker=self.worker, generate=self.generate)
