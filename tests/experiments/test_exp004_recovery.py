"""Offline regression checks for ai/gemini 8fd58e1. Run via unittest discovery."""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import experiments.exp004.runner as r

class Exp004ResumeRegressionTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="review004_")))
        self.cp = self.root / "review.json"
        rates = {"cache_hit": .006, "cache_miss": .30, "output": 1.20}
        pricing = dict(source="test", model="mock", peak_usd_per_1m=rates, offpeak_usd_per_1m=rates)
        endpoint = dict(model="mock", revision="r1", url="https://invalid.example/v1")
        stack.enter_context(patch.object(r, "resolve_experiment_endpoints", return_value=(endpoint, None, pricing, True)))
        self.chat = stack.enter_context(patch.object(r.models, "chat"))
        stack.enter_context(patch.object(r.models, "decision", side_effect=AssertionError("unexpected judge")))
        self.response = dict(choices=[dict(message=dict(content="offline"), finish_reason="stop")],
                             usage=dict(prompt_tokens=100, completion_tokens=20, prompt_cache_hit_tokens=0))
        self.chat.return_value = self.response
        stack.enter_context(patch.object(r.time,"sleep"))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))


    def test_combined_arm_change_rejected_before_any_spend(self):
        args = ["--pilot-k","--pilot-c","--problems","C01","--out",str(self.cp),
                "--live","--exec-mode","export_only","--export-dir",str(self.root/"exports"),"--max-usd","1"]
        self.assertEqual(r.main(args),0)
        data = json.loads(self.cp.read_text(encoding="utf-8"))
        data["pilot_k"]["arms"].pop()
        self.cp.write_text(json.dumps(data),encoding="utf-8")
        before = self.cp.read_bytes()
        self.chat.reset_mock()
        rc = r.main(args+["--resume","--arms","C001"])
        self.assertEqual((rc,self.chat.call_count,self.cp.read_bytes()==before),(2,0,True))

    def check_terminal_timeout(self, run, pid, key):
        self.chat.side_effect = [self.response]+[TimeoutError("timeout") for _ in range(4)]
        try:
            report=run([pid],dry_run=False,checkpoint_path=self.cp,max_usd=1)
        except TimeoutError:
            pass
        else:
            self.assertFalse(report["ok"])
        self.assertEqual(self.chat.call_count,5)
        self.assertTrue(self.cp.is_file(),"No checkpoint after one response followed by four timeouts")
        sec=json.loads(self.cp.read_text(encoding="utf-8"))[key]
        self.assertFalse(sec["ok"])
        self.assertEqual(sec["cost"]["calls"],1)
        self.assertEqual(sec["cost"]["failed_calls"],4)
        self.assertGreater(sec["cost"]["reserved_unaccounted_usd"],0)
        self.chat.side_effect=None
        resumed=run([pid],dry_run=False,checkpoint_path=self.cp,max_usd=1,resume=True)
        self.assertEqual(resumed["cost"]["failed_calls"],4)
        self.assertEqual(resumed["cost"]["reserved_unaccounted_usd"],sec["cost"]["reserved_unaccounted_usd"])
        self.assertEqual(resumed["cost"]["calls"], self.chat.call_count-4)

    def test_k_terminal_timeout(self):
        self.check_terminal_timeout(r.run_pilot_k,"C01","pilot_k")

    def test_r_terminal_timeout(self):
        self.check_terminal_timeout(r.run_pilot_r,"R01","pilot_r")

    def test_no_hidden_tests_is_not_a_scored_failure(self):
        def fake(cmd,*args,**kwargs):
            if cmd[1]=="info":
                return subprocess.CompletedProcess(cmd,0,"mock","")
            if "public_tests" in cmd:
                return subprocess.CompletedProcess(cmd,0,"","Ran 2 tests in 0.001s\nOK")
            return subprocess.CompletedProcess(cmd,0,"","Ran 0 tests in 0.001s\nOK")
        with patch.object(r.shutil,"which",return_value="docker"),patch.object(r.subprocess,"run",side_effect=fake):
            result = r.run_pilot_c(["C01"],arms_pair=("C001",),dry_run=False,max_usd=1,checkpoint_path=self.cp)
        self.assertEqual((result["ok"],len(result["deliveries"])),(False,0))
        self.assertTrue(result["infra_errors"])

    def test_combined_resume_restores_each_paid_call_once(self):
        args = ["--pilot-k", "--pilot-c", "--problems", "C01", "--out", str(self.cp),
                "--live", "--exec-mode", "export_only", "--export-dir", str(self.root / "exports"),
                "--max-usd", "1"]
        self.assertEqual(r.main(args), 0)
        calls = self.chat.call_count
        original = json.loads(self.cp.read_text(encoding="utf-8"))["pilot_c"]["total_cost"]
        self.assertEqual(original["calls"], calls)
        self.assertEqual(r.main(args + ["--resume"]), 0)
        current = json.loads(self.cp.read_text(encoding="utf-8"))["pilot_c"]["total_cost"]
        self.assertEqual(self.chat.call_count, calls)
        self.assertEqual(current["calls"], calls)
        self.assertEqual(current["peak_usd_committed"], original["peak_usd_committed"])

    def test_normal_hidden_assertion_still_counts_as_scored(self):
        def fake(cmd, *args, **kwargs):
            if cmd[1] == "info":
                return subprocess.CompletedProcess(cmd, 0, "mock", "")
            if "public_tests" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "Ran 2 tests in 0.001s\nOK")
            return subprocess.CompletedProcess(cmd, 1, "", "Ran 2 tests in 0.001s\nFAILED (failures=1)")

        with patch.object(r.shutil, "which", return_value="docker"), patch.object(r.subprocess, "run", side_effect=fake):
            result = r.run_pilot_c(["C01"], arms_pair=("C001",), dry_run=False, max_usd=1)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["deliveries"]), 1)
        self.assertFalse(result["deliveries"][0]["hidden_pass_all"])
