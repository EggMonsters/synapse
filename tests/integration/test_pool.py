"""Integration tests for heterogeneous Worker Pool, task contracts, context assembly, and Git Worktree isolation."""

import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import synapse_core.context as context_assembler
import synapse_core.execution.worktree as workspace_iso
import synapse_core.providers.config as providers
from synapse_core.core.engine import Engine


class WorkerPoolAndContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Restoring os.environ in place drops empty Git config values on Windows.
        env_patch = patch.object(os, "environ", {
            **os.environ,
            "SYNAPSE_MODEL_URL": "http://127.0.0.1:19000/v1",
            "SYNAPSE_MODEL": "local-fixture",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")
        self.addCleanup(self._stop_engine)
        self._patch("synapse_core.providers.discovery.discover", side_effect=lambda p: dict(
            id=p["model"], url=p["url"], online=True,
            context=int(p.get("context_limit") or 16384),
            error="", revision=p["revision"], effort=p["effort"],
        ))
        self._patch("synapse_core.providers.discovery.judge_online", return_value=False)

    def _patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def _stop_engine(self):
        self.engine.stopping.set()
        self.engine.wake.set()
        self.engine.scheduler.event.set()
        self.engine.refresh.set()
        self.engine.join_inflight(timeout=5)
        for thread in (self.engine.worker, self.engine.scheduler.worker, self.engine.monitor_thread):
            if isinstance(thread, threading.Thread) and thread.is_alive():
                thread.join(timeout=5)

    def _add_remote_worker(self, name="Remote Cloud", url="http://127.0.0.1:19001/v1",
                           model="remote-model", concurrency=2, daily_budget=0, context_limit=65536):
        with self.engine.connect(True) as db:
            before = set(providers.load(db)["custom"])
            providers.change(db, "save", {
                "name": name, "protocol": "chat", "url": url, "model": model,
                "effort": False, "concurrency": concurrency, "timeout": 120,
                "daily_budget": daily_budget, "context_limit": context_limit,
            })
            after = set(providers.load(db)["custom"])
            return next(iter(after - before))

    def test_heterogeneous_parallel_execution_and_write_conflict_lock(self):
        remote_id = self._add_remote_worker(concurrency=2)
        with self.engine.connect(True) as db:
            providers.change(db, "select", {
                "pool_mode": "pool",
                "mode": "rules",
                "worker_limits": {"local": {"enabled": True, "concurrency": 1, "context_limit": 16384}},
            })

        # T1 (writes account.py) and T2 (writes market.py) are independent -> MUST run in parallel!
        # T3 (writes account.py) conflicts with T1 -> MUST NOT overlap with T1!
        t1 = self.engine.submit({"project": "App", "kind": "code", "prompt": "开发账户", "write_files": ["account.py"]})
        t2 = self.engine.submit({"project": "App", "kind": "code", "prompt": "开发市场", "write_files": ["market.py"]})
        t3 = self.engine.submit({"project": "App", "kind": "code", "prompt": "测试账户", "write_files": ["account.py"]})

        both_running = threading.Event()
        release = threading.Event()
        all_done = threading.Event()
        self.addCleanup(release.set)

        active = set()
        overlap_conflict = []
        used_workers = set()
        completed = set()
        lock = threading.Lock()

        def fake_generate(task, context, provider):
            tid = task["id"]
            with lock:
                if tid == t3["id"] and t1["id"] in active:
                    overlap_conflict.append((t1["id"], t3["id"]))
                active.add(tid)
                used_workers.add(task["worker"])
                if {t1["id"], t2["id"]}.issubset(active):
                    both_running.set()
            if tid in (t1["id"], t2["id"]):
                self.assertTrue(release.wait(timeout=5))
            with lock:
                active.discard(tid)
                completed.add(tid)
                if len(completed) == 3:
                    all_done.set()
            return dict(output=f"done-{tid}", tokens=50, ms=20, error="")

        self._patch("synapse_core.providers.adapter.generate", side_effect=fake_generate)
        self.engine.start()

        # Prove T1 & T2 actually execute concurrently on different workers!
        self.assertTrue(both_running.wait(timeout=5), "T1 and T2 should run concurrently across heterogeneous pool")
        release.set()
        self.assertTrue(all_done.wait(timeout=5))
        self.assertEqual(overlap_conflict, [], "T3 must never overlap with T1 on account.py")
        self.assertEqual(used_workers, {"local", remote_id})

    def test_dependency_dag_and_fault_isolation_and_daily_budget(self):
        remote_id = self._add_remote_worker(name="Healthy Worker", concurrency=2, daily_budget=100)
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"pool_mode": "pool", "mode": "rules"})

        # Simulate local worker crashing 3 times -> local enters cooldown, remote worker is unaffected!
        def fail_local_succeed_remote(task, context, provider):
            if task["worker"] == "local":
                raise RuntimeError("local GPU OOM")
            return dict(output="ok", tokens=60, ms=10, error="")

        self._patch("synapse_core.providers.adapter.generate", side_effect=fail_local_succeed_remote)

        # Pin 3 tasks to local to trigger local-only cooldown
        for i in range(3):
            t = self.engine.submit({"project": "Iso", "kind": "code", "prompt": f"fail {i}", "preferred_worker": "local"})
            self.engine._execute_and_release(self.engine.claim())

        st = self.engine.state()
        local_w = next(w for w in st["workers"] if w["id"] == "local")
        remote_w = next(w for w in st["workers"] if w["id"] == remote_id)
        self.assertGreater(local_w["cooldown"], 0)
        self.assertEqual(remote_w["cooldown"], 0)

        # Now submit DAG: A -> B; local is in cooldown so A MUST automatically route to remote_id!
        ta = self.engine.submit({"project": "Iso", "kind": "code", "prompt": "step A"})
        tb = self.engine.submit({"project": "Iso", "kind": "code", "prompt": "step B", "depends_on": [ta["id"]]})

        c1 = self.engine.claim()
        self.assertEqual(c1["id"], ta["id"])
        self.assertEqual(c1["worker"], remote_id)
        # B cannot be claimed while A is not passed
        self.assertIsNone(self.engine.claim())
        self.engine.execute(c1)
        # B still blocked while A is in review (not passed)
        self.assertIsNone(self.engine.claim())
        self.engine.action(ta["id"], "approve", {"evidence": "A verified"})

        # Now A consumed 60 tokens of remote_id's 100-token daily budget -> B can still run (60 < 100)
        c2 = self.engine.claim()
        self.assertEqual(c2["id"], tb["id"])
        self.assertEqual(c2["worker"], remote_id)
        self.engine.execute(c2)

        # Now remote_id used 120 >= 100 daily budget AND local is in cooldown -> C cannot be dispatched!
        self.engine.submit({"project": "Iso", "kind": "code", "prompt": "step C over budget"})
        self.assertIsNone(self.engine.claim())

    def test_context_window_routing_and_dynamic_budget_fitting(self):
        big_id = self._add_remote_worker(name="LargeCtx", context_limit=65536)
        with self.engine.connect(True) as db:
            providers.change(db, "select", {
                "pool_mode": "pool",
                "mode": "rules",
                "worker_limits": {"local": {"enabled": True, "concurrency": 1, "context_limit": 2048}},
            })

        # Huge task (~3000 tokens) exceeds local's 2048 window -> pool router prefers LargeCtx!
        big_ctx = "--- 文件: big.py ---\n" + ("def fn():\n    return 1234567890\n" * 400)
        t = self.engine.submit({"project": "Ctx", "kind": "review", "prompt": "审查大文件", "context": big_ctx})
        claimed = self.engine.claim()
        self.assertEqual(claimed["worker"], big_id)
        self.engine._release_task_slot(claimed)

        # Dynamic budget fitting for short-context local model
        msgs = [
            {"role": "system", "content": "系统规范\n" + ("x = 1\n" * 300)},
            {"role": "user", "content": "任务指令\n" + ("请详细分析这段代码逻辑。\n" * 200)},
        ]
        adj_msgs, adj_cap, note = context_assembler.fit_to_context_window(msgs, cap=4096, context_window=2048)
        self.assertLessEqual(adj_cap, 512)
        self.assertLessEqual(context_assembler.estimate_messages_tokens(adj_msgs) + adj_cap, 2048)
        self.assertTrue(note)

    def test_precise_ast_context_assembly_and_sha256_cache(self):
        context_assembler.clear_parse_cache()
        src = Path(self.temp.name) / "sample_mod.py"
        src.write_text(
            "import os\n\n"
            "def untouched_helper():\n" + ("    x = 1\n" * 40) + "    return x\n\n"
            "def target_calc(a, b):\n    return a + b\n",
            encoding="utf-8",
        )
        ctx1, meta1 = context_assembler.assemble_files([str(src)], target_functions=["target_calc"], base_dir=self.temp.name)
        self.assertTrue(meta1["extracted"])
        self.assertEqual((meta1["cache_hits"], meta1["cache_misses"]), (0, 1))
        self.assertIn("def target_calc(a, b):", ctx1)
        self.assertIn("def untouched_helper():", ctx1)  # kept in interface skeleton
        self.assertLess(len(ctx1), len(src.read_text(encoding="utf-8")))  # significantly smaller!

        # Second call on unchanged file hits SHA-256 parse cache
        ctx2, meta2 = context_assembler.assemble_files([str(src)], target_functions=["target_calc"], base_dir=self.temp.name)
        self.assertEqual(ctx1, ctx2)
        self.assertEqual((meta2["cache_hits"], meta2["cache_misses"]), (1, 0))

        # Editing file invalidates parse cache immediately
        src.write_text(src.read_text(encoding="utf-8").replace("a + b", "a * b"), encoding="utf-8")
        ctx3, meta3 = context_assembler.assemble_files([str(src)], target_functions=["target_calc"], base_dir=self.temp.name)
        self.assertEqual((meta3["cache_hits"], meta3["cache_misses"]), (0, 1))
        self.assertIn("return a * b", ctx3)


@unittest.skipUnless(shutil.which("git"), "git executable required")
class GitWorktreeIsolationTests(unittest.TestCase):
    def _git(self, cwd, *args):
        res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
        return res.stdout.strip()

    def test_worktree_contract_test_merge_and_conflict_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")
            self._git(repo, "config", "user.name", "Test")
            self._git(repo, "config", "user.email", "test@local")
            (repo / "a.py").write_text("VAL = 1\n", encoding="utf-8")
            (repo / "b.py").write_text("VAL = 2\n", encoding="utf-8")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-m", "init")

            wt1 = workspace_iso.create_worktree(repo, 101)
            wt2 = workspace_iso.create_worktree(repo, 102)
            p1, p2 = Path(wt1["path"]), Path(wt2["path"])

            # Task 101 edits a.py within its contract and passes test
            (p1 / "a.py").write_text("VAL = 10\n", encoding="utf-8")
            chk1 = workspace_iso.check_write_contract(p1, ["a.py"])
            self.assertTrue(chk1["ok"])
            tst = workspace_iso.run_tests(p1, ["python", "-c", "import a; assert a.VAL == 10"])
            self.assertTrue(tst["ok"])

            # Task 102 touches a.py outside its declared write_files=['b.py'] -> contract violation detected!
            (p2 / "a.py").write_text("VAL = 999\n", encoding="utf-8")
            chk2 = workspace_iso.check_write_contract(p2, ["b.py"])
            self.assertFalse(chk2["ok"])
            self.assertEqual(chk2["violations"], ["a.py"])

            # Merge 101 cleanly into main
            merged = workspace_iso.merge_worktree(repo, 101)
            self.assertTrue(merged["ok"])
            self.assertEqual((repo / "a.py").read_text(encoding="utf-8").strip(), "VAL = 10")

            # Merging conflicting 102 MUST fail safely and roll back main without corrupting a.py!
            with self.assertRaises(RuntimeError):
                workspace_iso.merge_worktree(repo, 102)
            self.assertEqual((repo / "a.py").read_text(encoding="utf-8").strip(), "VAL = 10")

            workspace_iso.cleanup_worktree(repo, 101)
            workspace_iso.cleanup_worktree(repo, 102)
            self.assertFalse(p1.exists())
            self.assertFalse(p2.exists())


if __name__ == "__main__":
    unittest.main()
