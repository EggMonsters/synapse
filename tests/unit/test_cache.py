"""Unit tests for layered prompt ordering, decision similarity cache, artifact cache, and cache-aware scheduling."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import synapse_core.cache as cache_manager
import synapse_core.context.prompt_builder as prompt_builder
from synapse_core.core.engine import Engine


class CacheManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")

    def test_layered_prompt_orders_stable_before_dynamic_and_sorts_files(self):
        ctx_unsorted = (
            "--- 文件: z_util.py ---\ndef z(): return 1\n\n"
            "--- 文件: a_core.py ---\ndef a(): return 2"
        )
        ctx_sorted = (
            "--- 文件: a_core.py ---\ndef a(): return 2\n\n"
            "--- 文件: z_util.py ---\ndef z(): return 1"
        )
        self.assertEqual(cache_manager.context_hash(ctx_unsorted), cache_manager.context_hash(ctx_sorted))

        task_a = {
            "lab": False, "kind": "code", "prompt": "实现账户余额查询",
            "checks": "get_balance", "context": ctx_unsorted,
        }
        task_b = {
            "lab": False, "kind": "review", "prompt": "审查账户并发扣款",
            "checks": "", "context": ctx_sorted,
        }
        msgs_a = prompt_builder.compose_messages(
            task_a, prompt_builder.GUIDES, memory="历史参考：账户模块规范", parent_feedback="上次失败：缺少边界处理"
        )
        msgs_b = prompt_builder.compose_messages(
            task_b, prompt_builder.GUIDES, memory="历史参考：账户模块规范", parent_feedback=""
        )

        # Identical system prefix (global rules + deterministically sorted shared files) across different task kinds!
        self.assertEqual(msgs_a[0], msgs_b[0])
        sys_a = msgs_a[0]["content"]
        self.assertLess(sys_a.index("--- 文件: a_core.py ---"), sys_a.index("--- 文件: z_util.py ---"))
        self.assertNotIn("历史参考", sys_a)

        user_a = msgs_a[1]["content"]
        # Dynamic user layers ordered from stable -> most dynamic
        self.assertLess(user_a.index("任务类型要求（code）"), user_a.index("历史参考：账户模块规范"))
        self.assertLess(user_a.index("历史参考：账户模块规范"), user_a.index("本次任务："))
        self.assertLess(user_a.index("本次任务："), user_a.index("上游结果与验收反馈"))

    def test_similarity_decision_cache_respects_risk_guard(self):
        import synapse_core.providers.config as providers
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"mode": "async"})
        t1 = self.engine.submit({
            "project": "Billing",
            "title": "编写账户模块单元测试",
            "prompt": "为账户模块的余额扣减方法编写单元测试覆盖空值与负数输入",
            "kind": "code",
            "effort": "low",
        })
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="ok", tokens=12, ms=20, error="")):
            self.engine.execute(self.engine.claim())
        self.engine.action(t1["id"], "approve", {"evidence": "unit tests passed"})

        # Similar low-risk task in same project should hit similarity cache without calling models.decision
        t2 = self.engine.submit({
            "project": "Billing",
            "title": "补充账户模块单元测试",
            "prompt": "为账户模块的余额扣减方法补充单元测试覆盖零值与负数输入",
            "kind": "auto",
            "effort": "low",
        })
        with patch("synapse_core.scheduling.judge.decision", side_effect=AssertionError("should hit similarity cache")):
            kind, reason = self.engine.scheduler.prepare(t2)
        self.assertEqual(kind, "code")
        self.assertTrue(reason.startswith(f"相似任务决策缓存 #{t1['id']}"))

        # Different action intent on the same module must NOT cross-hit cached decision
        t4 = self.engine.submit({
            "project": "Billing",
            "title": "审查账户模块单元测试",
            "prompt": "审查账户模块的余额扣减方法单元测试覆盖空值与负数输入是否存在漏洞",
            "kind": "auto",
            "effort": "low",
        })
        with patch("synapse_core.scheduling.judge.decision", return_value=("review", 0.94, 18)) as mock_rev:
            kind, reason = self.engine.scheduler.prepare(t4)
        self.assertEqual(kind, "review")
        self.assertEqual(mock_rev.call_count, 1)

        # High-risk architecture/refactor task must NOT reuse ANY cached similarity decision (even another high-risk task!)
        t3 = self.engine.submit({
            "project": "Billing",
            "title": "重构账户模块核心架构",
            "prompt": "跨模块重构账户模块的余额扣减架构并迁移数据库事务安全逻辑",
            "kind": "plan",
            "effort": "low",
            "priority": 5,
        })
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="arch plan", tokens=12, ms=20, error="")):
            claimed = self.engine.claim()
            self.assertEqual(claimed["id"], t3["id"])
            self.engine.execute(claimed)
        self.engine.action(t3["id"], "approve", {"evidence": "arch plan reviewed"})

        t3_sim = self.engine.submit({
            "project": "Billing",
            "title": "重构账户模块安全架构",
            "prompt": "跨模块重构账户模块的余额扣减架构并迁移数据库事务安全方案",
            "kind": "auto",
            "effort": "low",
        })
        with patch("synapse_core.scheduling.judge.decision", return_value=("plan", 0.92, 20)) as mock_dec:
            kind, reason = self.engine.scheduler.prepare(t3_sim)
        self.assertEqual(kind, "plan")
        self.assertEqual(mock_dec.call_count, 1)

    def test_engineering_artifact_cache_reuses_and_invalidates_on_file_change(self):
        ctx_v1 = "--- 文件: api.py ---\ndef fetch_user(uid): return {'id': uid}"
        ctx_v2 = "--- 文件: api.py ---\ndef fetch_user(uid): return {'id': uid, 'role': 'admin'}"

        t1 = self.engine.submit({
            "project": "Portal",
            "kind": "docs",
            "effort": "low",
            "prompt": "提取 api.py 的接口摘要",
            "context": ctx_v1,
        })
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="fetch_user(uid) -> dict", tokens=50, ms=300, error="")):
            self.engine.execute(self.engine.claim())
        self.engine.action(t1["id"], "approve", {"evidence": "verified docs"})

        # Unchanged file + same read-only docs prompt hits artifact cache without calling model
        t2 = self.engine.submit({
            "project": "Portal",
            "kind": "docs",
            "effort": "low",
            "prompt": "提取 api.py 的接口摘要",
            "context": ctx_v1,
        })
        with patch("synapse_core.providers.adapter.generate", side_effect=AssertionError("artifact cache should bypass model")):
            self.engine.execute(self.engine.claim())
        st = self.engine.state()
        t2_after = next(t for t in st["tasks"] if t["id"] == t2["id"])
        self.assertEqual(t2_after["status"], "review")
        self.assertEqual(t2_after["output"], "fetch_user(uid) -> dict")
        self.assertEqual(t2_after["ms"], 0)
        self.assertTrue(t2_after["cache_hit"])
        self.assertIn(f"工程结果缓存 #{t1['id']}", t2_after["reason"])
        self.assertEqual(st["scheduler"]["artifact_hits"], 1)

        # Approving a cached replay does not pollute model latency profile (avg_ms stays 300, total stays 1)
        self.engine.action(t2["id"], "approve", {"evidence": "cached output still accurate"})
        prof = self.engine.state()["profiles"][0]
        self.assertEqual(prof["total"], 1)
        self.assertEqual(prof["avg_ms"], 300)

        # Modified file invalidates artifact cache -> calls model again
        t3 = self.engine.submit({
            "project": "Portal",
            "kind": "docs",
            "effort": "low",
            "prompt": "提取 api.py 的接口摘要",
            "context": ctx_v2,
        })
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="updated docs", tokens=60, ms=320, error="")) as gen:
            self.engine.execute(self.engine.claim())
        self.assertEqual(gen.call_count, 1)
        t3_after = next(t for t in self.engine.state()["tasks"] if t["id"] == t3["id"])
        self.assertEqual(t3_after["output"], "updated docs")
        self.assertFalse(t3_after["cache_hit"])

        # Rejecting a task with the same artifact key immediately invalidates artifact_cache!
        t5 = self.engine.submit({
            "project": "Portal",
            "kind": "docs",
            "effort": "low",
            "prompt": "提取 api.py 的接口摘要",
            "context": ctx_v1,
        })
        with patch("synapse_core.providers.adapter.generate", side_effect=AssertionError("should still hit before reject")):
            self.engine.execute(self.engine.claim())
        self.engine.action(t5["id"], "reject", {"evidence": "cached docs missing error field"})

        t6 = self.engine.submit({
            "project": "Portal",
            "kind": "docs",
            "effort": "low",
            "prompt": "提取 api.py 的接口摘要",
            "context": ctx_v1,
        })
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="regenerated docs", tokens=52, ms=270, error="")) as gen:
            self.engine.execute(self.engine.claim())
        self.assertEqual(gen.call_count, 1)
        t6_after = next(t for t in self.engine.state()["tasks"] if t["id"] == t6["id"])
        self.assertEqual(t6_after["output"], "regenerated docs")
        self.assertFalse(t6_after["cache_hit"])

        # Explicit no_cache bypasses artifact cache even on unchanged file
        t4 = self.engine.submit({
            "project": "Portal",
            "kind": "docs",
            "effort": "low",
            "prompt": "提取 api.py 的接口摘要",
            "context": ctx_v1,
            "no_cache": True,
        })
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="fresh docs", tokens=55, ms=280, error="")) as gen:
            self.engine.execute(self.engine.claim())
        self.assertEqual(gen.call_count, 1)

    def test_cache_aware_scheduling_groups_same_module_and_prevents_starvation(self):
        ctx_acct = "--- 文件: account.py ---\nclass Account: pass"
        ctx_mkt = "--- 文件: market.py ---\nclass Market: pass"

        # Submit interleaved: A(acct), C(mkt), B(acct), D(mkt)
        ta = self.engine.submit({"project": "Trade", "kind": "code", "prompt": "账户开发", "context": ctx_acct})
        tc = self.engine.submit({"project": "Trade", "kind": "code", "prompt": "市场开发", "context": ctx_mkt})
        tb = self.engine.submit({"project": "Trade", "kind": "code", "prompt": "账户测试", "context": ctx_acct})
        td = self.engine.submit({"project": "Trade", "kind": "code", "prompt": "市场测试", "context": ctx_mkt})

        order = []
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="ok", tokens=10, ms=10, error="")):
            for _ in range(4):
                claimed = self.engine.claim()
                order.append(claimed["id"])
                self.engine.execute(claimed)

        # Should execute A -> B (account grouped) -> C -> D (market grouped)!
        self.assertEqual(order, [ta["id"], tb["id"], tc["id"], td["id"]])
        self.assertEqual(self.engine.state()["scheduler"]["cache_reorders"], 1)

        # Priority strictly overrides cache affinity
        t_low = self.engine.submit({"project": "Trade", "kind": "code", "prompt": "市场低优", "context": ctx_mkt, "priority": 0})
        t_hi = self.engine.submit({"project": "Trade", "kind": "code", "prompt": "紧急修复", "context": ctx_acct, "priority": 2})
        self.assertEqual(self.engine.claim()["id"], t_hi["id"])
        self.assertEqual(self.engine.claim()["id"], t_low["id"])

        # Starvation guard: oldest task can only be skipped up to 3 times
        self.engine.last_affinity = cache_manager.task_affinity(ta)
        oldest = self.engine.submit({"project": "Trade", "kind": "code", "prompt": "市场排队", "context": ctx_mkt})
        same_mod = [
            self.engine.submit({"project": "Trade", "kind": "code", "prompt": f"账户任务 {i}", "context": ctx_acct})
            for i in range(4)
        ]
        claimed_ids = []
        with patch("synapse_core.providers.adapter.generate", return_value=dict(output="ok", tokens=10, ms=10, error="")):
            for _ in range(5):
                c = self.engine.claim()
                claimed_ids.append(c["id"])
                self.engine.execute(c)
        # First 3 account tasks skip oldest, then starvation guard forces oldest to run 4th!
        self.assertEqual(claimed_ids[:4], [same_mod[0]["id"], same_mod[1]["id"], same_mod[2]["id"], oldest["id"]])

    def test_artifact_cache_legacy_schema_migration_adds_fingerprint_columns(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        # Simulate legacy artifact_cache table without file_hashes / code_fingerprint
        db.execute("""
            CREATE TABLE artifact_cache (
                key TEXT PRIMARY KEY,
                task_id INTEGER,
                project TEXT,
                kind TEXT,
                model TEXT,
                revision TEXT,
                context_hash TEXT,
                output TEXT,
                created TEXT,
                hits INTEGER DEFAULT 0
            )
        """)
        cache_manager.init(db)
        cache_manager.init(db)  # idempotent
        cols = {row[1] for row in db.execute("PRAGMA table_info(artifact_cache)").fetchall()}
        self.assertIn("file_hashes", cols)
        self.assertIn("code_fingerprint", cols)

    def test_artifact_cache_file_hash_validation_eviction_and_verify(self):
        import json
        import sqlite3

        work_dir = Path(self.temp.name) / "repo"
        (work_dir / "src").mkdir(parents=True)
        mod_a = work_dir / "src" / "a.py"
        mod_b = work_dir / "src" / "b.py"
        mod_a.write_text("def alpha():\n    return 1\n", encoding="utf-8")
        mod_b.write_text("def beta():\n    return 2\n", encoding="utf-8")

        # compute_files_fingerprint hashes existing files and skips missing paths cleanly
        hashes, fp = cache_manager.compute_files_fingerprint(
            ["./src\\a.py", "src/b.py (L1-L2)", "src/nonexistent.py"],
            base_dir=work_dir,
        )
        self.assertEqual(set(hashes.keys()), {"src/a.py", "src/b.py"})
        self.assertEqual(len(hashes["src/a.py"]), 16)
        self.assertEqual(len(fp), 24)

        empty_hashes, empty_fp = cache_manager.compute_files_fingerprint(["does_not_exist.py"], base_dir=work_dir)
        self.assertEqual(empty_hashes, {})
        self.assertEqual(empty_fp, "")

        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        cache_manager.init(db)

        task_a = {
            "id": 1,
            "project": "VerifyProj",
            "kind": "docs",
            "prompt": "总结 a.py 接口",
            "checks": "",
            "context": "--- 文件: src/a.py ---\ndef alpha(): return 1",
            "context_hash": "hash_a",
            "read_files": ["src/a.py"],
            "model": "neutrino-2",
            "revision": "local",
            "output": "alpha() -> 1",
        }
        task_b = {
            "id": 2,
            "project": "VerifyProj",
            "kind": "review",
            "prompt": "审查 b.py 实现",
            "checks": "",
            "context": "--- 文件: src/b.py ---\ndef beta(): return 2",
            "context_hash": "hash_b",
            "read_files": ["src/b.py"],
            "model": "neutrino-2",
            "revision": "local",
            "output": "beta looks fine",
        }
        key_a = cache_manager.store_artifact(db, task_a, base_dir=work_dir)
        key_b = cache_manager.store_artifact(db, task_b, base_dir=work_dir)
        self.assertTrue(key_a)
        self.assertTrue(key_b)

        row_a = db.execute("SELECT file_hashes, code_fingerprint FROM artifact_cache WHERE key=?", (key_a,)).fetchone()
        self.assertEqual(json.loads(row_a["file_hashes"]), {"src/a.py": hashes["src/a.py"]})
        self.assertTrue(row_a["code_fingerprint"])

        # Unchanged disk files -> valid & lookup hits
        report_ok = cache_manager.verify_artifact_cache(db, base_dir=work_dir)
        self.assertEqual(report_ok, {"total": 2, "valid": 2, "stale": 0, "stale_keys": []})
        hit = cache_manager.lookup_artifact(db, task_a, base_dir=work_dir)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["output"], "alpha() -> 1")

        # Modify src/a.py on disk -> verify_artifact_cache flags stale (read-only), lookup evicts immediately
        mod_a.write_text("def alpha():\n    return 999\n", encoding="utf-8")
        report_mod = cache_manager.verify_artifact_cache(db, base_dir=work_dir)
        self.assertEqual(report_mod["total"], 2)
        self.assertEqual(report_mod["valid"], 1)
        self.assertEqual(report_mod["stale"], 1)
        self.assertEqual(report_mod["stale_keys"], [key_a])

        self.assertIsNone(cache_manager.lookup_artifact(db, task_a, base_dir=work_dir))
        self.assertIsNone(db.execute("SELECT 1 FROM artifact_cache WHERE key=?", (key_a,)).fetchone())

        # Delete src/b.py from disk -> verify reports stale, lookup immediately deletes and returns None
        mod_b.unlink()
        report_del = cache_manager.verify_artifact_cache(db, base_dir=work_dir)
        self.assertEqual(report_del, {"total": 1, "valid": 0, "stale": 1, "stale_keys": [key_b]})
        self.assertIsNone(cache_manager.lookup_artifact(db, task_b, base_dir=work_dir))
        self.assertEqual(db.execute("SELECT count(*) FROM artifact_cache").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
