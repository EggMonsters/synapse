"""Deterministic unit & integration tests for Synapse V2 quality_gates.py."""

import contextlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import synapse_core.verification.gates as qg
import synapse_core.execution.worktree as workspace_iso
from synapse_core.core.engine import Engine


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@local")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


class PathAndProtectedTestGuardTests(unittest.TestCase):
    def test_normalize_path_handles_windows_ranges_and_context_annotations(self):
        self.assertEqual(qg.normalize_path(r".\src\api.py"), "src/api.py")
        self.assertEqual(qg.normalize_path("src/api.py (L10-L45)"), "src/api.py")
        self.assertEqual(qg.normalize_path("src/api.py (AST:parse,validate)"), "src/api.py")
        self.assertEqual(qg.normalize_path("src/api.py:12-30"), "src/api.py")
        self.assertEqual(qg.normalize_path(".github/workflows/ci.yml"), ".github/workflows/ci.yml")
        self.assertEqual(qg.normalize_path('"src/my file.py"'), "src/my file.py")
        self.assertEqual(qg.normalize_path("."), "")

    def test_protected_test_patterns_and_authorizations(self):
        # Default patterns catch test_*.py, *_test.py, tests/* anywhere appropriately
        self.assertTrue(qg.is_protected_test("test_engine.py"))
        self.assertTrue(qg.is_protected_test("pkg/test_auth.py"))
        self.assertTrue(qg.is_protected_test("auth_test.py"))
        self.assertTrue(qg.is_protected_test("src/auth_test.py"))
        self.assertTrue(qg.is_protected_test("tests/helper.py"))
        self.assertTrue(qg.is_protected_test("tests/unit/test_billing.py"))

        # Normal source files are not flagged
        self.assertFalse(qg.is_protected_test("src/app.py"))
        self.assertFalse(qg.is_protected_test("src/testing_utils.py"))
        self.assertFalse(qg.is_protected_test("src/contest.py"))

        # Explicit path protection (list and single-string input)
        self.assertTrue(qg.is_protected_test("acceptance/spec.py", ["acceptance/spec.py"]))
        self.assertFalse(qg.is_protected_test("other/acceptance/spec.py", ["acceptance/spec.py"]))
        self.assertTrue(qg.is_protected_test("spec_a.py", "spec_*.py"))
        self.assertFalse(qg.is_protected_test("app.py", "spec_*.py"))

        # Even if listed in write_files, modifying a protected test fails when allow_protected=False
        v1 = qg.check_protected_tests(["test_app.py"], write_files=["test_app.py"], allow_protected=False)
        self.assertEqual(len(v1), 1)
        self.assertEqual(v1[0]["type"], "protected_test")
        self.assertIn("受保护验收测试禁止擅自修改", v1[0]["message"])

        # Authorized via explicit allow_test_edits
        v2 = qg.check_protected_tests(["test_app.py"], allow_test_edits=["test_app.py"])
        self.assertEqual(v2, [])

        # Authorized via write_files + allow_protected=True
        v3 = qg.check_protected_tests(["test_app.py"], write_files=["test_app.py"], allow_protected=True)
        self.assertEqual(v3, [])

        # allow_protected=True does NOT authorize protected tests outside write_files
        v4 = qg.check_protected_tests(["test_other.py"], write_files=["test_app.py"], allow_protected=True)
        self.assertEqual(len(v4), 1)
        self.assertIn("受保护验收测试禁止擅自修改", v4[0]["message"])


class L1GateTests(unittest.TestCase):
    def test_l1_gate_with_explicit_changed_files_and_ast_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "good.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (root / "bom.py").write_bytes(b"\xef\xbb\xbfVALUE = 42\n")
            (root / "bad.py").write_text("x = 1\ndef broken(:\n    pass\n", encoding="utf-8")
            (root / "test_app.py").write_text("assert True\n", encoding="utf-8")

            # Clean pass inside contract
            ok_res = qg.run_l1_gate(root, write_files=["good.py", "bom.py"], changed_files=["good.py", "bom.py"])
            self.assertEqual(ok_res["level"], "L1")
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["violations"], [])
            self.assertEqual(ok_res["syntax_errors"], [])
            self.assertIsInstance(ok_res["ms"], int)
            self.assertGreaterEqual(ok_res["ms"], 0)

            # Write-contract violation
            wc_res = qg.run_l1_gate(root, write_files=["good.py"], changed_files=["good.py", "bom.py"])
            self.assertFalse(wc_res["ok"])
            self.assertEqual(len(wc_res["violations"]), 1)
            self.assertEqual(wc_res["violations"][0]["type"], "write_contract")
            self.assertEqual(wc_res["violations"][0]["path"], "bom.py")

            # AST syntax error reports exact file and line
            syn_res = qg.run_l1_gate(root, write_files=["bad.py"], changed_files=["bad.py"])
            self.assertFalse(syn_res["ok"])
            self.assertEqual(syn_res["error_type"], "syntax")
            self.assertEqual(len(syn_res["syntax_errors"]), 1)
            self.assertEqual(syn_res["syntax_errors"][0]["path"], "bad.py")
            self.assertEqual(syn_res["syntax_errors"][0]["line"], 2)
            self.assertIn("bad.py:2", syn_res["summary"])

            # Protected test violation even when write_files is omitted
            pt_res = qg.run_l1_gate(root, changed_files=["test_app.py"])
            self.assertFalse(pt_res["ok"])
            self.assertEqual(pt_res["error_type"], "protected_test")
            self.assertIn("受保护验收测试禁止擅自修改", pt_res["summary"])

            # Authorized protected test via write_files + allow_protected=True passes L1
            pt_ok = qg.run_l1_gate(
                root,
                write_files=["test_app.py"],
                changed_files=["test_app.py"],
                allow_protected=True,
            )
            self.assertTrue(pt_ok["ok"], pt_ok)

            # Invalid UTF-8 / null byte file triggers clean syntax error without crashing
            (root / "corrupt.py").write_bytes(b"x = 1\x00\n")
            corrupt_res = qg.run_l1_gate(root, write_files=["corrupt.py"], changed_files=["corrupt.py"])
            self.assertFalse(corrupt_res["ok"])
            self.assertEqual(corrupt_res["error_type"], "syntax")
            self.assertEqual(len(corrupt_res["syntax_errors"]), 1)

    @unittest.skipUnless(shutil.which("git"), "git executable required")
    def test_l1_gate_inside_git_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(
                Path(tmp) / "repo",
                {
                    "app.py": "def calc(x):\n    return x + 1\n",
                    "other.py": "VAL = 1\n",
                    "test_acceptance.py": "import unittest\n",
                },
            )
            wt = workspace_iso.create_worktree(repo, 42)
            wt_path = Path(wt["path"])

            # 1. Valid edit inside write_files passes L1
            (wt_path / "app.py").write_text("def calc(x):\n    return x + 2\n", encoding="utf-8")
            r1 = qg.run_l1_gate(wt_path, write_files=["app.py"])
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(r1["changed_files"], ["app.py"])

            # 2. Syntax error inside worktree fails L1 with exact line
            (wt_path / "app.py").write_text("def calc(x):\n    return (\n", encoding="utf-8")
            r2 = qg.run_l1_gate(wt_path, write_files=["app.py"])
            self.assertFalse(r2["ok"])
            self.assertEqual(len(r2["syntax_errors"]), 1)
            self.assertEqual(r2["syntax_errors"][0]["path"], "app.py")
            self.assertGreaterEqual(r2["syntax_errors"][0]["line"], 2)

            # Fix syntax, then modify protected test AND out-of-contract file
            (wt_path / "app.py").write_text("def calc(x):\n    return x + 2\n", encoding="utf-8")
            (wt_path / "test_acceptance.py").write_text("# tampered\n", encoding="utf-8")
            r3 = qg.run_l1_gate(wt_path, write_files=["app.py", "test_acceptance.py"])
            self.assertFalse(r3["ok"])
            self.assertTrue(any(v["type"] == "protected_test" for v in r3["violations"]))
            self.assertIn("受保护验收测试禁止擅自修改", r3["summary"])

            # Authorizing test_acceptance.py explicitly allows L1 to pass
            r4 = qg.run_l1_gate(
                wt_path,
                write_files=["app.py", "test_acceptance.py"],
                allow_test_edits=["test_acceptance.py"],
            )
            self.assertTrue(r4["ok"], r4)

            # Creating a brand-new untracked tests/ directory is expanded & guarded
            (wt_path / "tests").mkdir()
            (wt_path / "tests" / "test_sneaky.py").write_text("def bad(:\n", encoding="utf-8")
            r5 = qg.run_l1_gate(
                wt_path,
                write_files=["app.py", "test_acceptance.py"],
                allow_test_edits=["test_acceptance.py"],
            )
            self.assertFalse(r5["ok"])
            self.assertTrue(any(v["type"] == "write_contract" and v["path"] == "tests/test_sneaky.py" for v in r5["violations"]))
            self.assertTrue(any(v["type"] == "protected_test" and v["path"] == "tests/test_sneaky.py" for v in r5["violations"]))
            self.assertTrue(any(e["path"] == "tests/test_sneaky.py" for e in r5["syntax_errors"]))

            # Deleting a tracked protected test file is caught by Protected Test Guard without AST crash
            shutil.rmtree(wt_path / "tests")
            (wt_path / "test_acceptance.py").unlink()
            r6 = qg.run_l1_gate(wt_path, write_files=["app.py"])
            self.assertFalse(r6["ok"])
            self.assertTrue(any(v["type"] == "protected_test" and v["path"] == "test_acceptance.py" for v in r6["violations"]))
            self.assertEqual(r6["syntax_errors"], [])

            workspace_iso.cleanup_worktree(repo, 42)


class TestGateAdapterTests(unittest.TestCase):
    def test_level_and_timeout_validation(self):
        with self.assertRaises(ValueError):
            qg.run_test_gate("L1", ".", [sys.executable, "-c", "pass"])
        with self.assertRaises(ValueError):
            qg.run_test_gate("L6", ".", [sys.executable, "-c", "pass"])
        with self.assertRaises(ValueError):
            qg.run_test_gate("L2", ".", [sys.executable, "-c", "pass"], timeout=0)

    def test_l2_real_unittest_pass_fail_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_pass.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_one(self): self.assertEqual(1 + 1, 2)\n"
                "    def test_two(self): self.assertTrue(True)\n"
                "    @unittest.skip('skip demo')\n"
                "    def test_skip_decorator(self): pass\n"
                "    def test_skip_runtime(self): self.skipTest('runtime skip')\n",
                encoding="utf-8",
            )
            (root / "test_mixed.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok_1(self): self.assertEqual(2, 2)\n"
                "    def test_ok_2(self): self.assertEqual(3, 3)\n"
                "    def test_fail(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            pass\n"
                "    def test_err(self): return 1 / 0\n",
                encoding="utf-8",
            )

            res_ok = qg.run_test_gate(
                "L2",
                root,
                [sys.executable, "-m", "unittest", "test_pass", "-v"],
                timeout=30,
            )
            self.assertEqual(res_ok["level"], "L2")
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["exit_code"], 0)
            self.assertFalse(res_ok["timed_out"])
            self.assertEqual(res_ok["passed_count"], 2)
            self.assertEqual(res_ok["failed_count"], 0)
            self.assertEqual(res_ok["error_type"], "")

            res_mix = qg.run_test_gate(
                "L3",
                root,
                [sys.executable, "-m", "unittest", "test_mixed", "-v"],
                timeout=30,
            )
            self.assertEqual(res_mix["level"], "L3")
            self.assertFalse(res_mix["ok"])
            self.assertNotEqual(res_mix["exit_code"], 0)
            self.assertFalse(res_mix["timed_out"])
            self.assertEqual(res_mix["passed_count"], 2)
            self.assertEqual(res_mix["failed_count"], 2)
            self.assertEqual(res_mix["error_type"], "assertion")

            res_to = qg.run_test_gate(
                "L4",
                root,
                [sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=0.3,
            )
            self.assertEqual(res_to["level"], "L4")
            self.assertFalse(res_to["ok"])
            self.assertTrue(res_to["timed_out"])
            self.assertIsNone(res_to["exit_code"])
            self.assertEqual(res_to["error_type"], "timeout")

            res_missing = qg.run_test_gate("L5", root, ["__no_such_synapse_cmd_999__"], timeout=5)
            self.assertEqual(res_missing["level"], "L5")
            self.assertFalse(res_missing["ok"])
            self.assertIsNone(res_missing["exit_code"])
            self.assertEqual(res_missing["error_type"], "runtime")

    def test_parse_test_counts_unittest_pytest_and_error_taxonomy(self):
        # Unittest singular + failures/errors/skipped
        u1 = qg.parse_test_counts("", "Ran 1 test in 0.001s\n\nOK\n", ok=True, exit_code=0)
        self.assertEqual((u1["passed_count"], u1["failed_count"], u1["error_type"]), (1, 0, ""))

        u2 = qg.parse_test_counts(
            "",
            "FAIL: test_x\nAssertionError: 1 != 2\nRan 6 tests in 0.02s\n\nFAILED (failures=2, errors=1, skipped=1)\n",
            ok=False,
            exit_code=1,
        )
        self.assertEqual((u2["passed_count"], u2["failed_count"], u2["error_type"]), (2, 3, "assertion"))

        # Pytest standard, quiet, error-only, ANSI colored, and long duration
        p1 = qg.parse_test_counts(
            "\x1b[32m========== 5 passed, 1 skipped in 0.14s ==========\x1b[0m\n",
            ok=True,
            exit_code=0,
        )
        self.assertEqual((p1["passed_count"], p1["failed_count"], p1["error_type"]), (5, 0, ""))

        p2 = qg.parse_test_counts(
            "E   ModuleNotFoundError: No module named 'missing_mod'\n"
            "==== 2 failed, 1 error, 4 passed, 2 warnings in 65.20s (0:01:05) ====\n",
            ok=False,
            exit_code=1,
        )
        self.assertEqual((p2["passed_count"], p2["failed_count"], p2["error_type"]), (4, 3, "import_error"))

        p3 = qg.parse_test_counts(
            "E       assert 3 == 4\n2 failed, 3 passed in 0.08s\n",
            ok=False,
            exit_code=1,
        )
        self.assertEqual((p3["passed_count"], p3["failed_count"], p3["error_type"]), (3, 2, "assertion"))

        # Conservative parser refuses to fabricate counts from arbitrary prose
        prose = qg.parse_test_counts("pipeline processed 10 passed items in 2.5s\n", ok=True, exit_code=0)
        self.assertEqual((prose["passed_count"], prose["failed_count"]), (0, 0))

        # Error taxonomy priority & assertRaises non-false-positive
        assert_raises_tb = (
            "Traceback (most recent call last):\n"
            "  File \"test_a.py\", line 10, in test_v\n"
            "    with self.assertRaises(ValueError):\n"
            "AssertionError: ValueError not raised\n"
        )
        self.assertEqual(qg.classify_gate_error("", assert_raises_tb, ok=False, exit_code=1), "assertion")
        self.assertEqual(qg.classify_gate_error("", "SyntaxError: invalid syntax\n", ok=False, exit_code=1), "syntax")
        self.assertEqual(qg.classify_gate_error("", "TypeError: bad operand\n", ok=False, exit_code=1), "type_error")
        self.assertEqual(qg.classify_gate_error("", "ZeroDivisionError: division by zero\n", ok=False, exit_code=1), "runtime")
        self.assertEqual(qg.classify_gate_error("", "", ok=False, exit_code=1), "empty_output")


class RecoveryManagerTests(unittest.TestCase):
    def _make_engine(self, tmp_dir: str) -> Engine:
        return Engine(Path(tmp_dir) / "tasks.sqlite3")

    def test_recover_interrupted_running_and_duplicate_active_submissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            t_run_ro = eng.submit({"project": "Alpha", "kind": "review", "prompt": "审查只读模块", "context": "--- 文件: a.py ---\nx=1"})
            t_run_rw = eng.submit({"project": "Alpha", "kind": "code", "prompt": "实现写入逻辑", "write_files": ["a.py"]})
            t_dup_1 = eng.submit({"project": "Alpha", "kind": "review", "prompt": "重复提交任务", "context": "--- 文件: b.py ---\ny=2"})
            t_dup_2 = eng.submit({"project": "Alpha", "kind": "review", "prompt": "重复提交任务", "context": "--- 文件: b.py ---\ny=2"})
            # Different context_hash -> NOT a duplicate
            eng.submit({"project": "Alpha", "kind": "review", "prompt": "重复提交任务", "context": "--- 文件: b.py ---\ny=3"})
            # Running + queued duplicate pair
            t_dup_run = eng.submit({"project": "Beta", "kind": "code", "prompt": "并发重复"})
            t_dup_q = eng.submit({"project": "Beta", "kind": "code", "prompt": "并发重复"})

            with eng.connect(True) as db:
                db.execute(
                    "UPDATE tasks SET status='running' WHERE id IN (?,?,?)",
                    (t_run_ro["id"], t_run_rw["id"], t_dup_run["id"]),
                )

                # Mode "auto": read-only running -> queued (with mark); write_files running -> failed!
                report = qg.recover_workspace(db, interrupted_action="auto")

            self.assertTrue(report["ok"])
            by_id = {t["id"]: t for t in report["recovered_tasks"]}
            self.assertEqual(set(by_id.keys()), {t_run_ro["id"], t_run_rw["id"], t_dup_run["id"]})
            self.assertEqual(by_id[t_run_ro["id"]]["to_status"], "queued")
            self.assertFalse(by_id[t_run_ro["id"]]["has_side_effect_risk"])
            self.assertEqual(by_id[t_run_rw["id"]]["to_status"], "failed")
            self.assertTrue(by_id[t_run_rw["id"]]["has_side_effect_risk"])

            # Verify DB persisted explicit reasons & statuses
            with eng.connect() as db:
                ro_row = db.execute("SELECT status, reason, error FROM tasks WHERE id=?", (t_run_ro["id"],)).fetchone()
                rw_row = db.execute("SELECT status, reason, error FROM tasks WHERE id=?", (t_run_rw["id"],)).fetchone()
            self.assertEqual(ro_row["status"], "queued")
            self.assertIn("服务中断恢复", ro_row["reason"])
            self.assertEqual(rw_row["status"], "failed")
            self.assertIn("服务中断恢复", rw_row["error"])

            # Duplicate active groups caught BOTH (t_dup_1, t_dup_2) AND (t_dup_run, t_dup_q)
            dup_pairs = {tuple(d["task_ids"]) for d in report["duplicate_submissions"]}
            self.assertEqual(dup_pairs, {(t_dup_1["id"], t_dup_2["id"]), (t_dup_run["id"], t_dup_q["id"])})

    def test_recover_running_default_failed_and_explicit_queued_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Verify raw sqlite3 connection (row_factory=None) also works cleanly
            with contextlib.closing(sqlite3.connect(str(Path(tmp) / "raw.sqlite3"))) as db:
                db.execute(
                    "CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT, project TEXT, prompt TEXT, "
                    "context_hash TEXT, status TEXT, write_files TEXT, reason TEXT, error TEXT, updated TEXT)"
                )
                db.execute(
                    "INSERT INTO tasks VALUES (1, 'T1', 'P', 'do A', '', 'running', '[\"x.py\"]', '', '', '')"
                )
                db.commit()

                r_fail = qg.recover_workspace(db)
                self.assertEqual(r_fail["recovered_ids"], [1])
                self.assertEqual(r_fail["recovered_tasks"][0]["to_status"], "failed")
                row = db.execute("SELECT status, error, reason FROM tasks WHERE id=1").fetchone()
                self.assertEqual(row[0], "failed")
                self.assertIn("服务中断恢复", row[1])
                self.assertIn("服务中断恢复", row[2])

                # Test explicit queued mode marks potential side-effect risk
                db.execute("UPDATE tasks SET status='running', reason='', error='' WHERE id=1")
                db.commit()
                r_q = qg.recover_workspace(db, interrupted_action="queued")
                self.assertEqual(r_q["recovered_tasks"][0]["to_status"], "queued")
                self.assertTrue(r_q["recovered_tasks"][0]["has_side_effect_risk"])
                row2 = db.execute("SELECT status, reason FROM tasks WHERE id=1").fetchone()
                self.assertEqual(row2[0], "queued")
                self.assertIn("服务中断恢复", row2[1])
                self.assertIn("写副作用", row2[1])

    @unittest.skipUnless(shutil.which("git"), "git executable required")
    def test_orphan_worktree_detection_and_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            eng = self._make_engine(tmp)
            repo = _init_git_repo(tmp_path / "repo", {"main.py": "X = 1\n"})
            wt_root = repo / ".synapse" / "worktrees"

            t_passed = eng.submit({"project": "Wt", "kind": "code", "prompt": "p1"})
            t_failed = eng.submit({"project": "Wt", "kind": "code", "prompt": "p2"})
            t_cancel = eng.submit({"project": "Wt", "kind": "code", "prompt": "p3"})
            t_review = eng.submit({"project": "Wt", "kind": "code", "prompt": "p4"})
            t_queued = eng.submit({"project": "Wt", "kind": "code", "prompt": "p5"})

            with eng.connect(True) as db:
                db.execute("UPDATE tasks SET status='passed' WHERE id=?", (t_passed["id"],))
                db.execute("UPDATE tasks SET status='failed' WHERE id=?", (t_failed["id"],))
                db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (t_cancel["id"],))
                db.execute("UPDATE tasks SET status='review' WHERE id=?", (t_review["id"],))

            missing_id = 999
            for tid in (t_passed["id"], t_failed["id"], t_cancel["id"], t_review["id"], t_queued["id"], missing_id):
                workspace_iso.create_worktree(repo, tid, root_dir=wt_root)

            # Non-git leftover folder task-77 + unrelated folder notes/ inside worktrees dir
            plain_orphan = wt_root / "task-77"
            plain_orphan.mkdir(parents=True)
            (plain_orphan / "leftover.txt").write_text("stale", encoding="utf-8")
            unrelated_dir = wt_root / "notes"
            unrelated_dir.mkdir(parents=True)

            # Non-destructive detection first
            with eng.connect(True) as db:
                dry = qg.recover_workspace(db, wt_root, prune_orphans=False)
            orphan_map = {o["task_id"]: o["task_status"] for o in dry["orphan_worktrees"]}
            self.assertEqual(
                orphan_map,
                {
                    t_passed["id"]: "passed",
                    t_failed["id"]: "failed",
                    t_cancel["id"]: "cancelled",
                    77: "missing",
                    missing_id: "missing",
                },
            )
            self.assertEqual(dry["pruned_worktrees"], [])
            self.assertTrue((wt_root / f"task-{missing_id}").exists())

            # Now prune orphans: terminal + missing (git and non-git) removed; review, queued, notes/ preserved!
            with eng.connect(True) as db:
                pruned = qg.recover_workspace(db, wt_root, prune_orphans=True)
            self.assertTrue(pruned["ok"])
            self.assertEqual(len(pruned["pruned_worktrees"]), 5)
            for tid in (t_passed["id"], t_failed["id"], t_cancel["id"], 77, missing_id):
                self.assertFalse((wt_root / f"task-{tid}").exists())
            self.assertTrue((wt_root / f"task-{t_review['id']}").exists())
            self.assertTrue((wt_root / f"task-{t_queued['id']}").exists())
            self.assertTrue(unrelated_dir.exists())

            workspace_iso.cleanup_worktree(repo, t_review["id"], root_dir=wt_root)
            workspace_iso.cleanup_worktree(repo, t_queued["id"], root_dir=wt_root)


class InvalidationAnalyzerTests(unittest.TestCase):
    def test_transitive_dag_invalidation_and_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = Engine(Path(tmp) / "tasks.sqlite3")
            # Direct hits via read_files, write_files (Windows slash), context_files (AST & L-range),
            # plus a task that is BOTH directly affected AND depends on another directly affected task.
            t1 = eng.submit({"project": "Arch", "kind": "code", "prompt": "读模型定义", "read_files": ["src/schema.py"]})
            t2 = eng.submit({"project": "Arch", "kind": "code", "prompt": "改接口层", "write_files": [r".\src\api.py"], "depends_on": [t1["id"]]})
            t3 = eng.submit({
                "project": "Arch",
                "kind": "review",
                "prompt": "审查上下文",
                "context": "--- 文件: src/schema.py (AST:Order) ---\nclass Order:\n    pass\n\n--- 文件: src/api.py (L1-L20) ---\ndef call(): pass",
            })
            # Downstream chain: t1 -> t4 -> t5 (paused) and diamond (t4, t2) -> t6
            t4 = eng.submit({"project": "Arch", "kind": "code", "prompt": "前端依赖", "read_files": ["web/ui.js"], "depends_on": [t1["id"]]})
            t5 = eng.submit({"project": "Arch", "kind": "docs", "prompt": "文档汇总", "read_files": ["docs/api.md"], "depends_on": [t4["id"]]})
            t6 = eng.submit({"project": "Arch", "kind": "code", "prompt": "集成测试", "read_files": ["e2e.py"], "depends_on": [t4["id"], t2["id"]]})
            # Unaffected queued task
            t7 = eng.submit({"project": "Arch", "kind": "code", "prompt": "独立工具", "read_files": ["util/math.py"]})
            # Non-queued/non-paused tasks referencing changed file should be ignored
            t8 = eng.submit({"project": "Arch", "kind": "code", "prompt": "已完成任务", "read_files": ["src/schema.py"]})
            t9 = eng.submit({"project": "Arch", "kind": "code", "prompt": "运行中任务", "read_files": ["src/schema.py"]})

            with eng.connect(True) as db:
                db.execute("UPDATE tasks SET status='paused' WHERE id=?", (t5["id"],))
                db.execute("UPDATE tasks SET status='passed' WHERE id=?", (t8["id"],))
                db.execute("UPDATE tasks SET status='running' WHERE id=?", (t9["id"],))

                # Dry run first
                dry = qg.analyze_invalidation(db, [r"src\schema.py", "./src/api.py"], apply=False)
                self.assertEqual(dry["direct_ids"], sorted([t1["id"], t2["id"], t3["id"]]))
                self.assertEqual(dry["downstream_ids"], sorted([t4["id"], t5["id"], t6["id"]]))
                self.assertEqual(dry["affected_ids"], sorted([t1["id"], t2["id"], t3["id"], t4["id"], t5["id"], t6["id"]]))
                self.assertEqual(dry["unaffected_count"], 1)
                self.assertEqual(dry["applied_ids"], [])
                # Dry run did NOT mutate status
                self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (t1["id"],)).fetchone()["status"], "queued")

                # Apply invalidation
                applied = qg.analyze_invalidation(db, ["src/schema.py", "src/api.py"], apply=True)
                self.assertEqual(applied["applied_ids"], dry["affected_ids"])

                for tid in dry["affected_ids"]:
                    row = db.execute("SELECT status, reason FROM tasks WHERE id=?", (tid,)).fetchone()
                    self.assertEqual(row["status"], "paused")
                    self.assertIn("架构基线变更，需重新核对或规划", row["reason"])

                # Unaffected and terminal/running tasks remain untouched
                self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (t7["id"],)).fetchone()["status"], "queued")
                self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (t8["id"],)).fetchone()["status"], "passed")
                self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (t9["id"],)).fetchone()["status"], "running")

                # Idempotent second apply does not duplicate reason text
                qg.analyze_invalidation(db, ["src/schema.py"], apply=True)
                t1_reason = db.execute("SELECT reason FROM tasks WHERE id=?", (t1["id"],)).fetchone()["reason"]
                self.assertEqual(t1_reason.count("架构基线变更，需重新核对或规划"), 1)

    def test_invalidation_cycle_guard_and_project_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.closing(sqlite3.connect(str(Path(tmp) / "cycle.sqlite3"))) as db:
                db.execute(
                    "CREATE TABLE tasks (id INTEGER PRIMARY KEY, project TEXT, status TEXT, "
                    "read_files TEXT, write_files TEXT, context TEXT, depends_on TEXT, reason TEXT, updated TEXT)"
                )
                db.executemany(
                    "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                    [
                        (1, "P1", "queued", json.dumps(["core.py"]), "[]", "", json.dumps([2]), "", ""),
                        (2, "P1", "queued", "[]", "[]", "", json.dumps([1]), "", ""),
                        (3, "P2", "queued", json.dumps(["core.py"]), "[]", "", "[]", "", ""),
                    ],
                )
                db.commit()

                res = qg.analyze_invalidation(db, ["core.py"], project="P1", apply=True)
                self.assertEqual(res["direct_ids"], [1])
                self.assertEqual(res["downstream_ids"], [2])
                self.assertEqual(res["affected_ids"], [1, 2])
                self.assertEqual(res["unaffected_count"], 0)
                # P2 task #3 was not touched due to project filter
                self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=3").fetchone()[0], "queued")


class PreflightTestCommandTests(unittest.TestCase):
    def _create_sample_tree(self, root: Path) -> None:
        (root / "tests").mkdir(parents=True, exist_ok=True)
        (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (root / "tests" / "test_cli.py").write_text(
            "import unittest\n"
            "\n"
            "class BaseCliTest(unittest.TestCase):\n"
            "    def test_base_helper(self):\n"
            "        self.assertTrue(True)\n"
            "\n"
            "class TestCli(BaseCliTest):\n"
            "    def test_run(self):\n"
            "        self.assertEqual(1, 1)\n"
            "\n"
            "    async def test_async_flow(self):\n"
            "        self.assertTrue(True)\n"
            "\n"
            "def test_standalone():\n"
            "    assert True\n",
            encoding="utf-8",
        )
        (root / "test_no_exec.py").write_text(
            "raise RuntimeError('preflight must never execute test files')\n"
            "class TestStatic:\n"
            "    def test_ok(self):\n"
            "        pass\n",
            encoding="utf-8",
        )

    def test_unittest_file_targets_and_windows_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_tree(root)

            # Forward slash, Windows backslash, and quoted Windows Python path
            r1 = qg.preflight_test_command(root, "python -m unittest tests/test_cli.py")
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(r1["runner"], "unittest")
            self.assertEqual(r1["checked_targets"], ["tests/test_cli.py"])
            self.assertEqual(r1["errors"], [])

            r2 = qg.preflight_test_command(
                root,
                r'"C:\Python312\python.exe" -m unittest tests\test_cli.py -v',
            )
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["runner"], "unittest")
            self.assertEqual(r2["checked_targets"], [r"tests\test_cli.py"])

            # Missing .py file with close match produces suggestion
            r_miss = qg.preflight_test_command(root, "python -m unittest tests/test_clii.py")
            self.assertFalse(r_miss["ok"])
            self.assertEqual(r_miss["runner"], "unittest")
            self.assertTrue(r_miss["errors"])
            self.assertTrue(any("tests/test_cli.py" in s for s in r_miss["suggestions"]), r_miss)

    def test_unittest_dotted_targets_case_sensitivity_and_static_ast(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_tree(root)

            # Valid module, class, method, async method, inherited method, and static-only (non-executing) file
            for cmd in (
                "python -m unittest tests.test_cli",
                "python -m unittest tests.test_cli.TestCli",
                "python -m unittest tests.test_cli.TestCli.test_run",
                "python -m unittest tests.test_cli.TestCli.test_async_flow",
                "python -m unittest tests.test_cli.TestCli.test_base_helper",
                "python -m unittest test_no_exec.TestStatic.test_ok",
            ):
                res = qg.preflight_test_command(root, cmd)
                self.assertTrue(res["ok"], f"{cmd} -> {res}")
                self.assertEqual(res["runner"], "unittest")

            # Case mismatch on class name -> exact suggestion
            r_cls = qg.preflight_test_command(root, "python -m unittest tests.test_cli.TestCLI")
            self.assertFalse(r_cls["ok"])
            self.assertIn("未找到测试类 TestCLI，是否应为 TestCli？", r_cls["suggestions"])
            self.assertIn("TestCli", r_cls["summary"])

            # Close typo on method name -> exact suggestion
            r_meth = qg.preflight_test_command(root, "python -m unittest tests.test_cli.TestCli.test_runn")
            self.assertFalse(r_meth["ok"])
            self.assertTrue(any("test_run" in s for s in r_meth["suggestions"]), r_meth)

            # Module case mismatch (important on Windows) and typo inside package
            r_mod_case = qg.preflight_test_command(root, "python -m unittest tests.test_CLI.TestCli")
            self.assertFalse(r_mod_case["ok"])
            self.assertTrue(any("tests.test_cli" in s for s in r_mod_case["suggestions"]), r_mod_case)

            r_mod_typo = qg.preflight_test_command(root, "python -m unittest tests.test_clii.TestCli")
            self.assertFalse(r_mod_typo["ok"])
            self.assertTrue(any("tests.test_cli" in s for s in r_mod_typo["suggestions"]), r_mod_typo)

    def test_unittest_discover_directory_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_tree(root)

            r_ok1 = qg.preflight_test_command(root, 'python -m unittest discover -s tests -p "test_*.py" -v')
            self.assertTrue(r_ok1["ok"], r_ok1)
            self.assertEqual(r_ok1["runner"], "unittest")
            self.assertEqual(r_ok1["checked_targets"], ["discover:tests"])

            r_ok2 = qg.preflight_test_command(root, "python -m unittest discover --start-directory=tests")
            self.assertTrue(r_ok2["ok"], r_ok2)

            r_ok3 = qg.preflight_test_command(root, "python -m unittest discover tests")
            self.assertTrue(r_ok3["ok"], r_ok3)

            r_bad_close = qg.preflight_test_command(root, "python -m unittest discover -s test -p test_*.py")
            self.assertFalse(r_bad_close["ok"])
            self.assertTrue(any("tests" in s for s in r_bad_close["suggestions"]), r_bad_close)

            r_bad_none = qg.preflight_test_command(root, "python -m unittest discover -s no_such_suite")
            self.assertFalse(r_bad_none["ok"])
            self.assertTrue(any("no_such_suite" in e for e in r_bad_none["errors"]))

    def test_pytest_targets_and_parametrized_node_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_tree(root)

            for cmd in (
                "pytest -v",
                "pytest tests/test_cli.py",
                "pytest tests/test_cli.py::TestCli",
                "pytest tests/test_cli.py::TestCli::test_run",
                "pytest tests/test_cli.py::TestCli::test_run[case1-alpha]",
                "pytest tests/test_cli.py::test_standalone[0]",
                'python -m pytest -q -k "run" tests/test_cli.py::TestCli::test_run',
            ):
                res = qg.preflight_test_command(root, cmd)
                self.assertTrue(res["ok"], f"{cmd} -> {res}")
                self.assertEqual(res["runner"], "pytest")

            r_cls = qg.preflight_test_command(root, "pytest tests/test_cli.py::TestCLI::test_run")
            self.assertFalse(r_cls["ok"])
            self.assertIn("未找到测试类 TestCLI，是否应为 TestCli？", r_cls["suggestions"])

            r_fn = qg.preflight_test_command(root, "pytest tests/test_cli.py::TestCli::test_rn")
            self.assertFalse(r_fn["ok"])
            self.assertTrue(any("test_run" in s for s in r_fn["suggestions"]), r_fn)

            r_file = qg.preflight_test_command(root, "pytest tests/test_clii.py::TestCli")
            self.assertFalse(r_file["ok"])
            self.assertTrue(any("tests/test_cli.py" in s for s in r_file["suggestions"]), r_file)

    def test_non_unittest_pytest_commands_pass_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cmd in (
                [sys.executable, "-c", "print('ok')"],
                'python -c "import sys; sys.exit(0)"',
                "python custom_runner.py --all",
                ["__no_such_synapse_cmd_999__"],
            ):
                res = qg.preflight_test_command(root, cmd)
                self.assertTrue(res["ok"], f"{cmd} -> {res}")
                self.assertEqual(res["runner"], "")
                self.assertEqual(res["checked_targets"], [])
                self.assertEqual(res["errors"], [])

    def test_classify_gate_error_distinguishes_invalid_test_target(self):
        # Unittest & pytest invalid target outputs -> invalid_test_target
        self.assertEqual(
            qg.classify_gate_error(
                "",
                "AttributeError: module 'tests.test_cli' has no attribute 'TestCLI'\n",
                ok=False,
                exit_code=1,
            ),
            "invalid_test_target",
        )
        self.assertEqual(
            qg.classify_gate_error(
                "",
                "ImportError: Failed to import test module: test_missing\n",
                ok=False,
                exit_code=1,
            ),
            "invalid_test_target",
        )
        self.assertEqual(
            qg.classify_gate_error(
                "ERROR: file or directory not found: tests/test_missing.py\n",
                "",
                ok=False,
                exit_code=4,
            ),
            "invalid_test_target",
        )
        self.assertEqual(
            qg.classify_gate_error(
                "ERROR: not found: tests/test_cli.py::TestCLI\n",
                "",
                ok=False,
                exit_code=4,
            ),
            "invalid_test_target",
        )

        # Business-code AttributeError / TypeError remains type_error
        self.assertEqual(
            qg.classify_gate_error(
                "",
                "AttributeError: 'NoneType' object has no attribute 'strip'\n",
                ok=False,
                exit_code=1,
            ),
            "type_error",
        )
        self.assertEqual(
            qg.classify_gate_error(
                "",
                "TypeError: unsupported operand type(s) for +: 'int' and 'str'\n",
                ok=False,
                exit_code=1,
            ),
            "type_error",
        )

    def test_run_test_gate_preflight_fast_fail_and_bypass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_tree(root)
            bad_cmd = [sys.executable, "-m", "unittest", "tests.test_cli.TestCLI"]

            # preflight=True (default): fast fail without spawning subprocess
            with mock.patch.object(workspace_iso, "run_tests") as mocked_run:
                fast = qg.run_test_gate("L2", root, bad_cmd, timeout=30)
                mocked_run.assert_not_called()
            self.assertFalse(fast["ok"])
            self.assertEqual(fast["error_type"], "invalid_test_target")
            self.assertIsNone(fast["exit_code"])
            self.assertEqual(fast["ms"], 0)
            self.assertFalse(fast["timed_out"])
            self.assertIn("TestCli", fast["stderr"])
            self.assertIn("invalid_test_target", fast["summary"])

            # preflight=False: executes real unittest subprocess and still classifies as invalid_test_target
            real = qg.run_test_gate("L2", root, bad_cmd, timeout=30, preflight=False)
            self.assertFalse(real["ok"])
            self.assertNotEqual(real["exit_code"], 0)
            self.assertEqual(real["error_type"], "invalid_test_target")


class SyntaxWarningGateTests(unittest.TestCase):
    def test_check_python_warnings_captures_invalid_escape_sequences(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "warn_mod.py").write_text(
                'import re\nPATTERN = re.compile("\\[\\d+\\]")\n',
                encoding="utf-8",
            )
            (root / "clean_mod.py").write_text(
                'import re\nPATTERN = re.compile(r"\\[\\d+\\]")\n',
                encoding="utf-8",
            )
            (root / "broken_mod.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

            warns = qg.check_python_warnings(root, ["warn_mod.py", "clean_mod.py", "broken_mod.py", "README.md", "missing.py"])
            self.assertGreaterEqual(len(warns), 1)
            for item in warns:
                self.assertEqual(item["path"], "warn_mod.py")
                self.assertEqual(item["line"], 2)
                self.assertEqual(item["category"], "SyntaxWarning")
                self.assertIn("invalid escape sequence", item["message"])

            self.assertEqual(qg.check_python_warnings(root, ["clean_mod.py"]), [])

    def test_run_l1_gate_syntax_warning_default_warn_and_strict_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "warn_mod.py").write_text(
                'import re\nPATTERN = re.compile("\\[")\n',
                encoding="utf-8",
            )
            (root / "clean_mod.py").write_text(
                'import re\nPATTERN = re.compile(r"\\[")\n',
                encoding="utf-8",
            )

            # Default strict_warnings=False: ok=True with clear warning feedback in summary
            res_warn = qg.run_l1_gate(root, write_files=["warn_mod.py"], changed_files=["warn_mod.py"])
            self.assertTrue(res_warn["ok"], res_warn)
            self.assertEqual(res_warn["error_type"], "")
            self.assertEqual(res_warn["syntax_errors"], [])
            self.assertEqual(len(res_warn["syntax_warnings"]), 1)
            self.assertEqual(res_warn["syntax_warnings"][0]["path"], "warn_mod.py")
            self.assertEqual(res_warn["syntax_warnings"][0]["line"], 2)
            self.assertEqual(res_warn["syntax_warnings"][0]["category"], "SyntaxWarning")
            self.assertIn("SyntaxWarning", res_warn["summary"])
            self.assertIn("warn_mod.py:2", res_warn["summary"])

            # strict_warnings=True: ok=False with error_type="syntax_warning"
            res_strict = qg.run_l1_gate(
                root,
                write_files=["warn_mod.py"],
                changed_files=["warn_mod.py"],
                strict_warnings=True,
            )
            self.assertFalse(res_strict["ok"])
            self.assertEqual(res_strict["error_type"], "syntax_warning")
            self.assertEqual(len(res_strict["syntax_warnings"]), 1)
            self.assertIn("SyntaxWarning", res_strict["summary"])

            # Clean file passes strict_warnings=True with empty syntax_warnings
            res_clean = qg.run_l1_gate(
                root,
                write_files=["clean_mod.py"],
                changed_files=["clean_mod.py"],
                strict_warnings=True,
            )
            self.assertTrue(res_clean["ok"], res_clean)
            self.assertEqual(res_clean["error_type"], "")
            self.assertEqual(res_clean["syntax_warnings"], [])


if __name__ == "__main__":
    unittest.main()
