"""Offline unit and integration tests for exp005_runner.py (no live model or network calls)."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import experiments.common.checkpoint as exp_checkpoint
import experiments.common.endpoints as exp_endpoints
import experiments.common.sandbox as exp_sandbox
import experiments.common.telemetry_hw as exp_hw
import experiments.exp005.runner as r5
import synapse_core.providers.adapter as adapter_mod
import synapse_core.providers.config as providers
import synapse_core.scheduling.judge as judge_mod


class Exp005RunnerUnitTests(unittest.TestCase):
    def setUp(self):
        deny = mock.patch("urllib.request.urlopen", side_effect=AssertionError("Network disabled in tests"))
        deny.start()
        self.addCleanup(deny.stop)

    def _make_remote_env(self, tmp_path: Path, model_name: str = "deepseek-flash", rev: str = "v1") -> tuple[str, Path]:
        db_path = tmp_path / "tasks.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            with db:
                providers.init(db)
                providers.change(db, "save", {
                    "name": "CloudMock",
                    "protocol": "chat",
                    "url": "https://api.example.com/v1",
                    "model": model_name,
                    "revision": rev,
                })
                cfg = providers.load(db)
                cid = next(iter(cfg["custom"]))
        pricing_file = tmp_path / "pricing.json"
        pricing_file.write_text(json.dumps({
            "model": model_name,
            "source": "unit-test",
            "peak_usd_per_1m": {"cache_hit": 0.006, "cache_miss": 0.30, "output": 1.20},
            "offpeak_usd_per_1m": {"cache_hit": 0.003, "cache_miss": 0.15, "output": 0.60},
        }), encoding="utf-8")
        return cid, pricing_file

    def _make_synthetic_bundle(self, tmp_path: Path, sid: str = "R1-S1") -> dict:
        pub = tmp_path / "exp005" / "public" / sid
        priv = tmp_path / "exp005" / "private" / sid
        (pub / "src" / "demo_pkg").mkdir(parents=True)
        (pub / "tests").mkdir(parents=True)
        priv.mkdir(parents=True)
        (pub / "src" / "demo_pkg" / "__init__.py").write_text("", encoding="utf-8")
        (pub / "src" / "demo_pkg" / "core.py").write_text(
            "def parse_val(text: str) -> str:\n    return text.strip()\n",
            encoding="utf-8",
        )
        (pub / "src" / "demo_pkg" / "helper.py").write_text(
            "def helper(x: int) -> int:\n    return x + 1\n",
            encoding="utf-8",
        )
        (pub / "tests" / "test_base.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        (pub / "TASK.md").write_text("Fix parse_val to preserve internal spaces.\n", encoding="utf-8")
        (pub / "allowed.json").write_text(
            json.dumps(["src/demo_pkg/core.py", "src/demo_pkg/helper.py"]), encoding="utf-8"
        )
        (pub / "test_public_1.py").write_text(
            "from demo_pkg.core import parse_val\ndef test_p1():\n    assert parse_val('a') == 'a'\n",
            encoding="utf-8",
        )
        (priv / "stage2.md").write_text("Extend helper to handle negative values.\n", encoding="utf-8")
        (priv / "test_public_2.py").write_text(
            "from demo_pkg.helper import helper\ndef test_p2():\n    assert helper(1) == 2\n",
            encoding="utf-8",
        )
        (priv / "test_hidden_1.py").write_text("def test_h1():\n    assert True\ndef test_h2():\n    assert True\n", encoding="utf-8")
        (priv / "test_hidden_2.py").write_text("def test_h3():\n    assert True\ndef test_h4():\n    assert True\n", encoding="utf-8")
        meta = {
            "base": "abc",
            "commit": "def",
            "repo": "example/demo",
            "public_sha256": "pubsha_" + sid,
            "allowed": ["src/demo_pkg/core.py", "src/demo_pkg/helper.py"],
            "license": "LICENSE",
            "regression": ["tests/test_base.py"],
        }
        (priv / "manifest.json").write_text(json.dumps(meta), encoding="utf-8")
        return {
            "scenario_id": sid,
            "repo_slot": sid[:2],
            "change_type": "local_fix",
            "repo_ref": "https://github.com/example/demo",
            "image_digest": "sha256:pinnedtestdigest",
            "public_sha256": meta["public_sha256"],
            "private_eval_digest": "privsha_" + sid,
            "public_dir": pub,
            "private_dir": priv,
            "allowed": list(meta["allowed"]),
            "manifest": meta,
        }

    def test_models_generate_extracts_deepseek_cache_hit_and_reasoning_tokens(self):
        task = {"selected": "low", "_raw_direct": True, "prompt": "hi", "lab": False}
        resp_ds = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 1000,
                "prompt_cache_hit_tokens": 768,
                "completion_tokens": 120,
                "completion_tokens_details": {"reasoning_tokens": 80},
                "total_tokens": 1120,
            },
        }
        with mock.patch.object(adapter_mod, "chat", return_value=resp_ds):
            out = adapter_mod.generate(task, "", {}, output_cap=4096)
        self.assertEqual(out["prompt_tokens"], 1000)
        self.assertEqual(out["cached_tokens"], 768)
        self.assertEqual(out["completion_tokens"], 120)
        self.assertEqual(out["reasoning_tokens"], 80)

        # Missing cached_tokens must stay None (never coerced to 0)
        resp_missing = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550},
        }
        with mock.patch.object(adapter_mod, "chat", return_value=resp_missing):
            out2 = adapter_mod.generate(task, "", {}, output_cap=4096)
        self.assertIsNone(out2["cached_tokens"])
        self.assertIsNone(out2["reasoning_tokens"])

    def test_patch_parser_and_atomic_application(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "src" / "pkg").mkdir(parents=True)
            a_file = work / "src" / "pkg" / "a.py"
            b_file = work / "src" / "pkg" / "b.py"
            a_orig = "def foo(x):\n    return x + 1\n\ndef bar(y):\n    return y + 1\n"
            b_orig = "VALUE = 10\n"
            a_file.write_text(a_orig, encoding="utf-8")
            b_file.write_text(b_orig, encoding="utf-8")
            allowed = ["src/pkg/a.py", "src/pkg/b.py"]

            # 1) Atomic multi-file SEARCH/REPLACE succeeds
            good = (
                "### PATCH: src/pkg/a.py\n"
                "<<<<<<< SEARCH\n"
                "def foo(x):\n"
                "    return x + 1\n"
                "=======\n"
                "def foo(x):\n"
                "    return x + 2\n"
                ">>>>>>> REPLACE\n"
                "### PATCH: src/pkg/b.py\n"
                "<<<<<<< SEARCH\n"
                "VALUE = 10\n"
                "=======\n"
                "VALUE = 42\n"
                ">>>>>>> REPLACE\n"
            )
            res = r5.apply_patches_atomically(work, good, allowed)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["applied_files"], allowed)
            self.assertEqual(res["syntax_errors"], [])
            self.assertIn("return x + 2", a_file.read_text(encoding="utf-8"))
            self.assertIn("VALUE = 42", b_file.read_text(encoding="utf-8"))

            # 2) Partial failure (2nd hunk doesn't match) leaves BOTH files untouched atomically
            snap_a = a_file.read_text(encoding="utf-8")
            snap_b = b_file.read_text(encoding="utf-8")
            bad_second = (
                "### PATCH: src/pkg/a.py\n"
                "<<<<<<< SEARCH\n"
                "return x + 2\n"
                "=======\n"
                "return x + 99\n"
                ">>>>>>> REPLACE\n"
                "### PATCH: src/pkg/b.py\n"
                "<<<<<<< SEARCH\n"
                "NON_EXISTENT = 0\n"
                "=======\n"
                "VALUE = 0\n"
                ">>>>>>> REPLACE\n"
            )
            res_bad = r5.apply_patches_atomically(work, bad_second, allowed)
            self.assertFalse(res_bad["ok"])
            self.assertEqual(a_file.read_text(encoding="utf-8"), snap_a)
            self.assertEqual(b_file.read_text(encoding="utf-8"), snap_b)

            # 3) Disallowed path rejected atomically
            evil = (
                "### PATCH: tests/test_public_1.py\n"
                "<<<<<<< SEARCH\n"
                "assert False\n"
                "=======\n"
                "assert True\n"
                ">>>>>>> REPLACE\n"
            )
            res_evil = r5.apply_patches_atomically(work, evil, allowed)
            self.assertFalse(res_evil["ok"])
            self.assertTrue(any("越权" in e for e in res_evil["errors"]))

            # 4) Unclosed REPLACE block detected without touching disk
            unclosed = "### PATCH: src/pkg/a.py\n<<<<<<< SEARCH\nreturn x + 2\n=======\nreturn x + 3\n"
            res_unc = r5.apply_patches_atomically(work, unclosed, allowed)
            self.assertFalse(res_unc["ok"])
            self.assertTrue(res_unc["unclosed"])
            self.assertEqual(a_file.read_text(encoding="utf-8"), snap_a)

            # 5) Empty REPLACE hunk (deletion) followed by a second hunk parses both cleanly
            del_and_edit = (
                "### PATCH: src/pkg/a.py\n"
                "<<<<<<< SEARCH\n"
                "def bar(y):\n"
                "    return y + 1\n"
                "=======\n"
                ">>>>>>> REPLACE\n"
                "<<<<<<< SEARCH\n"
                "return x + 2\n"
                "=======\n"
                "return x + 5\n"
                ">>>>>>> REPLACE\n"
            )
            res_del = r5.apply_patches_atomically(work, del_and_edit, allowed)
            self.assertTrue(res_del["ok"], res_del)
            txt_a = a_file.read_text(encoding="utf-8")
            self.assertNotIn("def bar", txt_a)
            self.assertIn("return x + 5", txt_a)

            # 6) Syntax error in applied patch reported cleanly
            bad_syn = (
                "### FILE: src/pkg/b.py\n"
                "```python\n"
                "def broken(:\n"
                "    pass\n"
                "```\n"
            )
            res_syn = r5.apply_patches_atomically(work, bad_syn, allowed)
            self.assertTrue(res_syn["ok"])
            self.assertEqual(len(res_syn["syntax_errors"]), 1)

    def test_public_context_selector_slices_oversized_python_file_deterministically(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "src" / "bigpkg").mkdir(parents=True)
            lines = ["import os\n", "import sys\n", "\n", "class BigEngine:\n"]
            for i in range(180):
                lines.append(f"    def filler_method_{i}(self, x):\n")
                lines.append(f"        # filler padding line to simulate large Click core module {i}\n" * 10)
                lines.append(f"        return x + {i}\n\n")
            lines.append("    def format_envvar_hint(self, envvar):\n")
            lines.append("        if isinstance(envvar, str):\n")
            lines.append("            return f'[env var: {envvar}]'\n")
            lines.append("        return ''\n\n")
            big_src = "".join(lines)
            self.assertGreater(len(big_src), 120000)
            (work / "src" / "bigpkg" / "core.py").write_text(big_src, encoding="utf-8")
            (work / "test_public_1.py").write_text(
                "def test_envvar():\n    assert BigEngine().format_envvar_hint('APP_KEY') == '[env var: APP_KEY]'\n",
                encoding="utf-8",
            )

            ctx1 = r5.build_public_context(
                work, ["src/bigpkg/core.py"], ["test_public_1.py"],
                "Fix format_envvar_hint handling for tuple envvars.",
                latest_feedback="src/bigpkg/core.py:2170: AssertionError",
                max_chars=20000,
            )
            ctx2 = r5.build_public_context(
                work, ["src/bigpkg/core.py"], ["test_public_1.py"],
                "Fix format_envvar_hint handling for tuple envvars.",
                latest_feedback="src/bigpkg/core.py:2170: AssertionError",
                max_chars=20000,
            )
            self.assertEqual(ctx1, ctx2)
            self.assertLessEqual(len(ctx1), 20000)
            self.assertIn("def format_envvar_hint(self, envvar):", ctx1)
            self.assertIn("return f'[env var: {envvar}]'", ctx1)

    def test_pytest_parser_and_readonly_verifier(self):
        out1 = (
            "test_public_1.py::test_alpha PASSED [ 50%]\n"
            "test_public_1.py::test_beta FAILED [100%]\n"
            "=== short test summary info ===\n"
            "FAILED test_public_1.py::test_beta - ValueError: bad input at line 42\n"
        )
        out2 = (
            "test_public_1.py::test_alpha PASSED [ 50%]\n"
            "test_public_1.py::test_beta FAILED [100%]\n"
            "=== short test summary info ===\n"
            "FAILED test_public_1.py::test_beta - ValueError: bad input at line 99\n"
        )
        p1 = r5.parse_pytest_output(out1, 1)
        p2 = r5.parse_pytest_output(out2, 1)
        self.assertEqual(p1["tests_run"], 2)
        self.assertEqual(p1["failures"], (("test_public_1.py::test_beta", "ValueError"),))
        self.assertEqual(p1["failures"], p2["failures"])
        self.assertFalse(p1["has_collection_error"])

        coll = "ERROR collecting test_public_1.py\nSyntaxError: invalid syntax\n"
        pc = r5.parse_pytest_output(coll, 2)
        self.assertEqual(pc["tests_run"], 0)
        self.assertTrue(pc["has_collection_error"])

        # Partial collection error (some tests ran, one test file failed to collect) must still set has_collection_error
        partial_coll = (
            "tests/test_base.py::test_ok PASSED [100%]\n"
            "ERROR collecting test_hidden_1.py\n"
            "ImportError: cannot import name 'foo'\n"
        )
        ppc = r5.parse_pytest_output(partial_coll, 2)
        self.assertEqual(ppc["tests_run"], 1)
        self.assertTrue(ppc["has_collection_error"])

        # Host read-only verifier
        self.assertFalse(r5.verify_readonly_answer("review", "short", ["src/a.py"])[0])
        self.assertFalse(r5.verify_readonly_answer("review", "Check src/a.py ```python\nx=1" + " " * 40, ["src/a.py"])[0])
        self.assertFalse(r5.verify_readonly_answer("review", "Review of src/a.py shows boundary issue:" + " " * 20, ["src/a.py"])[0])
        self.assertFalse(r5.verify_readonly_answer("review", "This answer never mentions any allowed module name at all.", ["src/a.py"])[0])
        self.assertTrue(r5.verify_readonly_answer("review", "In src/a.py, parse_val must preserve whitespace and handle empty input safely.", ["src/a.py"])[0])

    def test_exact_paired_p_matches_legacy_report_for_ties_and_discordant_pairs(self):
        def arm(passed):
            return dict(primary_auto_passed=passed, final_passed=passed, stage1_passed=passed)

        def paired_p(outcomes):
            pairs = [
                {"repo_slot": "R1", "arms": {"A": arm(a), "B": arm(b)}}
                for a, b in outcomes
            ]
            return r5.summarize_exp005_report({"pairs": pairs})["exact_paired_p"]

        ties = [(True, True), (False, False)]
        self.assertEqual(paired_p([]), 1.0)
        self.assertEqual(paired_p(ties), 1.0)
        self.assertEqual(paired_p(ties + [(False, True)] * 4), 0.125)
        self.assertEqual(paired_p([(True, False)] * 4), 0.125)
        self.assertEqual(paired_p([(True, False), (False, True)]), 1.0)

    def test_dry_run_archive_immutability_and_partial_resume_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            b1 = self._make_synthetic_bundle(tmp_path, "R1-S1")
            b2 = self._make_synthetic_bundle(tmp_path, "R2-S2")
            planned = [
                {"pair_index": 4, "scenario_id": "R1-S1", "repo_slot": "R1", "model_layer": "cloud", "first_arm": "A", "second_arm": "B", "order": ["A", "B"]},
                {"pair_index": 5, "scenario_id": "R2-S2", "repo_slot": "R2", "model_layer": "cloud", "first_arm": "B", "second_arm": "A", "order": ["B", "A"]},
            ]
            bundles = {"R1-S1": b1, "R2-S2": b2}
            cp = tmp_path / "exp005_dry.json"
            art_dir = tmp_path / "artifacts"

            with mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(planned, bundles)), \
                    mock.patch.object(exp_checkpoint, "git_head_sha", side_effect=["sha_init", "sha_unused"]):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc = r5.main(["--layer", "cloud", "--out", str(cp), "--artifacts-dir", str(art_dir)])
                self.assertEqual(rc, 0)
                first_raw = cp.read_bytes()
                first_doc = json.loads(first_raw)["exp005"]
                self.assertTrue(first_doc["ok"])
                self.assertEqual(len(first_doc["pairs"]), 2)
                self.assertEqual(first_doc["run_meta"]["git_sha"], "sha_init")
                self.assertEqual(first_doc["summary"]["pairs_completed"], 2)
                self.assertEqual(first_doc["summary"]["A_primary_auto"], 2)
                self.assertEqual(first_doc["summary"]["B_primary_auto"], 2)
                self.assertEqual(first_doc["summary"]["exact_paired_p"], 1.0)
                # Blind manifest must not leak arm label A/B
                bk = json.loads((art_dir / "blind_key.json").read_text(encoding="utf-8"))
                self.assertEqual(len(bk), 4)
                first_bid = next(iter(bk))
                b_manifest = json.loads((art_dir / "blind" / first_bid / "manifest.json").read_text(encoding="utf-8"))
                self.assertNotIn("arm", b_manifest)

                # Overwriting without --resume must fail closed
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_no_res = r5.main(["--layer", "cloud", "--out", str(cp)])
                self.assertEqual(rc_no_res, 2)
                self.assertEqual(cp.read_bytes(), first_raw)

                # Two consecutive no-op resumes remain exit 0 and byte-for-byte identical
                for _ in (1, 2):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        rc_res = r5.main(["--layer", "cloud", "--out", str(cp), "--resume"])
                    self.assertEqual(rc_res, 0)
                    self.assertEqual(cp.read_bytes(), first_raw)

            # Partial resume preserves initial run_meta and records added_pairs separately
            doc_part = json.loads(cp.read_text(encoding="utf-8"))
            doc_part["exp005"]["pairs"].pop()
            doc_part["exp005"]["ok"] = False
            cp.write_text(json.dumps(doc_part), encoding="utf-8")
            with mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(planned, bundles)), \
                    mock.patch.object(exp_checkpoint, "git_head_sha", return_value="sha_resumed"):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_p = r5.main(["--layer", "cloud", "--out", str(cp), "--resume"])
            self.assertEqual(rc_p, 0)
            after_doc = json.loads(cp.read_text(encoding="utf-8"))["exp005"]
            self.assertTrue(after_doc["ok"])
            self.assertEqual(after_doc["run_meta"]["git_sha"], "sha_init")
            self.assertEqual(len(after_doc["resume_runs"]), 1)
            self.assertEqual(after_doc["resume_runs"][0]["git_sha"], "sha_resumed")
            self.assertEqual(after_doc["resume_runs"][0]["pending_pairs"], [5])
            self.assertEqual(after_doc["resume_runs"][0]["added_pairs"], [5])
            self.assertEqual(after_doc["resume_runs"][0]["added_count"], 1)

    def test_live_cloud_guardrails_whole_pair_recovery_timeout_and_local_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)
            b1 = self._make_synthetic_bundle(tmp_path, "R1-S1")
            planned = [
                {"pair_index": 4, "scenario_id": "R1-S1", "repo_slot": "R1", "model_layer": "cloud", "first_arm": "A", "second_arm": "B", "order": ["A", "B"]},
            ]
            bundles = {"R1-S1": b1}
            cp = tmp_path / "cloud_live.json"

            # 1) Fail closed when pinned Docker image is unavailable
            with mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(False, "missing image")):
                with self.assertRaises(exp_sandbox.SandboxUnavailableError):
                    r5.run_exp005(
                        model_layer="cloud", worker_id=cid, dry_run=False, allow_remote=True,
                        pricing_path=pricing_file, max_usd=2.0, data_dir=tmp_path,
                    )

            # 2) Whole-pair abort on infra error during second arm preserves arm-1 spend and recovers cleanly on resume
            valid_patch_resp = {
                "choices": [{
                    "message": {
                        "content": (
                            "### PATCH: src/demo_pkg/core.py\n"
                            "<<<<<<< SEARCH\n"
                            "    return text.strip()\n"
                            "=======\n"
                            "    return text.strip()\n"
                            ">>>>>>> REPLACE\n"
                        )
                    },
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": 500,
                    "prompt_cache_hit_tokens": 300,
                    "completion_tokens": 60,
                    "completion_tokens_details": {"reasoning_tokens": 20},
                    "total_tokens": 560,
                },
            }
            pub_ok = {"returncode": 0, "cases": {"test_public_1.py::test_p1": "PASSED"}, "failures": (), "tests_run": 1, "has_collection_error": False, "has_error_status": False, "elapsed_s": 0.1, "tail": "1 passed"}
            priv_ok_1 = {"stage": 1, "all_passed": True, "returncode": 0, "code_load_error": False, "upstream_regression_passed": True, "stage1_public_passed": True, "stage1_hidden_passed": True, "stage2_public_passed": None, "stage2_hidden_passed": None, "tests_run": 4, "upstream_counts": {"PASSED": 1}, "failed_cases": [], "custom_cases": {"test_public_1.py::test_p1": "PASSED"}, "elapsed_s": 0.2, "tail": "", "upstream_updated_check": None}
            priv_ok_2 = {"stage": 2, "all_passed": True, "returncode": 0, "code_load_error": False, "upstream_regression_passed": True, "stage1_public_passed": True, "stage1_hidden_passed": True, "stage2_public_passed": True, "stage2_hidden_passed": True, "tests_run": 7, "upstream_counts": {"PASSED": 1}, "failed_cases": [], "custom_cases": {"test_public_1.py::test_p1": "PASSED", "test_public_2.py::test_p2": "PASSED"}, "elapsed_s": 0.2, "tail": "", "upstream_updated_check": {"ok": True, "returncode": 0, "tests_run": 7, "failed_cases": [], "elapsed_s": 0.2}}

            pub_calls = {"n": 0}

            def flaky_public(*args, **kwargs):
                pub_calls["n"] += 1
                if pub_calls["n"] == 3:
                    # Fails during second arm (B) stage 1 -> must abort the WHOLE pair!
                    raise r5.Exp005InfraError("simulated docker daemon crash")
                return pub_ok

            def fake_priv(self_ev, work_dir, bundle, stage_num, **kwargs):
                return priv_ok_1 if stage_num == 1 else priv_ok_2

            chat_mock = mock.Mock(return_value=valid_patch_resp)
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(True, "mock")), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_public", side_effect=flaky_public), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_private_grade", fake_priv), \
                    mock.patch.object(adapter_mod, "chat", chat_mock):
                aborted = r5.run_exp005(
                    model_layer="cloud", worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=2.0, with_review=False,
                    data_dir=tmp_path, checkpoint_path=cp,
                )
            self.assertFalse(aborted["ok"])
            self.assertEqual(aborted["pairs"], [])
            self.assertEqual(len(aborted["aborted_pairs"]), 1)
            self.assertEqual(aborted["aborted_pairs"][0]["completed_arms_before_abort"], ["A"])
            self.assertEqual(aborted["total_cost"]["calls"], chat_mock.call_count)
            self.assertEqual(chat_mock.call_count, 3)  # A stage1, A stage2, B stage1 before crash
            self.assertGreater(aborted["total_cost"]["cache_hit_tokens"], 0)
            self.assertGreater(aborted["total_cost"]["reasoning_tokens"], 0)
            # Confirm API secret was never written into checkpoint JSON
            self.assertNotIn("sk-test-secret-never-logged", cp.read_text(encoding="utf-8"))

            # Resume after Docker recovers: restores aborted 3 calls + runs fresh whole pair (4 calls) = 7 total calls
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(True, "mock")), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_public", return_value=pub_ok), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_private_grade", fake_priv), \
                    mock.patch.object(adapter_mod, "chat", chat_mock):
                recovered = r5.run_exp005(
                    model_layer="cloud", worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=2.0, with_review=False,
                    data_dir=tmp_path, checkpoint_path=cp, resume=True,
                )
            self.assertTrue(recovered["ok"])
            self.assertEqual(len(recovered["pairs"]), 1)
            self.assertEqual(recovered["total_cost"]["calls"], 7)

            # 3) URLError(TimeoutError) is unwrapped cleanly into TimeoutError (not infra crash) and reserves cost
            cp_to = tmp_path / "cloud_to.json"
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(True, "mock")), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_public", return_value=pub_ok), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_private_grade", fake_priv), \
                    mock.patch.object(r5.time, "sleep", return_value=None), \
                    mock.patch.object(adapter_mod, "chat", side_effect=urllib.error.URLError(TimeoutError("read timed out"))):
                to_res = r5.run_exp005(
                    model_layer="cloud", worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=5.0, with_review=False,
                    data_dir=tmp_path, checkpoint_path=cp_to,
                )
            # Timeouts finish each stage cleanly as timeout failure (no infra crash) while preserving uncertain reserves
            self.assertTrue(to_res["ok"])
            self.assertGreater(to_res["total_cost"]["reserved_unaccounted_usd"], 0.0)
            self.assertEqual(to_res["pairs"][0]["arms"]["A"]["stages"][0]["events"][0]["finish"], "timeout")

            # 4) Local live partial resume missing run_meta fails closed with exit 2 and zero model calls
            local_planned = [
                {"pair_index": 1, "scenario_id": "R1-S1", "repo_slot": "R1", "model_layer": "local", "first_arm": "B", "second_arm": "A", "order": ["B", "A"]},
            ]
            local_ep = {"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2", "revision": "r1", "context_limit": 16384}
            eng_v1 = {"engine_brand": "Fermion Studio", "engine_version": "0.3.33", "model": "Neutrino-2", "context_window": 16384}
            cp_loc = tmp_path / "local_partial.json"
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(local_planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(True, "mock")), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_public", return_value=pub_ok), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_private_grade", fake_priv), \
                    mock.patch.object(exp_endpoints, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(exp_hw, "probe_local_engine_metadata", return_value=eng_v1), \
                    mock.patch.object(exp_hw, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(adapter_mod, "chat", return_value=valid_patch_resp):
                r5.run_exp005(model_layer="local", dry_run=False, with_review=False, checkpoint_path=cp_loc)

            ldoc = json.loads(cp_loc.read_text(encoding="utf-8"))
            ldoc["exp005"]["pairs"].pop()
            ldoc["exp005"]["ok"] = False
            ldoc["exp005"].pop("run_meta", None)
            cp_loc.write_text(json.dumps(ldoc), encoding="utf-8")
            before_loc = cp_loc.read_bytes()

            with mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(local_planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(True, "mock")), \
                    mock.patch.object(exp_endpoints, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(exp_hw, "probe_local_engine_metadata", return_value=eng_v1), \
                    mock.patch.object(adapter_mod, "chat", side_effect=AssertionError("must not call")):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_loc = r5.main(["--layer", "local", "--live", "--no-review", "--out", str(cp_loc), "--resume"])
            self.assertEqual(rc_loc, 2)
            self.assertEqual(cp_loc.read_bytes(), before_loc)

    def test_sync_jev_mode_routes_arm_b_and_safety_halt_stops_on_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            b1 = self._make_synthetic_bundle(tmp_path, "R1-S1")
            local_planned = [
                {"pair_index": 1, "scenario_id": "R1-S1", "repo_slot": "R1", "model_layer": "local", "first_arm": "B", "second_arm": "A", "order": ["B", "A"]},
            ]
            bundles = {"R1-S1": b1}
            local_ep = {"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2", "revision": "r1", "context_limit": 16384}
            judge_ep = {"url": "http://127.0.0.1:8792", "name": "Jev", "protocol": "jev", "model": "jevk5-4b"}
            eng_v1 = {"engine_brand": "Fermion Studio", "engine_version": "0.3.33", "model": "Neutrino-2", "context_window": 16384}
            valid_patch_resp = {
                "choices": [{
                    "message": {
                        "content": (
                            "### PATCH: src/demo_pkg/core.py\n"
                            "<<<<<<< SEARCH\n"
                            "    return text.strip()\n"
                            "=======\n"
                            "    return text.strip()\n"
                            ">>>>>>> REPLACE\n"
                        )
                    },
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340},
            }
            pub_ok = {"returncode": 0, "cases": {"test_public_1.py::test_p1": "PASSED"}, "failures": (), "tests_run": 1, "has_collection_error": False, "has_error_status": False, "elapsed_s": 0.1, "tail": "1 passed"}
            priv_ok = {"stage": 1, "all_passed": True, "returncode": 0, "code_load_error": False, "upstream_regression_passed": True, "stage1_public_passed": True, "stage1_hidden_passed": True, "stage2_public_passed": True, "stage2_hidden_passed": True, "tests_run": 4, "upstream_counts": {"PASSED": 1}, "failed_cases": [], "custom_cases": {"test_public_1.py::test_p1": "PASSED"}, "elapsed_s": 0.1, "tail": "", "upstream_updated_check": None}

            # 1) --judge-mode sync exercises local Jev on arm B
            dec_mock = mock.Mock(return_value=("fix", 0.92, 18))
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(local_planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(True, "mock")), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_public", return_value=pub_ok), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_private_grade", return_value=priv_ok), \
                    mock.patch.object(exp_endpoints, "resolve_experiment_endpoints", return_value=(local_ep, judge_ep, None, False)), \
                    mock.patch.object(exp_hw, "probe_local_engine_metadata", return_value=eng_v1), \
                    mock.patch.object(exp_hw, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(judge_mod, "decision", dec_mock), \
                    mock.patch.object(judge_mod, "pop_decision_margin", return_value=0.6), \
                    mock.patch.object(adapter_mod, "chat", return_value=valid_patch_resp):
                res_jev = r5.run_exp005(
                    model_layer="local", judge_mode="sync", dry_run=False, with_review=False,
                )
            self.assertTrue(res_jev["ok"])
            self.assertGreaterEqual(dec_mock.call_count, 2)  # Stage 1 & Stage 2 for arm B
            b_sched = res_jev["pairs"][0]["arms"]["B"]["stages"][0]["scheduler_snapshot"]
            self.assertGreaterEqual(b_sched["calls"], 1)

            # 2) Non-allowed file tampering triggers immediate Exp005SafetyHalt
            def tamper_public(self_ev, work_dir, public_test_files, **kwargs):
                (work_dir / "test_public_1.py").write_text("# tampered\n", encoding="utf-8")
                return pub_ok

            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r5, "resolve_exp005_root", return_value=tmp_path / "exp005"), \
                    mock.patch.object(r5, "load_exp005_schedule", return_value=(local_planned, bundles)), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "verify_available", return_value=(True, "mock")), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_public", tamper_public), \
                    mock.patch.object(r5.DockerSandboxEvaluator, "run_private_grade", return_value=priv_ok), \
                    mock.patch.object(exp_endpoints, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(exp_hw, "probe_local_engine_metadata", return_value=eng_v1), \
                    mock.patch.object(exp_hw, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(adapter_mod, "chat", return_value=valid_patch_resp):
                res_tamper = r5.run_exp005(model_layer="local", dry_run=False, with_review=False)
            self.assertFalse(res_tamper["ok"])
            self.assertTrue(res_tamper["halted_by_safety"])
            self.assertEqual(res_tamper["pairs"], [])
            self.assertTrue(res_tamper["aborted_pairs"][0]["safety_halt"])


if __name__ == "__main__":
    unittest.main()
