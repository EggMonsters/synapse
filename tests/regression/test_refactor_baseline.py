"""Characterization tests locking down existing Synapse behavior before refactoring."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import synapse
import synapse_core.core.engine as engine_mod
import synapse_core.providers.adapter as adapter_mod
import synapse_core.providers.config as providers
import synapse_core.scheduling.judge as judge_mod
import synapse_core.scheduling.scheduler as scheduler_mod
from synapse_core.storage.task_repository import get_task


class LegacyDatabaseMigrationCharacterizationTests(unittest.TestCase):
    def test_v1_minimal_schema_migrates_and_preserves_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.sqlite3"
            with contextlib.closing(sqlite3.connect(db_path)) as db:
                with db:
                    db.execute("CREATE TABLE configuration (id INTEGER PRIMARY KEY, data TEXT)")
                    db.execute(
                        "INSERT INTO configuration VALUES (1, ?)",
                        (json.dumps({"worker": "local", "judge": "jev", "mode": "rules", "lookahead": 4, "timeout": 5, "custom": {}}),),
                    )
                    db.execute(
                        """
                        CREATE TABLE tasks (
                            id INTEGER PRIMARY KEY, title TEXT, prompt TEXT, project TEXT,
                            kind TEXT, effort TEXT, selected TEXT DEFAULT '', model TEXT,
                            status TEXT DEFAULT 'queued', created TEXT, updated TEXT,
                            ms INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
                            output TEXT DEFAULT '', error TEXT DEFAULT '', reason TEXT DEFAULT '',
                            checks TEXT, lab INTEGER, parent INTEGER, evidence TEXT DEFAULT '',
                            scored INTEGER DEFAULT 0
                        )
                        """
                    )
                    db.execute(
                        """
                        INSERT INTO tasks (id, title, prompt, project, kind, effort, model, status, created, updated, checks, lab)
                        VALUES (1, 'old passed', 'p1', 'projA', 'code', 'low', 'm1', 'passed', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '', 0)
                        """
                    )
                    db.execute(
                        """
                        INSERT INTO tasks (id, title, prompt, project, kind, effort, model, status, created, updated, checks, lab)
                        VALUES (2, 'interrupted', 'p2', 'projA', 'fix', 'low', 'm1', 'running', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '', 0)
                        """
                    )

            eng = engine_mod.Engine(db_path)
            with eng.connect() as db:
                cols = {r["name"] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
                for expected_col in ("fencing_token", "strategy", "attempt_no", "arch_version", "temperature", "write_files"):
                    self.assertIn(expected_col, cols)
                t1 = get_task(db, 1)
                t2 = get_task(db, 2)
                self.assertEqual(t1["status"], "passed")
                self.assertEqual(t1["title"], "old passed")
                self.assertEqual(t2["status"], "failed")
                self.assertIn("服务中断", t2["error"])


class ProviderUsageAndFormattingCharacterizationTests(unittest.TestCase):
    def _provider(self, *, effort=False):
        return {
            "model": "deepseek-flash",
            "url": "http://127.0.0.1:9999/v1",
            "key": "",
            "revision": "rev1",
            "effort": effort,
            "timeout": 30,
            "context_limit": 0,
        }

    def test_deepseek_cache_hit_and_reasoning_tokens_parsed(self):
        task = {
            "id": 1,
            "kind": "review",
            "selected": "low",
            "prompt": "check module",
            "context": "",
            "checks": "",
            "lab": False,
        }
        fake_resp = {
            "choices": [{"message": {"content": "looks good"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "total_tokens": 1200,
                "prompt_cache_hit_tokens": 750,
                "completion_tokens_details": {"reasoning_tokens": 120},
            },
        }
        with patch.object(adapter_mod, "chat", return_value=fake_resp):
            out = adapter_mod.generate(task, "", self._provider())
        self.assertEqual(out["output"], "looks good")
        self.assertEqual(out["error"], "")
        self.assertEqual(out["prompt_tokens"], 1000)
        self.assertEqual(out["cached_tokens"], 750)
        self.assertEqual(out["completion_tokens"], 200)
        self.assertEqual(out["reasoning_tokens"], 120)

    def test_openai_cached_tokens_and_length_truncation_error(self):
        task = {
            "id": 2,
            "kind": "code",
            "selected": "medium",
            "prompt": "implement feature",
            "context": "",
            "checks": "",
            "lab": False,
        }
        fake_resp = {
            "choices": [{"message": {"content": "partial code"}, "finish_reason": "length"}],
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 4096,
                "total_tokens": 4596,
                "prompt_tokens_details": {"cached_tokens": 300},
            },
        }
        with patch.object(adapter_mod, "chat", return_value=fake_resp):
            out = adapter_mod.generate(task, "", self._provider(effort=True))
        self.assertEqual(out["cached_tokens"], 300)
        self.assertEqual(out["finish_reason"], "length")
        self.assertIn("token 上限", out["error"])

    def test_out_of_range_cached_tokens_clamped_to_none(self):
        task = {
            "id": 3,
            "kind": "docs",
            "selected": "low",
            "prompt": "write docs",
            "context": "",
            "checks": "",
            "lab": False,
        }
        fake_resp = {
            "choices": [{"message": {"content": "doc text"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "total_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 999},
            },
        }
        with patch.object(adapter_mod, "chat", return_value=fake_resp):
            out = adapter_mod.generate(task, "", self._provider())
        self.assertEqual(out["prompt_tokens"], 100)
        self.assertIsNone(out["cached_tokens"])


class CacheHitAndFileInvalidationCharacterizationTests(unittest.TestCase):
    def test_artifact_cache_hits_then_invalidates_when_source_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src = ws / "sample.py"
            src.write_text("def answer():\n    return 1\n", encoding="utf-8")
            (ws / ".synapse").mkdir(parents=True, exist_ok=True)
            eng = engine_mod.Engine(ws / ".synapse" / "tasks.sqlite3", base_dir=ws)
            with eng.connect(True) as db:
                providers.change(
                    db,
                    "save",
                    {"name": "mock-local", "protocol": "chat", "url": "http://127.0.0.1:9998/v1", "model": "m-local"},
                )
                pid = next(iter(providers.load(db)["custom"]))
                providers.change(db, "select", {"worker": pid, "mode": "rules", "pool_mode": "single"})

            task_payload = {
                "project": "CacheProj",
                "kind": "review",
                "prompt": "Review sample.py return value",
                "context": "--- 文件: sample.py ---\ndef answer():\n    return 1",
                "read_files": ["sample.py"],
            }
            calls = []

            def fake_gen(task, parent_feedback, provider):
                calls.append(task["id"])
                return dict(output=f"review #{len(calls)}", tokens=50, ms=5, error="", finish_reason="stop")

            with patch.object(eng, "_generate", side_effect=fake_gen):
                t1 = eng.submit(task_payload)
                eng.execute(eng.claim())
                eng.action(t1["id"], "approve", {"evidence": "verified"})
                self.assertEqual(len(calls), 1)

                # Identical task before file modification hits artifact cache
                t2 = eng.submit(task_payload)
                eng.execute(eng.claim())
                with eng.connect() as db:
                    t2_after = get_task(db, t2["id"])
                self.assertTrue(t2_after["cache_hit"])
                self.assertEqual(t2_after["output"], "review #1")
                self.assertEqual(len(calls), 1)

                # Modify source file on disk -> cache must invalidate and invoke model again
                src.write_text("def answer():\n    return 2\n", encoding="utf-8")
                t3 = eng.submit(task_payload)
                eng.execute(eng.claim())
                with eng.connect() as db:
                    t3_after = get_task(db, t3["id"])
                self.assertFalse(t3_after["cache_hit"])
                self.assertEqual(t3_after["output"], "review #2")
                self.assertEqual(len(calls), 2)


class ConcurrencyAndDagConflictCharacterizationTests(unittest.TestCase):
    def test_write_file_conflict_and_dag_dependency_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = engine_mod.Engine(Path(tmp) / "tasks.sqlite3")
            with eng.connect(True) as db:
                providers.change(
                    db,
                    "save",
                    {
                        "name": "pool-local",
                        "protocol": "chat",
                        "url": "http://127.0.0.1:9997/v1",
                        "model": "m-pool",
                        "concurrency": 4,
                    },
                )
                pid = next(iter(providers.load(db)["custom"]))
                providers.change(db, "select", {"worker": pid, "mode": "rules", "pool_mode": "pool"})

            t1 = eng.submit({"prompt": "edit alpha", "kind": "code", "write_files": ["a.py"]})
            t2 = eng.submit({"prompt": "also edit alpha", "kind": "code", "write_files": ["a.py"]})
            t3 = eng.submit({"prompt": "read alpha", "kind": "review", "read_files": ["a.py"]})
            t4 = eng.submit({"prompt": "depends on t1", "kind": "code", "write_files": ["b.py"], "depends_on": [t1["id"]]})
            t5 = eng.submit({"prompt": "independent edit c", "kind": "code", "write_files": ["c.py"]})

            c1 = eng.claim()
            self.assertEqual(c1["id"], t1["id"])
            # While t1 is running with write_files=['a.py'], t2/t3 conflict and t4 awaits t1 passed; t5 is claimable!
            c2 = eng.claim()
            self.assertEqual(c2["id"], t5["id"])
            self.assertIsNone(eng.claim())

            # Mark t1 passed -> t2 and t4 become claimable
            with eng.connect(True) as db:
                db.execute("UPDATE tasks SET status='passed' WHERE id=?", (t1["id"],))
            eng._release_task_slot(c1)
            eng._release_task_slot(c2)

            c3 = eng.claim()
            self.assertEqual(c3["id"], t2["id"])
            c4 = eng.claim()
            self.assertEqual(c4["id"], t4["id"])
            self.assertNotIn(t3["id"], (c3["id"], c4["id"]))
            eng._release_task_slot(c3)
            eng._release_task_slot(c4)


class SchedulerCircuitBreakerCharacterizationTests(unittest.TestCase):
    def test_three_judge_failures_open_circuit_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = engine_mod.Engine(Path(tmp) / "tasks.sqlite3")
            sched = scheduler_mod.Scheduler(eng)
            judge = {"name": "MockJev", "protocol": "jev", "url": "http://127.0.0.1:9996", "key": "", "revision": "j-rev-1"}
            task = {"id": 10, "prompt": "修复解析器报错", "deadline": 2, "mode": "sync", "kind": "auto"}

            with patch.object(judge_mod, "decision", side_effect=RuntimeError("boom")):
                for _ in range(3):
                    kind, reason = sched.ask(task, judge)
                    self.assertEqual(kind, "")
                    self.assertEqual(reason, "决策接口异常")

            # 4th call must immediately short-circuit without calling models.decision
            with patch.object(judge_mod, "decision", side_effect=AssertionError("should be circuit-broken")):
                kind, reason = sched.ask(task, judge)
            self.assertEqual(kind, "")
            self.assertEqual(reason, "决策暂时熔断")


class WebHttpServerCharacterizationTests(unittest.TestCase):
    def test_loopback_http_state_etag_and_same_origin_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = engine_mod.Engine(Path(tmp) / "tasks.sqlite3")
            server = synapse.LocalServer(("127.0.0.1", 0), synapse.Handler)
            server.engine = eng
            port = server.server_port
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                opener = build_opener(ProxyHandler({}))
                base = f"http://127.0.0.1:{port}"

                # 1. GET /api/state returns JSON + ETag
                with opener.open(Request(base + "/api/state"), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    etag = resp.headers.get("ETag")
                    self.assertTrue(etag)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("tasks", body)
                    self.assertIn("workers", body)

                # 2. Conditional GET with matching ETag returns 304
                req_304 = Request(base + "/api/state", headers={"If-None-Match": etag})
                with self.assertRaises(HTTPError) as ctx:
                    opener.open(req_304, timeout=5)
                self.assertEqual(ctx.exception.code, 304)

                # 3. Cross-origin request is rejected with 403
                req_bad_origin = Request(base + "/api/state", headers={"Origin": "https://evil.example"})
                with self.assertRaises(HTTPError) as ctx_403:
                    opener.open(req_bad_origin, timeout=5)
                self.assertEqual(ctx_403.exception.code, 403)

                # 4. POST /api/tasks + GET /api/tasks/<id>
                post_req = Request(
                    base + "/api/tasks",
                    data=json.dumps({"prompt": "verify endpoint", "kind": "docs"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(post_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 201)
                    created = json.loads(resp.read().decode("utf-8"))
                with opener.open(Request(f"{base}/api/tasks/{created['id']}"), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    fetched = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(fetched["id"], created["id"])
                self.assertEqual(fetched["prompt"], "verify endpoint")
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
