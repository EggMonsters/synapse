"""Unit tests for the EXP-004 Gate-0 verifier, cloud cost guardrails, and C01-C20 packages."""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import experiments.exp004.runner as r
import synapse_core.providers.config as providers


class Exp004TablesAndOfflineTests(unittest.TestCase):
    def test_csv_tables_and_latin_balance(self):
        res = r.validate_csv_tables()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["tasks_count"], 50)
        self.assertEqual(res["blocks_count"], 102)

    def test_offline_r_disk_fingerprint_invalidation(self):
        res = r.run_pilot_r_offline()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["total_probes"], 22)
        self.assertEqual(res["passed_probes"], 22)

    def test_pilot_r_dry_run_never_returns_stale_artifact_on_v1(self):
        res = r.run_pilot_r(["LOG", "FLOW"], dry_run=True)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["halted"])
        self.assertEqual(len(res["arms"]), 8)
        for arm in res["arms"]:
            self.assertFalse(arm["steps"][2]["artifact_hit"], arm)
            for s in arm["steps"]:
                self.assertIn("wall_ms", s)
                self.assertIn("usable_output", s)
            if arm["steps"][1]["artifact_hit"]:
                self.assertFalse(arm["steps"][1]["kv_applicable"])
                self.assertIsNone(arm["steps"][1]["cached_tokens"])

    def test_prefix_ordering_p0_vs_p1_identical_blocks(self):
        shared = "SHARED_BLOCK_ABC"
        q = "QUESTION_XYZ"
        m0 = r.compose_k_messages(prefix_mode="P0", shared_material=shared, question=q)
        m1 = r.compose_k_messages(prefix_mode="P1", shared_material=shared, question=q)
        self.assertEqual(m0[0], m1[0])
        self.assertTrue(m0[1]["content"].startswith("问题：QUESTION_XYZ"))
        self.assertTrue(m1[1]["content"].startswith("SHARED_BLOCK_ABC"))
        self.assertEqual(len(m0[1]["content"]), len(m1[1]["content"]))

    def test_strict_usage_never_coerces_missing_cached_tokens_to_zero(self):
        u_missing = r.extract_strict_usage({"usage": {"prompt_tokens": 500, "completion_tokens": 20}})
        self.assertEqual(u_missing["prompt_tokens"], 500)
        self.assertIsNone(u_missing["cached_tokens"])

        u_invalid = r.extract_strict_usage({
            "usage": {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 999}}
        })
        self.assertIsNone(u_invalid["cached_tokens"])

        u_valid = r.extract_strict_usage({
            "usage": {
                "prompt_tokens": 200,
                "prompt_cache_hit_tokens": 150,
                "completion_tokens": 40,
                "completion_tokens_details": {"reasoning_tokens": 25},
            }
        })
        self.assertEqual(u_valid["cached_tokens"], 150)
        self.assertEqual(u_valid["reasoning_tokens"], 25)

    def test_cost_tracker_calculations_and_hard_usd_cap(self):
        pricing = {
            "model": "test-cloud",
            "source": "unit-test",
            "peak_usd_per_1m": {"cache_hit": 0.006, "cache_miss": 0.30, "output": 1.20},
            "offpeak_usd_per_1m": {"cache_hit": 0.003, "cache_miss": 0.15, "output": 0.60},
        }
        # Pre-call conservative reservation blocks a single call whose worst-case ($0.015) exceeds $0.01
        ct_strict = r.CostTracker(pricing=pricing, max_usd=0.01, is_remote=True)
        with self.assertRaises(r.BudgetExceededError):
            ct_strict.check_before_call(est_prompt_tokens=10_000, max_output_tokens=10_000)
        self.assertEqual(ct_strict.calls, 0)

        # With $0.02 cap, first call ($0.015 worst-case) is allowed, records $0.012648,
        # and a second call ($0.015 worst-case) is blocked before sending ($0.027648 > $0.02).
        ct = r.CostTracker(pricing=pricing, max_usd=0.02, is_remote=True)
        ct.check_before_call(est_prompt_tokens=10_000, max_output_tokens=10_000)
        ct.record(
            {"prompt_tokens": 10_000, "cached_tokens": 8_000, "completion_tokens": 10_000, "reasoning_tokens": 5_000},
            role="worker",
            est_prompt_tokens=10_000,
            max_output_tokens=10_000,
        )
        # 8000*0.006 + 2000*0.30 + 10000*1.20 = 48 + 600 + 12000 = 12648 / 1e6 = 0.012648
        self.assertAlmostEqual(ct.peak_usd, 0.012648, places=6)
        self.assertAlmostEqual(ct.offpeak_usd, 0.006324, places=6)
        self.assertFalse(ct.exceeded)
        with self.assertRaises(r.BudgetExceededError):
            ct.check_before_call(est_prompt_tokens=10_000, max_output_tokens=10_000)
        snap = ct.to_dict()
        self.assertGreater(snap["peak_cache_savings_usd"], 0.0)
        self.assertIn("worker", snap["by_role"])
        self.assertEqual(snap["cap_policy"], "pre_call_conservative_reservation")

        # Missing usage on a paid response reserves worst-case cost so budget cannot undercount
        ct_miss = r.CostTracker(pricing=pricing, max_usd=0.02, is_remote=True)
        ct_miss.record(
            {"prompt_tokens": None, "cached_tokens": None, "completion_tokens": None},
            role="worker",
            est_prompt_tokens=10_000,
            max_output_tokens=10_000,
        )
        self.assertEqual(ct_miss.missing_usage_calls, 1)
        self.assertAlmostEqual(ct_miss.reserved_unaccounted_usd, 0.015, places=6)
        with self.assertRaises(r.BudgetExceededError):
            ct_miss.check_before_call(est_prompt_tokens=10_000, max_output_tokens=10_000)

    def test_remote_endpoint_guardrails_reject_without_explicit_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "tasks.sqlite3"
            with closing(sqlite3.connect(db_path)) as db:
                with db:
                    providers.init(db)
                    providers.change(db, "save", {
                        "name": "Cloud", "protocol": "chat",
                        "url": "https://api.example.com/v1", "model": "cloud-m1",
                    })
                    cfg = providers.load(db)
                    cid = next(iter(cfg["custom"]))

            pricing_file = tmp_path / "pricing.json"
            pricing_file.write_text(json.dumps({
                "model": "cloud-m1", "source": "test",
                "peak_usd_per_1m": {"cache_hit": 0.01, "cache_miss": 0.1, "output": 0.5},
                "offpeak_usd_per_1m": {"cache_hit": 0.01, "cache_miss": 0.1, "output": 0.5},
            }), encoding="utf-8")

            # Missing --allow-remote
            with self.assertRaises(ValueError):
                r.resolve_experiment_endpoints(worker_id=cid, data_dir=tmp_path)
            # Missing --pricing
            with self.assertRaises(ValueError):
                r.resolve_experiment_endpoints(worker_id=cid, allow_remote=True, max_usd=1.0, data_dir=tmp_path)
            # Missing --max-usd > 0
            with self.assertRaises(ValueError):
                r.resolve_experiment_endpoints(worker_id=cid, allow_remote=True, pricing_path=pricing_file, max_usd=0.0, data_dir=tmp_path)
            # Valid remote resolution
            w, _, pr, is_rem = r.resolve_experiment_endpoints(
                worker_id=cid, allow_remote=True, pricing_path=pricing_file, max_usd=1.0, data_dir=tmp_path,
            )
            self.assertTrue(is_rem)
            self.assertEqual(w["model"], "cloud-m1")
            self.assertEqual(pr["model"], "cloud-m1")

    def test_budget_tracker_and_multifile_parser(self):
        b = r.TaskBudget(module_count=3)
        self.assertEqual(b.max_calls, 6)
        self.assertEqual(b.max_output_tokens, 18432)
        self.assertEqual(b.next_cap(), 8192)
        b.consume(completion_tokens=15000, elapsed_s=45.0, finish_reason="length")
        self.assertEqual(b.truncations, 1)
        self.assertEqual(b.next_cap(), 3432)
        self.assertFalse(b.exhausted)
        b.consume(completion_tokens=3432, elapsed_s=10.0, finish_reason="stop")
        self.assertTrue(b.exhausted)

        raw = (
            "### FILE: pkg/a.py\n```python\ndef a():\n    return 1\n```\n"
            "### FILE: pkg/evil.py\n```python\nx = 2\n```\n"
            "### FILE: pkg/b.py\n```python\ndef b():\n    return 2\n"
        )
        parsed, errs, unclosed = r.extract_multifile_blocks(raw, {"pkg/a.py", "pkg/b.py"})
        self.assertEqual(list(parsed.keys()), ["pkg/a.py"])
        self.assertTrue(unclosed)
        self.assertTrue(any("越权" in e for e in errs))
        self.assertTrue(any("未闭合" in e for e in errs))

    def test_sanitize_starter_strips_defect_comments(self):
        src = "x = 5  # defect 1: should be 3\ny = 2\n"
        cleaned = r.sanitize_starter_source(src)
        self.assertNotIn("defect", cleaned.lower())
        self.assertIn("x = 5", cleaned)
        self.assertIn("y = 2", cleaned)


class Exp004ProblemsGate0Tests(unittest.TestCase):
    def test_all_20_problems_pass_gate0(self):
        res = r.run_gate0()
        failed = [p for p in res["problems"] if not p["ok"]]
        self.assertTrue(res["ok"], f"Gate 0 failures: {failed}")
        self.assertEqual(res["problems_total"], 20)
        self.assertEqual(res["problems_passed"], 20)

    def test_pilot_k_c_ds_j_dry_run_smoke(self):
        rk = r.run_pilot_k(["C01"], dry_run=True)
        self.assertEqual(len(rk["arms"]), 2)
        self.assertEqual(rk["arms"][0]["cold_status"], "dry_run")

        rc = r.run_pilot_c(["C01", "C11"], dry_run=True)
        self.assertEqual(len(rc["deliveries"]), 4)
        self.assertEqual([d["arm"] for d in rc["deliveries"]], ["C001", "C101", "C101", "C001"])

        rds = r.run_pilot_ds(["C01"], dry_run=True)
        # Round-1 blocks.csv F01 DS_optional randomized order is G -> D -> W.
        self.assertEqual([d["arm"] for d in rds["deliveries"]], ["G", "D", "W"])

        rj = r.run_pilot_j_classify(dry_run=True)
        self.assertEqual(rj["rules"]["total"], 50)


    def test_c16_v11_accepts_compact_json_separators(self):
        pdir = r.PROBLEMS_DIR / "C16"
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "c16_compact"
            import shutil
            shutil.copytree(pdir / "reference", work)
            shutil.copytree(pdir / "hidden_tests", work / "hidden_tests")
            fmt_path = work / "c16_summary_cli" / "formatter.py"
            src = fmt_path.read_text(encoding="utf-8").replace(
                "json.dumps(summary, sort_keys=True, ensure_ascii=False)",
                "json.dumps(summary, sort_keys=True, ensure_ascii=False, separators=(',', ':'))",
            )
            fmt_path.write_text(src, encoding="utf-8")
            res = r._run_unittest_in_dir(work, "hidden_tests")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["ran"], 8)
            self.assertEqual(res["failed_tests"], [])


class Exp004CodexReviewRegressionTests(unittest.TestCase):
    """Offline regression tests covering Codex 1b3ca66 review findings."""

    def _make_remote_env(self, tmp_path: Path, model_name: str = "cloud-m1", rev: str = "v1") -> tuple[str, Path]:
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
        pricing_file = tmp_path / f"pricing_{model_name}.json"
        pricing_file.write_text(json.dumps({
            "model": model_name,
            "source": "unit-test",
            "peak_usd_per_1m": {"cache_hit": 0.006, "cache_miss": 0.30, "output": 1.20},
            "offpeak_usd_per_1m": {"cache_hit": 0.003, "cache_miss": 0.15, "output": 0.60},
        }), encoding="utf-8")
        return cid, pricing_file

    @staticmethod
    def _fake_chat_resp(content: str, pt: int = 1000, hit: int = 600, ct: int = 200) -> dict:
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": pt,
                "prompt_cache_hit_tokens": hit,
                "completion_tokens": ct,
                "completion_tokens_details": {"reasoning_tokens": 50},
            },
        }

    def test_resume_rejects_mismatched_and_legacy_checkpoints_without_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)

            # 1) Reproduce exact Codex scenario: dry_run C16 @ 16384 -> live resume @ 4096 must fail closed
            cp_c = tmp_path / "cp_c.json"
            rc_dry = r.run_pilot_c(["C16"], dry_run=True, max_single_tokens=16384, checkpoint_path=cp_c)
            self.assertTrue(rc_dry["ok"])
            before_bytes = cp_c.read_bytes()

            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                code = r.main([
                    "--pilot-c", "--problems", "C16", "--live",
                    "--worker", cid, "--data-dir", str(tmp_path),
                    "--allow-remote", "--pricing", str(pricing_file), "--max-usd", "5.0",
                    "--max-single-tokens", "4096",
                    "--exec-mode", "export_only", "--export-dir", str(tmp_path / "exp"),
                    "--out", str(cp_c), "--resume",
                ])
            self.assertNotEqual(code, 0)
            self.assertEqual(cp_c.read_bytes(), before_bytes)

            # 2) Legacy checkpoint missing checkpoint_meta rejected across K, R, C, DS without overwrite
            for name, fn in (
                ("k", lambda p: r.run_pilot_k(["C01"], dry_run=True, checkpoint_path=p, resume=True)),
                ("r", lambda p: r.run_pilot_r(["LOG"], dry_run=True, checkpoint_path=p, resume=True)),
                ("c", lambda p: r.run_pilot_c(["C01"], dry_run=True, checkpoint_path=p, resume=True)),
                ("ds", lambda p: r.run_pilot_ds(["C01"], dry_run=True, checkpoint_path=p, resume=True)),
            ):
                legacy = tmp_path / f"legacy_{name}.json"
                legacy.write_text(json.dumps({"legacy": True, "arms": [], "deliveries": []}), encoding="utf-8")
                orig = legacy.read_bytes()
                with self.assertRaises(r.ResumeMismatchError):
                    fn(legacy)
                self.assertEqual(legacy.read_bytes(), orig)

            # 3) Budget cap / problem digest / exec_mode mismatch on v2 checkpoint rejected
            cp_ds = tmp_path / "cp_ds.json"
            r.run_pilot_ds(["C01"], dry_run=True, max_single_tokens=8192, checkpoint_path=cp_ds)
            ds_bytes = cp_ds.read_bytes()
            with self.assertRaises(r.ResumeMismatchError):
                r.run_pilot_ds(["C01"], dry_run=True, max_single_tokens=4096, checkpoint_path=cp_ds, resume=True)
            with self.assertRaises(r.ResumeMismatchError):
                r.run_pilot_ds(["C01"], dry_run=True, max_single_tokens=8192, exec_mode="export_only", checkpoint_path=cp_ds, resume=True)
            self.assertEqual(cp_ds.read_bytes(), ds_bytes)

            # Tampered problem digest in checkpoint metadata must be rejected
            tampered = json.loads(ds_bytes.decode("utf-8"))
            tampered["pilot_ds"]["checkpoint_meta"]["item_digests"]["C01"]["version"] = "0.9"
            cp_ds_tampered = tmp_path / "cp_ds_tampered.json"
            cp_ds_tampered.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(r.ResumeMismatchError):
                r.run_pilot_ds(["C01"], dry_run=True, max_single_tokens=8192, checkpoint_path=cp_ds_tampered, resume=True)

    def test_resume_k_full_and_partial_matches_single_pass_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)

            call_count = 0

            def fake_chat(provider, msgs, effort, max_tokens, timeout, temperature=0):
                nonlocal call_count
                call_count += 1
                return self._fake_chat_resp(f"ans-{call_count}", pt=1000, hit=700, ct=100)

            # Single-pass baseline
            with mock.patch.object(r.models, "chat", side_effect=fake_chat):
                single = r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    data_dir=tmp_path,
                )
            self.assertTrue(single["ok"])
            self.assertEqual(single["cost"]["calls"], 16)
            self.assertEqual(call_count, 16)

            # Partial resume: keep first arm in checkpoint, resume second arm
            cp_k = tmp_path / "cp_k.json"
            partial_doc = {"pilot_k": dict(single, arms=single["arms"][:1])}
            cp_k.write_text(json.dumps(partial_doc), encoding="utf-8")
            call_count = 0
            with mock.patch.object(r.models, "chat", side_effect=fake_chat):
                resumed = r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    data_dir=tmp_path, checkpoint_path=cp_k, resume=True,
                )
            self.assertTrue(resumed["ok"])
            self.assertEqual(call_count, 8)
            self.assertEqual(resumed["cost"]["calls"], single["cost"]["calls"])
            self.assertEqual(resumed["cost"]["prompt_tokens"], single["cost"]["prompt_tokens"])
            self.assertEqual(resumed["cost"]["cache_hit_tokens"], single["cost"]["cache_hit_tokens"])
            self.assertEqual(resumed["cost"]["completion_tokens"], single["cost"]["completion_tokens"])
            self.assertEqual(resumed["cost"]["peak_usd"], single["cost"]["peak_usd"])

            # Full resume: 0 new calls, exact same cumulative cost (never resets to 0)
            call_count = 0
            with mock.patch.object(r.models, "chat", side_effect=fake_chat):
                full_resumed = r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    data_dir=tmp_path, checkpoint_path=cp_k, resume=True,
                )
            self.assertTrue(full_resumed["ok"])
            self.assertEqual(call_count, 0)
            self.assertEqual(full_resumed["cost"]["calls"], 16)
            self.assertEqual(full_resumed["cost"]["peak_usd"], single["cost"]["peak_usd"])

            # Missing usage in paid checkpoint halts paid resume
            bad_doc = json.loads(cp_k.read_text(encoding="utf-8"))
            bad_doc["pilot_k"]["arms"][0]["records"][0]["prompt_tokens"] = None
            cp_k_bad = tmp_path / "cp_k_bad.json"
            cp_k_bad.write_text(json.dumps(bad_doc), encoding="utf-8")
            with self.assertRaises(r.ResumeMismatchError):
                r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    data_dir=tmp_path, checkpoint_path=cp_k_bad, resume=True,
                )

    def test_resume_r_c_ds_restores_cost_and_only_runs_remaining(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)

            # R partial & full resume
            r_calls = 0

            def fake_r_chat(provider, msgs, effort, max_tokens, timeout, temperature=0):
                nonlocal r_calls
                r_calls += 1
                return self._fake_chat_resp(f"ro-{r_calls}", pt=800, hit=400, ct=120)

            cp_r = tmp_path / "cp_r.json"
            with mock.patch.object(r.models, "chat", side_effect=fake_r_chat):
                r_full = r.run_pilot_r(
                    ["LOG"], worker_id=cid, judge_id=None, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    data_dir=tmp_path, checkpoint_path=cp_r,
                )
            self.assertTrue(r_full["ok"])
            self.assertGreater(r_full["cost"]["calls"], 0)

            # Drop last 2 arms and resume -> only 2 arms executed, cost matches full
            part_r = json.loads(cp_r.read_text(encoding="utf-8"))
            part_r["pilot_r"]["arms"] = part_r["pilot_r"]["arms"][:2]
            cp_r.write_text(json.dumps(part_r), encoding="utf-8")
            r_calls = 0
            with mock.patch.object(r.models, "chat", side_effect=fake_r_chat):
                r_resumed = r.run_pilot_r(
                    ["LOG"], worker_id=cid, judge_id=None, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    data_dir=tmp_path, checkpoint_path=cp_r, resume=True,
                )
            self.assertTrue(r_resumed["ok"])
            self.assertGreater(r_calls, 0)
            self.assertLess(r_calls, r_full["cost"]["calls"])
            self.assertEqual(r_resumed["cost"]["calls"], r_full["cost"]["calls"])
            self.assertEqual(r_resumed["cost"]["peak_usd"], r_full["cost"]["peak_usd"])

            # C & DS partial resume with export_only (never executes model code on host)
            c_calls = 0

            def fake_code_chat(provider, msgs, effort, max_tokens, timeout, temperature=0):
                nonlocal c_calls
                c_calls += 1
                return self._fake_chat_resp(
                    "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n",
                    pt=1200, hit=500, ct=150,
                )

            for label, fn in (
                ("c", lambda cp, res: r.run_pilot_c(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=5.0, max_single_tokens=4096,
                    data_dir=tmp_path, checkpoint_path=cp, resume=res,
                    exec_mode="export_only", export_dir=tmp_path / f"exp_{label}",
                )),
                ("ds", lambda cp, res: r.run_pilot_ds(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=5.0, max_single_tokens=4096,
                    data_dir=tmp_path, checkpoint_path=cp, resume=res,
                    exec_mode="export_only", export_dir=tmp_path / f"exp_{label}",
                )),
            ):
                cp_file = tmp_path / f"cp_{label}.json"
                c_calls = 0
                with mock.patch.object(r.models, "chat", side_effect=fake_code_chat):
                    full_out = fn(cp_file, False)
                self.assertTrue(full_out["ok"], full_out)
                rkey = "pilot_c" if label == "c" else "pilot_ds"
                partial = json.loads(cp_file.read_text(encoding="utf-8"))
                partial[rkey]["deliveries"] = partial[rkey]["deliveries"][:1]
                cp_file.write_text(json.dumps(partial), encoding="utf-8")

                c_calls = 0
                with mock.patch.object(r.models, "chat", side_effect=fake_code_chat):
                    resumed_out = fn(cp_file, True)
                self.assertTrue(resumed_out["ok"], resumed_out)
                self.assertGreater(c_calls, 0)
                self.assertLess(c_calls, full_out["total_cost"]["calls"])
                self.assertEqual(resumed_out["total_cost"]["calls"], full_out["total_cost"]["calls"])
                self.assertEqual(resumed_out["total_cost"]["peak_usd"], full_out["total_cost"]["peak_usd"])

    def test_chat_resilient_retry_and_shared_budget_across_experiments(self):
        pricing = {
            "model": "test-cloud",
            "source": "unit-test",
            "peak_usd_per_1m": {"cache_hit": 0.006, "cache_miss": 0.30, "output": 1.20},
            "offpeak_usd_per_1m": {"cache_hit": 0.003, "cache_miss": 0.15, "output": 0.60},
        }
        # Timeout failure reserves worst-case cost so retries stop before exceeding cap
        ct = r.CostTracker(pricing=pricing, max_usd=0.006, is_remote=True)
        msgs = [{"role": "user", "content": "hello"}]
        with mock.patch.object(r.models, "chat", side_effect=TimeoutError("request timed out")), \
                mock.patch.object(r.time, "sleep", return_value=None):
            with self.assertRaises(r.BudgetExceededError):
                r.chat_resilient(
                    {"url": "https://api.example.com/v1", "model": "test-cloud"},
                    msgs, "low", 4000, 10, is_remote=True, cost_trackers=(ct,),
                )
        self.assertEqual(ct.failed_calls, 1)
        self.assertGreater(ct.reserved_unaccounted_usd, 0.004)
        self.assertLessEqual(ct.peak_usd_committed, 0.006)

        # Shared CostTracker across K + R stops when combined cap is reached
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)
            shared = r.CostTracker(pricing=pricing, max_usd=0.006, is_remote=True)
            with mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp("ok", pt=1000, hit=0, ct=200)):
                rk = r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=0.006, data_dir=tmp_path, shared_cost=shared,
                )
                rr = r.run_pilot_r(
                    ["LOG"], worker_id=cid, judge_id=None, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=0.006, data_dir=tmp_path, shared_cost=shared,
                )
            self.assertTrue(rk["stopped_by_budget"] or rr["stopped_by_budget"])
            self.assertFalse(rk["ok"] and rr["ok"])
            self.assertLessEqual(shared.peak_usd_committed, 0.006)

    def test_cli_returns_nonzero_on_missing_problem_bad_arm_and_infra_errors(self):
        # Missing problem on C and DS returns non-zero (exact Codex repro)
        for flag in ("--pilot-c", "--pilot-ds"):
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                code = r.main([flag, "--problems", "C00_missing"])
            self.assertNotEqual(code, 0, f"{flag} with missing problem must exit non-zero")

        # Invalid arm returns non-zero
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            code = r.main(["--pilot-c", "--problems", "C01", "--arms", "BAD_ARM"])
        self.assertNotEqual(code, 0)

        # Mid-run infra exception marks ok=False and returns non-zero while saving valid checkpoint
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cp = tmp_path / "cp_err.json"
            real_single = r.run_single_c_delivery
            seen = {"n": 0}

            def flaky_single(*args, **kwargs):
                seen["n"] += 1
                if seen["n"] == 2:
                    raise RuntimeError("simulated infra crash")
                return real_single(*args, **kwargs)

            with mock.patch.object(r, "run_single_c_delivery", side_effect=flaky_single):
                buf_out, buf_err = io.StringIO(), io.StringIO()
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    code = r.main(["--pilot-c", "--problems", "C01", "--out", str(cp)])
            self.assertEqual(code, 1)
            saved = json.loads(cp.read_text(encoding="utf-8"))["pilot_c"]
            self.assertFalse(saved["ok"])
            self.assertEqual(len(saved["deliveries"]), 1)
            self.assertEqual(len(saved["infra_errors"]), 1)
            self.assertEqual(len(saved["missing_deliveries"]), 1)

            # Same check for DS
            cp_ds = tmp_path / "cp_ds_err.json"
            seen["n"] = 0
            with mock.patch.object(r, "run_single_c_delivery", side_effect=flaky_single):
                buf_out, buf_err = io.StringIO(), io.StringIO()
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    code_ds = r.main(["--pilot-ds", "--problems", "C01", "--out", str(cp_ds)])
            self.assertEqual(code_ds, 1)
            saved_ds = json.loads(cp_ds.read_text(encoding="utf-8"))["pilot_ds"]
            self.assertFalse(saved_ds["ok"])
            self.assertEqual(len(saved_ds["infra_errors"]), 1)

    def test_subprocess_executor_does_not_leak_simulated_secret_env_vars(self):
        secret_keys = {
            "SYNAPSE_KEY_UNITTEST_FAKE": "secret_synapse_token_123",
            "DEEPSEEK_API_KEY": "sk-simulated-deepseek-secret",
            "OPENAI_API_KEY": "sk-simulated-openai-secret",
            "AWS_SECRET_ACCESS_KEY": "simulated-aws-secret",
        }
        prev_vals = {k: os.environ.get(k) for k in secret_keys}
        try:
            os.environ.update(secret_keys)
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp) / "probe_repo"
                tests_dir = work / "public_tests"
                tests_dir.mkdir(parents=True)
                (tests_dir / "__init__.py").write_text("", encoding="utf-8")
                (tests_dir / "test_env_isolation.py").write_text(
                    "import os, unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_no_secret_env(self):\n"
                    "        for k in ('SYNAPSE_KEY_UNITTEST_FAKE', 'DEEPSEEK_API_KEY', 'OPENAI_API_KEY', 'AWS_SECRET_ACCESS_KEY'):\n"
                    "            self.assertNotIn(k, os.environ, f'leaked {k}')\n",
                    encoding="utf-8",
                )
                res = r._run_unittest_in_dir(work, "public_tests", exec_mode="trusted_repo")
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["ran"], 1)
        finally:
            for k, old in prev_vals.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def test_live_c_defaults_to_fail_closed_sandbox_and_supports_export_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)

            # Without Docker sandbox, default exec_mode='sandbox' must refuse live execution before calling models
            with mock.patch.object(r, "check_sandbox_available", return_value=(False, "docker missing")), \
                    mock.patch.object(r.models, "chat") as chat_mock:
                with self.assertRaises(r.SandboxUnavailableError):
                    r.run_pilot_c(
                        ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                        pricing_path=pricing_file, max_usd=5.0, data_dir=tmp_path,
                    )
                chat_mock.assert_not_called()

                buf_out, buf_err = io.StringIO(), io.StringIO()
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    code = r.main([
                        "--pilot-c", "--problems", "C01", "--live",
                        "--worker", cid, "--data-dir", str(tmp_path),
                        "--allow-remote", "--pricing", str(pricing_file), "--max-usd", "5.0",
                    ])
                self.assertEqual(code, 2)

            # CLI unsafe_host without explicit --allow-unsafe-host-exec must fail closed
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                code_unsafe = r.main([
                    "--pilot-c", "--problems", "C01", "--live", "--exec-mode", "unsafe_host",
                ])
            self.assertEqual(code_unsafe, 2)

            # export_only mode exports files for manual review and NEVER executes model code
            exp_dir = tmp_path / "manual_exports"
            with mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\nraise RuntimeError('must not execute')\n```\n"
            )), mock.patch.object(r, "_run_unittest_in_dir") as run_test_mock:
                res = r.run_pilot_c(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=5.0, max_single_tokens=4096,
                    data_dir=tmp_path, exec_mode="export_only", export_dir=exp_dir,
                )
            run_test_mock.assert_not_called()
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(res["deliveries"]), 2)
            for d in res["deliveries"]:
                self.assertEqual(d["execution_mode"], "export_only")
                self.assertIsNone(d["public_passed"])
                self.assertIsNone(d["hidden_pass_all"])
                self.assertTrue((Path(d["exported_to"]) / "review_manifest.json").is_file())

    def test_aborted_budget_delivery_preserves_spent_usage_on_resume_and_jev_raw_invariants(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)
            cp = tmp_path / "cp_abort.json"

            # C01 C101 (2 modules) uses 2 calls in export_only; set cap so call 1 succeeds and call 2 hits BudgetExceededError.
            # Worst-case call with max_single_tokens=500 and ~1000 chars prompt is ~$0.0012; allow 1 call under $0.0028, block 2nd.
            call_n = 0

            def chat_two_step(provider, msgs, effort, max_tokens, timeout, temperature=0):
                nonlocal call_n
                call_n += 1
                if call_n == 2:
                    raise r.BudgetExceededError("simulated mid-delivery cap")
                return self._fake_chat_resp(
                    "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n",
                    pt=1000, hit=500, ct=200,
                )

            with mock.patch.object(r.models, "chat", side_effect=chat_two_step):
                first = r.run_pilot_c(
                    ["C01"], arms_pair=("C101",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    max_single_tokens=512, data_dir=tmp_path, checkpoint_path=cp,
                    exec_mode="export_only", export_dir=tmp_path / "exp1",
                )
            self.assertFalse(first["ok"])
            self.assertTrue(first["stopped_by_budget"])
            self.assertEqual(len(first["deliveries"]), 0)
            self.assertEqual(len(first["aborted_deliveries"]), 1)
            self.assertEqual(len(first["aborted_deliveries"][0]["requests"]), 1)
            spent_before = first["total_cost"]["peak_usd"]
            self.assertGreater(spent_before, 0.0)

            # Resume cleanly: must retain the 1 aborted request's spend + 2 new completed requests = 3 calls
            with mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n",
                pt=1000, hit=500, ct=200,
            )):
                resumed = r.run_pilot_c(
                    ["C01"], arms_pair=("C101",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    max_single_tokens=512, data_dir=tmp_path, checkpoint_path=cp,
                    resume=True, exec_mode="export_only", export_dir=tmp_path / "exp2",
                )
            self.assertTrue(resumed["ok"])
            self.assertEqual(resumed["total_cost"]["calls"], 3)
            self.assertAlmostEqual(resumed["total_cost"]["peak_usd"], spent_before * 3, places=6)

        # Jev classify raw_jev_summary invariants (offline mock)
        with mock.patch.object(r, "resolve_experiment_endpoints", return_value=(None, {"url": "http://127.0.0.1:8792"}, None, False)), \
                mock.patch.object(r.models, "decision", return_value=("review", 0.9, None)), \
                mock.patch.object(r.models, "pop_decision_margin", return_value=0.5):
            rj = r.run_pilot_j_classify(dry_run=False)
        self.assertTrue(rj["ok"])
        raw_s = rj["jev_sync"]["raw_jev_summary"]
        self.assertIsNotNone(raw_s)
        self.assertEqual(raw_s["per_cue"]["explicit"]["total"] + raw_s["per_cue"]["implicit"]["total"], 50)
        self.assertEqual(
            raw_s["per_cue"]["explicit"]["correct"] + raw_s["per_cue"]["implicit"]["correct"],
            raw_s["correct"],
        )
        self.assertEqual(sum(v["correct"] for v in raw_s["per_kind"].values()), raw_s["correct"])

    def test_existing_output_archive_not_overwritten_without_resume_and_exports_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "old_archive.json"
            old_content = '{"pilot_k":{"arms":[]}}'
            archive.write_text(old_content, encoding="utf-8")

            # CLI without --resume must refuse to overwrite existing file
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = r.main(["--pilot-k", "--problems", "C01", "--out", str(archive)])
            self.assertNotEqual(rc, 0)
            self.assertEqual(archive.read_text(encoding="utf-8"), old_content)

            # Direct Python runner calls without resume=True must also refuse to overwrite
            for fn in (
                lambda: r.run_pilot_k(["C01"], dry_run=True, checkpoint_path=archive),
                lambda: r.run_pilot_r(["LOG"], dry_run=True, checkpoint_path=archive),
                lambda: r.run_pilot_c(["C01"], dry_run=True, checkpoint_path=archive),
            ):
                with self.assertRaises(r.ResumeMismatchError):
                    fn()
            self.assertEqual(archive.read_text(encoding="utf-8"), old_content)

            # Repeated export_only runs must preserve prior snapshot directories
            cid, pricing_file = self._make_remote_env(tmp_path)
            exp_dir = tmp_path / "exports"
            with mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
            )):
                out1 = r.run_pilot_c(
                    ["C01"], arms_pair=("C001",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    max_single_tokens=4096, data_dir=tmp_path,
                    exec_mode="export_only", export_dir=exp_dir,
                )
                out2 = r.run_pilot_c(
                    ["C01"], arms_pair=("C001",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=5.0,
                    max_single_tokens=4096, data_dir=tmp_path,
                    exec_mode="export_only", export_dir=exp_dir,
                )
            p1 = Path(out1["deliveries"][0]["exported_to"])
            p2 = Path(out2["deliveries"][0]["exported_to"])
            self.assertNotEqual(p1, p2)
            self.assertTrue(p1.is_dir() and p2.is_dir())

    def test_combined_checkpoint_preserved_on_resume_and_prechecks_all_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cp = tmp_path / "combined.json"
            args = ["--pilot-k", "--pilot-c", "--problems", "C01", "--out", str(cp)]
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                self.assertEqual(r.main(args), 0)

            data = json.loads(cp.read_text(encoding="utf-8"))
            self.assertEqual(sorted(data.keys()), ["pilot_c", "pilot_k"])
            data["pilot_k"]["arms"].pop()
            cp.write_text(json.dumps(data), encoding="utf-8")

            # Mismatched C cap during combined resume must fail before touching K or cp
            before = cp.read_bytes()
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc_bad = r.main(args + ["--max-single-tokens", "4096", "--resume"])
            self.assertNotEqual(rc_bad, 0)
            self.assertEqual(cp.read_bytes(), before)

            # Valid combined resume completes missing K arm while preserving pilot_c
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc_ok = r.main(args + ["--resume"])
            self.assertEqual(rc_ok, 0)
            resumed = json.loads(cp.read_text(encoding="utf-8"))
            self.assertEqual(sorted(resumed.keys()), ["pilot_c", "pilot_k"])
            self.assertTrue(resumed["pilot_k"]["ok"] and resumed["pilot_c"]["ok"])
            self.assertEqual(len(resumed["pilot_k"]["arms"]), 2)

    def test_retry_reserve_persisted_and_restored_across_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)
            cp = tmp_path / "retry_k.json"
            resp = self._fake_chat_resp("offline", pt=100, hit=0, ct=20)
            with mock.patch.object(r.models, "chat", side_effect=[TimeoutError("timeout")] + [resp] * 16), \
                    mock.patch.object(r.time, "sleep", return_value=None):
                first = r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=1.0, data_dir=tmp_path, checkpoint_path=cp,
                )
            with mock.patch.object(r.models, "chat", side_effect=AssertionError("should not call chat on full resume")):
                second = r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=1.0, data_dir=tmp_path, checkpoint_path=cp, resume=True,
                )
                third = r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=1.0, data_dir=tmp_path, checkpoint_path=cp, resume=True,
                )
            self.assertGreater(first["cost"]["reserved_unaccounted_usd"], 0.0)
            self.assertAlmostEqual(first["cost"]["peak_usd_committed"], second["cost"]["peak_usd_committed"], places=6)
            self.assertAlmostEqual(second["cost"]["peak_usd_committed"], third["cost"]["peak_usd_committed"], places=6)
            self.assertEqual(second["cost"]["failed_calls"], first["cost"]["failed_calls"])

    def test_docker_launcher_error_is_infra_failure_not_scored_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)

            def fake_subproc(cmd, *args, **kwargs):
                if len(cmd) > 1 and cmd[1] == "info":
                    return subprocess.CompletedProcess(cmd, 0, "mock", "")
                return subprocess.CompletedProcess(cmd, 125, "", "docker: image unavailable")

            with mock.patch.object(r.shutil, "which", return_value="docker"), \
                    mock.patch.object(r.subprocess, "run", side_effect=fake_subproc), \
                    mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp("offline")):
                result = r.run_pilot_c(
                    ["C01"], arms_pair=("C001",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=1.0, data_dir=tmp_path,
                )
            self.assertFalse(result["ok"])
            self.assertEqual(result["deliveries"], [])
            self.assertGreaterEqual(len(result["infra_errors"]), 1)
            self.assertEqual(len(result["aborted_deliveries"]), 1)
            self.assertEqual(len(result["aborted_deliveries"][0]["requests"]), 1)

    def test_paid_request_before_public_or_hidden_test_timeout_is_preserved_on_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)
            cp = tmp_path / "timeout_c.json"
            chat_mock = mock.Mock(return_value=self._fake_chat_resp("offline"))

            with mock.patch.object(r, "check_sandbox_available", return_value=(True, "mock")), \
                    mock.patch.object(r, "_run_unittest_in_dir", side_effect=subprocess.TimeoutExpired("mock", 30)), \
                    mock.patch.object(r.models, "chat", chat_mock):
                first = r.run_pilot_c(
                    ["C01"], arms_pair=("C001",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=1.0,
                    data_dir=tmp_path, checkpoint_path=cp,
                )
                self.assertFalse(first["ok"])
                self.assertEqual(first["total_cost"]["calls"], 1)
                resumed = r.run_pilot_c(
                    ["C01"], arms_pair=("C001",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=1.0,
                    data_dir=tmp_path, checkpoint_path=cp, resume=True,
                )
                self.assertFalse(resumed["ok"])
                self.assertEqual(resumed["total_cost"]["calls"], chat_mock.call_count)
                self.assertEqual(chat_mock.call_count, 2)

            # Hidden test timeout after public test pass must also preserve spent request
            cp_hid = tmp_path / "timeout_hid.json"
            chat_mock2 = mock.Mock(return_value=self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
            ))

            def pub_ok_hid_timeout(work_dir, test_subdir, *args, **kwargs):
                if test_subdir == "public_tests":
                    return {"ok": True, "returncode": 0, "ran": 4, "ms": 1, "exec_mode": "sandbox", "failed_tests": [], "tail": "OK"}
                raise subprocess.TimeoutExpired("mock-hidden", 30)

            with mock.patch.object(r, "check_sandbox_available", return_value=(True, "mock")), \
                    mock.patch.object(r, "_run_unittest_in_dir", side_effect=pub_ok_hid_timeout), \
                    mock.patch.object(r.models, "chat", chat_mock2):
                hid_first = r.run_pilot_c(
                    ["C01"], arms_pair=("C001",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=1.0,
                    data_dir=tmp_path, checkpoint_path=cp_hid,
                )
                self.assertFalse(hid_first["ok"])
                self.assertEqual(len(hid_first["aborted_deliveries"][0]["requests"]), 1)
                hid_resumed = r.run_pilot_c(
                    ["C01"], arms_pair=("C001",), worker_id=cid, dry_run=False,
                    allow_remote=True, pricing_path=pricing_file, max_usd=1.0,
                    data_dir=tmp_path, checkpoint_path=cp_hid, resume=True,
                )
                self.assertEqual(hid_resumed["total_cost"]["calls"], chat_mock2.call_count)

    def test_incomplete_records_rejected_on_resume_for_k_r_and_c(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)

            # K: 7 of 8 records in an arm must be rejected on resume
            cp_k = tmp_path / "partial_k.json"
            with mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp("offline")):
                r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=1.0, data_dir=tmp_path, checkpoint_path=cp_k,
                )
            k_doc = json.loads(cp_k.read_text(encoding="utf-8"))
            k_doc["pilot_k"]["arms"][0]["records"].pop()
            cp_k.write_text(json.dumps(k_doc), encoding="utf-8")
            with self.assertRaises(r.ResumeMismatchError):
                r.run_pilot_k(
                    ["C01"], worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=1.0, data_dir=tmp_path, checkpoint_path=cp_k, resume=True,
                )

            # R: 2 of 3 steps in an arm must be rejected on resume
            cp_r = tmp_path / "partial_r.json"
            r.run_pilot_r(["LOG"], dry_run=True, checkpoint_path=cp_r)
            r_doc = json.loads(cp_r.read_text(encoding="utf-8"))
            r_doc["pilot_r"]["arms"][0]["steps"].pop()
            cp_r.write_text(json.dumps(r_doc), encoding="utf-8")
            with self.assertRaises(r.ResumeMismatchError):
                r.run_pilot_r(["LOG"], dry_run=True, checkpoint_path=cp_r, resume=True)

            # C: delivery missing required field must be rejected on resume
            cp_c = tmp_path / "partial_c.json"
            r.run_pilot_c(["C01"], dry_run=True, checkpoint_path=cp_c)
            c_doc = json.loads(cp_c.read_text(encoding="utf-8"))
            del c_doc["pilot_c"]["deliveries"][0]["budget"]
            cp_c.write_text(json.dumps(c_doc), encoding="utf-8")
            with self.assertRaises(r.ResumeMismatchError):
                r.run_pilot_c(["C01"], dry_run=True, checkpoint_path=cp_c, resume=True)

    def test_gpu_telemetry_and_failure_classification_helpers(self):
        fake_smi = subprocess.CompletedProcess(
            ["nvidia-smi"], 0, "NVIDIA GeForce RTX 4060 Laptop GPU, 8188, 7012, 1176, 67, 48.25\n", "",
        )
        with mock.patch.object(r.shutil, "which", return_value="nvidia-smi"), \
                mock.patch.object(r.subprocess, "run", return_value=fake_smi):
            snap = r.sample_gpu_telemetry()
        self.assertIsNotNone(snap)
        self.assertEqual(snap["vram_total_mib"], 8188)
        self.assertEqual(snap["vram_used_mib"], 7012)
        self.assertAlmostEqual(snap["temp_c"], 67.0)
        self.assertAlmostEqual(snap["power_w"], 48.25)

        b_ok = r.TaskBudget(module_count=2, max_single_output_tokens=4096)
        self.assertEqual(
            r.classify_delivery_failure(
                public_passed=True, public_tests_intact=True, hidden_pass_all=True,
                budget=b_ok, requests_log=[],
            ),
            "passed",
        )
        b_trunc = r.TaskBudget(module_count=2, max_single_output_tokens=4096)
        b_trunc.consume(completion_tokens=4096, elapsed_s=50.0, finish_reason="length")
        self.assertEqual(
            r.classify_delivery_failure(
                public_passed=False, public_tests_intact=True, hidden_pass_all=False,
                budget=b_trunc, requests_log=[],
            ),
            "truncated_and_failed",
        )
        self.assertEqual(
            r.classify_delivery_failure(
                public_passed=True, public_tests_intact=True, hidden_pass_all=False,
                budget=b_ok, requests_log=[{"role": "direct", "applied_files": ["a.py"]}],
            ),
            "hidden_failed",
        )

    def test_resume_preserves_initial_run_meta_records_partial_resume_and_blocks_engine_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1) Zero-delivery resume preserves initial run_meta.git_sha and does not create bogus resume entries
            cp = tmp_path / "dry_c.json"
            args = ["--pilot-c", "--problems", "C01", "--arms", "L0,L1", "--out", str(cp)]
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                    mock.patch.object(r, "git_head_sha", side_effect=["old_sha", "new_sha"]):
                self.assertEqual(r.main(args), 0)
                old_doc = json.loads(cp.read_text(encoding="utf-8"))["pilot_c"]
                self.assertEqual(old_doc["run_meta"]["git_sha"], "old_sha")
                self.assertEqual(len(old_doc["run_meta"]["runner_sha256"]), 24)
                self.assertEqual(old_doc["resume_runs"], [])
                before_bytes = cp.read_bytes()

                self.assertEqual(r.main(args + ["--resume"]), 0)
                new_doc = json.loads(cp.read_text(encoding="utf-8"))["pilot_c"]
                self.assertEqual(old_doc["deliveries"], new_doc["deliveries"])
                self.assertEqual(new_doc["run_meta"], old_doc["run_meta"])
                self.assertEqual(new_doc["run_meta"]["git_sha"], "old_sha")
                self.assertEqual(new_doc["resume_runs"], [])
                self.assertEqual(cp.read_bytes(), before_bytes)

            # 2) Partial resume keeps initial run_meta intact and records resume scope separately
            raw_doc = json.loads(cp.read_text(encoding="utf-8"))
            removed = raw_doc["pilot_c"]["deliveries"].pop()
            cp.write_text(json.dumps(raw_doc), encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                    mock.patch.object(r, "git_head_sha", return_value="resumed_sha"), \
                    mock.patch.object(r, "runner_script_sha256", return_value="abc123runnerdigest000001"):
                self.assertEqual(r.main(args + ["--resume"]), 0)
            part_doc = json.loads(cp.read_text(encoding="utf-8"))["pilot_c"]
            self.assertTrue(part_doc["ok"])
            self.assertEqual(len(part_doc["deliveries"]), 2)
            self.assertEqual(part_doc["run_meta"]["git_sha"], "old_sha")
            self.assertEqual(len(part_doc["resume_runs"]), 1)
            rr0 = part_doc["resume_runs"][0]
            self.assertEqual(rr0["git_sha"], "resumed_sha")
            self.assertEqual(rr0["runner_sha256"], "abc123runnerdigest000001")
            self.assertEqual(rr0["existing_count"], 1)
            self.assertEqual(rr0["pending_keys"], [[removed["problem"], removed["arm"]]])
            self.assertEqual(rr0["added_keys"], [[removed["problem"], removed["arm"]]])
            self.assertEqual(rr0["added_count"], 1)

            # 3) Local engine compatibility check blocks mismatched engine on resume before any model call
            cp_loc = tmp_path / "local_c.json"
            local_ep = {"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2", "revision": "r1"}
            eng_v1 = {
                "engine_brand": "Fermion Studio",
                "engine_version": "0.3.33",
                "model": "Neutrino-2",
                "context_window": 16384,
                "max_seq": 16384,
                "kv_label": "Fermion-KV 4-bit (GPU)",
                "spec_label": "off",
                "last_decode_tok_s": 40.0,
            }
            eng_v1_dynamic = dict(eng_v1, last_decode_tok_s=28.5, kv_mb=512)
            eng_v2_incompat = dict(eng_v1, engine_version="0.4.0", context_window=8192)
            fake_resp = self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
            )
            with mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1), \
                    mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(r, "git_head_sha", return_value="loc_sha_1"), \
                    mock.patch.object(r.models, "chat", return_value=fake_resp):
                first_loc = r.run_pilot_c(
                    ["C01"], arms_pair=("L0", "L1"), dry_run=False, checkpoint_path=cp_loc,
                    exec_mode="export_only", export_dir=tmp_path / "exp_loc1",
                )
            self.assertTrue(first_loc["ok"])
            loc_doc = json.loads(cp_loc.read_text(encoding="utf-8"))
            loc_doc["pilot_c"]["deliveries"].pop()
            cp_loc.write_text(json.dumps(loc_doc), encoding="utf-8")
            before_loc = cp_loc.read_bytes()

            with mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v2_incompat), \
                    mock.patch.object(r.models, "chat") as chat_blocked:
                with self.assertRaises(r.ResumeMismatchError):
                    r.run_pilot_c(
                        ["C01"], arms_pair=("L0", "L1"), dry_run=False, checkpoint_path=cp_loc,
                        resume=True, exec_mode="export_only", export_dir=tmp_path / "exp_loc2",
                    )
                chat_blocked.assert_not_called()
            self.assertEqual(cp_loc.read_bytes(), before_loc)

            # Compatible static engine fields with changed dynamic telemetry succeed and preserve initial run_meta
            with mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1_dynamic), \
                    mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(r, "git_head_sha", return_value="loc_sha_2"), \
                    mock.patch.object(r.models, "chat", return_value=fake_resp):
                resumed_loc = r.run_pilot_c(
                    ["C01"], arms_pair=("L0", "L1"), dry_run=False, checkpoint_path=cp_loc,
                    resume=True, exec_mode="export_only", export_dir=tmp_path / "exp_loc3",
                )
            self.assertTrue(resumed_loc["ok"])
            self.assertEqual(resumed_loc["run_meta"]["git_sha"], "loc_sha_1")
            self.assertEqual(resumed_loc["run_meta"]["engine_metadata"]["last_decode_tok_s"], 40.0)
            self.assertEqual(resumed_loc["resume_runs"][0]["git_sha"], "loc_sha_2")
            self.assertEqual(resumed_loc["resume_runs"][0]["engine_metadata"]["last_decode_tok_s"], 28.5)
            self.assertEqual(resumed_loc["resume_runs"][0]["added_count"], 1)

    def test_probe_local_engine_metadata_matches_configured_model_id(self):
        class _FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        models_payload = {
            "data": [
                {"id": "other-model", "context_window": 999},
                {"id": "Neutrino-2", "context_window": 16384},
            ]
        }
        health_payload = {"brand_name": "Fermion Studio", "version": "0.3.33", "model": "Neutrino-2"}

        def fake_urlopen(url: str, timeout: int = 2):
            if url.endswith("/health"):
                return _FakeResp(health_payload)
            if url.endswith("/models"):
                return _FakeResp(models_payload)
            raise AssertionError(f"unexpected url {url}")

        with mock.patch.object(r.urllib.request, "urlopen", side_effect=fake_urlopen):
            matched = r.probe_local_engine_metadata({"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2"})
            self.assertEqual(matched.get("context_window"), 16384)

            unmatched = r.probe_local_engine_metadata({"url": "http://127.0.0.1:8765/v1", "model": "unknown-model"})
            self.assertNotIn("context_window", unmatched)

            ambiguous = r.probe_local_engine_metadata({"url": "http://127.0.0.1:8765/v1"})
            self.assertNotIn("context_window", ambiguous)

    def test_gpu_telemetry_fault_resilience_and_invoke_usage_persistence(self):
        # 1) UnicodeDecodeError and non-finite numeric values are handled non-fatally
        with mock.patch.object(r.shutil, "which", return_value="nvidia-smi"), \
                mock.patch.object(r.subprocess, "run", side_effect=UnicodeDecodeError("gbk", b"\xff", 0, 1, "bad")):
            self.assertIsNone(r.sample_gpu_telemetry())

        bad_nums = subprocess.CompletedProcess(["nvidia-smi"], 0, "RTX 4060, 8188, NaN, inf, [N/A], -inf\n", "")
        with mock.patch.object(r.shutil, "which", return_value="nvidia-smi"), \
                mock.patch.object(r.subprocess, "run", return_value=bad_nums):
            snap = r.sample_gpu_telemetry()
        self.assertIsNotNone(snap)
        self.assertEqual(snap["vram_total_mib"], 8188)
        self.assertIsNone(snap["vram_used_mib"])
        self.assertIsNone(snap["vram_free_mib"])
        self.assertIsNone(snap["temp_c"])
        self.assertIsNone(snap["power_w"])

        # 2) Telemetry crash during a local delivery never aborts delivery or loses request usage
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_ep = {"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2", "revision": "r1"}
            fake_resp = self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n",
                pt=500, hit=100, ct=222,
            )
            with mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(r, "sample_gpu_telemetry", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "boom")), \
                    mock.patch.object(r.models, "chat", return_value=fake_resp):
                res = r.run_single_c_delivery(
                    "C01", "L0", dry_run=False, exec_mode="export_only", export_dir=tmp_path / "exp",
                )
            self.assertEqual(res["budget"]["calls_used"], 1)
            self.assertEqual(res["budget"]["output_tokens_used"], 222)
            self.assertEqual(res["cost"]["calls"], 1)
            self.assertEqual(len(res["requests"]), 1)
            self.assertNotIn("gpu", res["requests"][0])
            self.assertIsNone(res["vram_peak_mib"])

    def test_l0_unclosed_block_not_counted_as_first_complete_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cid, pricing_file = self._make_remote_env(tmp_path)
            unclosed_raw = (
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
                "### FILE: c01_task_counter/counter.py\n```python\ndef count_tasks(lines):\n"
            )
            clean_raw = (
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
                "### FILE: c01_task_counter/counter.py\n```python\ndef count_tasks(lines):\n    return {}\n```\n"
            )
            pass_res = {"ok": True, "returncode": 0, "ran": 4, "ms": 1, "exec_mode": "sandbox", "failed_tests": [], "tail": "OK"}

            with mock.patch.object(r, "check_sandbox_available", return_value=(True, "mock")), \
                    mock.patch.object(r, "_run_unittest_in_dir", return_value=pass_res), \
                    mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp(unclosed_raw)):
                res_unclosed = r.run_single_c_delivery(
                    "C01", "L0", worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=5.0, data_dir=tmp_path,
                )
            self.assertTrue(res_unclosed["requests"][0]["unclosed"])
            self.assertTrue(res_unclosed["public_passed"])
            self.assertIsNone(res_unclosed["first_complete_passed"])

            with mock.patch.object(r, "check_sandbox_available", return_value=(True, "mock")), \
                    mock.patch.object(r, "_run_unittest_in_dir", return_value=pass_res), \
                    mock.patch.object(r.models, "chat", return_value=self._fake_chat_resp(clean_raw)):
                res_clean = r.run_single_c_delivery(
                    "C01", "L0", worker_id=cid, dry_run=False, allow_remote=True,
                    pricing_path=pricing_file, max_usd=5.0, data_dir=tmp_path,
                )
            self.assertFalse(res_clean["requests"][0]["unclosed"])
            self.assertTrue(res_clean["first_complete_passed"])

    def test_legacy_complete_checkpoints_k_r_c_ds_resume_twice_byte_identical_zero_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_ep = {"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2", "revision": "r1"}
            judge_ep = {"url": "http://127.0.0.1:8792/v1", "model": "jevk5-4b", "revision": "r1"}
            eng_v1 = {
                "engine_brand": "Fermion Studio",
                "engine_version": "0.3.33",
                "model": "Neutrino-2",
                "context_window": 16384,
                "max_seq": 16384,
                "kv_label": "Fermion-KV 4-bit (GPU)",
                "spec_label": "off",
            }
            fake_code = self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
            )
            fake_text = self._fake_chat_resp("concise answer")
            exp_dir = tmp_path / "exports"

            cases = [
                ("pilot_k", ["--pilot-k", "--problems", "C01"], None, fake_text, ("run_meta", "resume_runs")),
                ("pilot_r", ["--pilot-r", "--probes", "LOG"], judge_ep, fake_text, ("run_meta", "resume_runs")),
                ("pilot_c", ["--pilot-c", "--problems", "C01", "--arms", "L0,L1", "--max-single-tokens", "4096",
                             "--exec-mode", "export_only", "--export-dir", str(exp_dir)], None, fake_code, ("resume_runs",)),
                ("pilot_ds", ["--pilot-ds", "--problems", "C01", "--max-single-tokens", "4096",
                              "--exec-mode", "export_only", "--export-dir", str(exp_dir)], None, fake_code, ("run_meta", "resume_runs")),
            ]

            for sec_key, base_args, j_ep, resp_obj, strip_keys in cases:
                cp = tmp_path / f"legacy_{sec_key}.json"
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                        mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, j_ep, None, False)), \
                        mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1), \
                        mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                        mock.patch.object(r.models, "decision", return_value=("review", 0.95, None)), \
                        mock.patch.object(r.models, "pop_decision_margin", return_value=0.5), \
                        mock.patch.object(r.models, "chat", return_value=resp_obj):
                    rc_init = r.main(base_args + ["--live", "--out", str(cp)])
                self.assertEqual(rc_init, 0, sec_key)

                # Simulate historical archive without run_meta and/or resume_runs in compact JSON formatting
                doc = json.loads(cp.read_text(encoding="utf-8"))
                for sk in strip_keys:
                    doc[sec_key].pop(sk, None)
                cp.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                raw_before = cp.read_bytes()

                # Two consecutive no-op resumes must exit 0, make zero model/network calls, and stay byte-identical
                with mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, j_ep, None, False)), \
                        mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1), \
                        mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                        mock.patch.object(r.urllib.request, "urlopen", side_effect=AssertionError("network disabled")), \
                        mock.patch.object(r.models, "chat", side_effect=AssertionError("zero calls permitted")):
                    for attempt in (1, 2):
                        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                            rc = r.main(base_args + ["--live", "--resume", "--out", str(cp)])
                        self.assertEqual(rc, 0, f"{sec_key} attempt {attempt}")
                        self.assertEqual(cp.read_bytes(), raw_before, f"{sec_key} modified on attempt {attempt}")

    def test_legacy_partial_local_checkpoint_missing_provenance_rejected_single_and_combined(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_ep = {"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2", "revision": "r1"}
            eng_v1 = {
                "engine_brand": "Fermion Studio",
                "engine_version": "0.3.33",
                "model": "Neutrino-2",
                "context_window": 16384,
                "max_seq": 16384,
            }
            eng_changed = dict(eng_v1, engine_version="0.9.0", context_window=8192)
            fake_code = self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
            )
            fake_text = self._fake_chat_resp("concise answer")
            exp_dir = tmp_path / "exports"

            # 1) Single-section legacy partial K, R, C lacking engine provenance must exit 2 with zero calls and zero writes
            single_specs = [
                ("pilot_k", "arms", ["--pilot-k", "--problems", "C01"], fake_text),
                ("pilot_r", "arms", ["--pilot-r", "--probes", "LOG"], fake_text),
                ("pilot_c", "deliveries", ["--pilot-c", "--problems", "C01", "--arms", "L0,L1",
                                           "--exec-mode", "export_only", "--export-dir", str(exp_dir)], fake_code),
            ]
            for sec_key, list_key, base_args, resp_obj in single_specs:
                cp = tmp_path / f"partial_{sec_key}.json"
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                        mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                        mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1), \
                        mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                        mock.patch.object(r.models, "chat", return_value=resp_obj):
                    self.assertEqual(r.main(base_args + ["--live", "--out", str(cp)]), 0)

                doc = json.loads(cp.read_text(encoding="utf-8"))
                doc[sec_key][list_key].pop()
                doc[sec_key]["ok"] = False
                doc[sec_key].pop("run_meta", None)
                doc[sec_key].pop("resume_runs", None)
                cp.write_text(json.dumps(doc), encoding="utf-8")
                before = cp.read_bytes()

                chat_mock = mock.Mock(return_value=resp_obj)
                err_buf = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err_buf), \
                        mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                        mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_changed), \
                        mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                        mock.patch.object(r.models, "chat", chat_mock):
                    rc = r.main(base_args + ["--live", "--resume", "--out", str(cp)])
                self.assertEqual(rc, 2, sec_key)
                self.assertEqual(chat_mock.call_count, 0, sec_key)
                self.assertEqual(cp.read_bytes(), before, sec_key)
                self.assertIn("--out", err_buf.getvalue())

            # 2) Combined checkpoint where one section is valid partial and the other lacks provenance must abort before any call
            for strip_target in ("pilot_c", "pilot_k"):
                cp_comb = tmp_path / f"comb_strip_{strip_target}.json"
                comb_args = [
                    "--pilot-k", "--pilot-c", "--problems", "C01", "--arms", "L0,L1",
                    "--live", "--exec-mode", "export_only", "--export-dir", str(exp_dir),
                    "--out", str(cp_comb),
                ]
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                        mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                        mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1), \
                        mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                        mock.patch.object(r.models, "chat", return_value=fake_code):
                    self.assertEqual(r.main(comb_args), 0)

                doc = json.loads(cp_comb.read_text(encoding="utf-8"))
                doc["pilot_k"]["arms"].pop()
                doc["pilot_k"]["ok"] = False
                doc["pilot_c"]["deliveries"].pop()
                doc["pilot_c"]["ok"] = False
                doc[strip_target].pop("run_meta", None)
                cp_comb.write_text(json.dumps(doc), encoding="utf-8")
                before_comb = cp_comb.read_bytes()

                chat_mock = mock.Mock(return_value=fake_code)
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                        mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                        mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1), \
                        mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                        mock.patch.object(r.models, "chat", chat_mock):
                    rc_comb = r.main(comb_args + ["--resume"])
                self.assertEqual(rc_comb, 2, strip_target)
                self.assertEqual(chat_mock.call_count, 0, f"sent calls despite {strip_target} missing provenance")
                self.assertEqual(cp_comb.read_bytes(), before_comb, strip_target)

    def test_new_format_partial_resume_records_added_keys_and_aborted_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cp = tmp_path / "new_partial.json"
            local_ep = {"url": "http://127.0.0.1:8765/v1", "model": "Neutrino-2", "revision": "r1"}
            eng_v1 = {
                "engine_brand": "Fermion Studio",
                "engine_version": "0.3.33",
                "model": "Neutrino-2",
                "context_window": 16384,
                "max_seq": 16384,
                "last_decode_tok_s": 40.0,
            }
            eng_v1_dyn = dict(eng_v1, last_decode_tok_s=27.5, kv_mb=768)
            fake_code = self._fake_chat_resp(
                "### FILE: c01_task_counter/parser.py\n```python\ndef parse_line(s):\n    return None\n```\n"
            )
            with mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1), \
                    mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(r, "git_head_sha", return_value="init_sha"), \
                    mock.patch.object(r.models, "chat", return_value=fake_code):
                first = r.run_pilot_c(
                    ["C01"], arms_pair=("L0", "L1"), dry_run=False, checkpoint_path=cp,
                    exec_mode="export_only", export_dir=tmp_path / "exp0",
                )
            self.assertTrue(first["ok"])

            doc = json.loads(cp.read_text(encoding="utf-8"))
            dropped = doc["pilot_c"]["deliveries"].pop()
            doc["pilot_c"]["ok"] = False
            cp.write_text(json.dumps(doc), encoding="utf-8")

            # Resume 1 fails mid-delivery -> aborted_keys populated while initial run_meta stays intact
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1_dyn), \
                    mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(r, "git_head_sha", return_value="abort_sha"), \
                    mock.patch.object(r.models, "chat", side_effect=RuntimeError("simulated local fault")):
                aborted = r.run_pilot_c(
                    ["C01"], arms_pair=("L0", "L1"), dry_run=False, checkpoint_path=cp,
                    resume=True, exec_mode="export_only", export_dir=tmp_path / "exp1",
                )
            self.assertFalse(aborted["ok"])
            self.assertEqual(aborted["run_meta"]["git_sha"], "init_sha")
            self.assertEqual(len(aborted["resume_runs"]), 1)
            self.assertEqual(aborted["resume_runs"][0]["git_sha"], "abort_sha")
            self.assertEqual(aborted["resume_runs"][0]["added_keys"], [])
            self.assertEqual(aborted["resume_runs"][0]["aborted_keys"], [[dropped["problem"], dropped["arm"]]])

            # Resume 2 succeeds -> added_keys populated and prior aborted resume record preserved
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(r, "resolve_experiment_endpoints", return_value=(local_ep, None, None, False)), \
                    mock.patch.object(r, "probe_local_engine_metadata", return_value=eng_v1_dyn), \
                    mock.patch.object(r, "sample_gpu_telemetry", return_value=None), \
                    mock.patch.object(r, "git_head_sha", return_value="final_sha"), \
                    mock.patch.object(r.models, "chat", return_value=fake_code):
                completed = r.run_pilot_c(
                    ["C01"], arms_pair=("L0", "L1"), dry_run=False, checkpoint_path=cp,
                    resume=True, exec_mode="export_only", export_dir=tmp_path / "exp2",
                )
            self.assertTrue(completed["ok"])
            self.assertEqual(completed["run_meta"]["git_sha"], "init_sha")
            self.assertEqual(len(completed["resume_runs"]), 2)
            self.assertEqual(completed["resume_runs"][0]["aborted_keys"], [[dropped["problem"], dropped["arm"]]])
            self.assertEqual(completed["resume_runs"][1]["git_sha"], "final_sha")
            self.assertEqual(completed["resume_runs"][1]["added_keys"], [[dropped["problem"], dropped["arm"]]])
            self.assertEqual(completed["resume_runs"][1]["added_count"], 1)
            self.assertEqual(completed["resume_runs"][1]["aborted_keys"], [])


if __name__ == "__main__":
    unittest.main()
