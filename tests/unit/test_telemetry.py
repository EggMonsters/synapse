"""Comprehensive deterministic unit tests for telemetry.py."""

import csv
import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import synapse_core.telemetry.telemetry_core as telemetry


def _iso_ago(days=0, seconds=0):
    dt = datetime.now(timezone.utc) - timedelta(days=days, seconds=seconds)
    return dt.isoformat(timespec="milliseconds")


def _create_full_schema(db):
    """Create Synapse V1 + V2 tables matching engine.py, cache_manager.py, solver.py, planner.py, telemetry.py."""
    db.execute("CREATE TABLE configuration (id INTEGER PRIMARY KEY, data TEXT)")
    db.execute("""
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, title TEXT, prompt TEXT, project TEXT,
            kind TEXT, effort TEXT, selected TEXT DEFAULT '', model TEXT,
            status TEXT DEFAULT 'queued', created TEXT, updated TEXT,
            ms INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
            output TEXT DEFAULT '', error TEXT DEFAULT '', reason TEXT DEFAULT '',
            checks TEXT DEFAULT '', lab INTEGER DEFAULT 0, parent INTEGER,
            evidence TEXT DEFAULT '', scored INTEGER DEFAULT 0,
            worker TEXT DEFAULT 'local', judge TEXT DEFAULT 'jev',
            mode TEXT DEFAULT 'async', deadline INTEGER DEFAULT 5,
            planned TEXT DEFAULT '', revision TEXT DEFAULT 'local',
            prompt_tokens INTEGER, cached_tokens INTEGER,
            context TEXT DEFAULT '', context_hash TEXT DEFAULT '',
            priority INTEGER DEFAULT 0, no_cache INTEGER DEFAULT 0,
            cache_hit INTEGER DEFAULT 0,
            read_files TEXT DEFAULT '[]', write_files TEXT DEFAULT '[]',
            target_function TEXT DEFAULT '', depends_on TEXT DEFAULT '[]',
            test_command TEXT DEFAULT '', preferred_worker TEXT DEFAULT ''
        )
    """)
    db.execute("""
        CREATE TABLE worker_usage (
            day TEXT NOT NULL,
            worker TEXT NOT NULL,
            tokens INTEGER DEFAULT 0,
            calls INTEGER DEFAULT 0,
            PRIMARY KEY (day, worker)
        )
    """)
    db.execute("""
        CREATE TABLE artifact_cache (
            key TEXT PRIMARY KEY, task_id INTEGER, project TEXT, kind TEXT,
            model TEXT, revision TEXT, context_hash TEXT, output TEXT,
            created TEXT, hits INTEGER DEFAULT 0
        )
    """)
    db.execute("""
        CREATE TABLE attempts (
            id INTEGER PRIMARY KEY, task_id INTEGER, attempt_no INTEGER,
            strategy TEXT, worker TEXT, model TEXT, revision TEXT,
            context_hash TEXT, error_type TEXT, error_hash TEXT, output_hash TEXT,
            checks_passed INTEGER, checks_total INTEGER,
            tests_passed INTEGER, tests_total INTEGER,
            ms INTEGER, tokens INTEGER, status TEXT, summary TEXT, created TEXT
        )
    """)
    db.execute("""
        CREATE TABLE escalations (
            id INTEGER PRIMARY KEY, fingerprint TEXT UNIQUE, project TEXT,
            cluster_key TEXT, task_ids TEXT, title TEXT, status TEXT DEFAULT 'open',
            report TEXT, resolution TEXT DEFAULT '', created TEXT, updated TEXT
        )
    """)
    db.execute("""
        CREATE TABLE events (
            id INTEGER PRIMARY KEY, ts TEXT, level TEXT, event_type TEXT,
            task_id INTEGER, worker TEXT, detail TEXT
        )
    """)
    db.execute("""
        CREATE TABLE plans (
            id INTEGER PRIMARY KEY, project TEXT, version TEXT, level TEXT,
            title TEXT, architecture TEXT, risk_map TEXT, status TEXT DEFAULT 'active',
            total_tasks INTEGER DEFAULT 0, created TEXT, updated TEXT
        )
    """)
    db.execute("""
        CREATE TABLE plan_requests (
            id INTEGER PRIMARY KEY, project TEXT, reason TEXT,
            buffer_ready INTEGER, buffer_target INTEGER, payload TEXT,
            status TEXT DEFAULT 'open', created TEXT, updated TEXT
        )
    """)
    telemetry.init(db)


class TelemetrySchemaAndCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "telemetry.sqlite3"

    def test_init_schema_columns_and_idempotency(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                telemetry.init(db)
                telemetry.init(db)  # Idempotent
            tel_cols = [row[1] for row in db.execute("PRAGMA table_info(telemetry_records)")]
            exp_cols = [row[1] for row in db.execute("PRAGMA table_info(experiments)")]

        expected_tel = ["id", *telemetry.TELEMETRY_COLUMNS]
        self.assertEqual(tel_cols, expected_tel)
        self.assertEqual(exp_cols, ["id", "name", "kind", "summary", "payload", "created"])

    def test_async_batch_collector_flushes_by_batch_size_and_explicit_flush(self):
        collector = telemetry.TelemetryCollector(self.db_path, flush_interval=5.0, batch_size=32)
        self.addCleanup(collector.stop)

        # Emit 40 records -> should trigger immediate batch flush (>= 32) without waiting 5s
        for i in range(40):
            ok = collector.emit({
                "event_type": "task_complete",
                "project": "Synapse",
                "task_id": i + 1,
                "worker": "local",
                "model": "neutrino-2",
                "revision": "local",
                "kind": "code",
                "duration_ms": 100 + i,
                "queue_wait_ms": 15,
                "input_tokens": 200,
                "output_tokens": 80,
                "cached_tokens": 100,
                "status": "passed",
            })
            self.assertTrue(ok)

        self.assertTrue(collector.flush(timeout=2.0))
        st = collector.stats()
        self.assertEqual(st["written"], 40)
        self.assertEqual(st["dropped"], 0)
        self.assertEqual(st["errors"], 0)
        self.assertLessEqual(st["batches"], 3)  # Batched executemany, not 40 single inserts

        with closing(sqlite3.connect(self.db_path)) as db:
            cnt = db.execute("SELECT count(*) FROM telemetry_records").fetchone()[0]
        self.assertEqual(cnt, 40)

        self.assertTrue(collector.stop(timeout=3.0))
        self.assertFalse(collector.emit({"event_type": "after_stop"}))

    def test_async_batch_collector_timed_interval_flush(self):
        collector = telemetry.TelemetryCollector(self.db_path, flush_interval=0.05, batch_size=32)
        self.addCleanup(collector.stop)

        for i in range(3):
            collector.emit({"event_type": "attempt", "task_id": i + 1, "status": "passed"})

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if collector.stats()["written"] == 3:
                break
            time.sleep(0.02)
        self.assertEqual(collector.stats()["written"], 3)

    def test_collector_backpressure_never_blocks_when_queue_full(self):
        collector = telemetry.TelemetryCollector(
            self.db_path, flush_interval=10.0, batch_size=32, max_queue=3, auto_start=False
        )
        # Mark started without running thread so queue stays filled deterministically
        collector._started = True
        self.assertTrue(collector.emit({"event_type": "e1"}))
        self.assertTrue(collector.emit({"event_type": "e2"}))
        self.assertTrue(collector.emit({"event_type": "e3"}))
        self.assertFalse(collector.emit({"event_type": "e4_dropped"}))
        self.assertEqual(collector.stats()["dropped"], 1)

    def test_privacy_redaction_and_no_prompt_output_storage(self):
        collector = telemetry.TelemetryCollector(self.db_path, flush_interval=0.5, batch_size=8)
        self.addCleanup(collector.stop)

        secret_key = "sk-live-SUPERSECRETKEY99887766"
        bearer_tok = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        raw_prompt = "RAW_FULL_PROMPT_DO_NOT_STORE_12345"
        raw_output = "RAW_FULL_OUTPUT_DO_NOT_STORE_67890"

        collector.emit({
            "event_type": "task_failed",
            "project": f"Proj api_key={secret_key}",
            "model": f"https://admin:topsecret@api.example.com/v1",
            "worker": "remote",
            "status": "failed",
            "error_type": f"Auth error {bearer_tok} {secret_key}",
            # Disallowed sensitive fields must be dropped completely
            "prompt": raw_prompt,
            "output": raw_output,
            "context": "PRIVATE_SOURCE_CODE_CONTENT",
            "api_key": secret_key,
            "secret": "another_secret_value",
        })
        self.assertTrue(collector.flush(timeout=2.0))

        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute("SELECT * FROM telemetry_records").fetchone()
        joined = " ".join(str(x) for x in row if x is not None)
        self.assertNotIn(secret_key, joined)
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", joined)
        self.assertNotIn("topsecret", joined)
        self.assertNotIn(raw_prompt, joined)
        self.assertNotIn(raw_output, joined)
        self.assertNotIn("PRIVATE_SOURCE_CODE_CONTENT", joined)
        self.assertIn("[REDACTED", joined)

    def test_prune_removes_old_and_overflow_rows(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            # No-op safely before table exists
            empty_res = telemetry.prune(db, keep_days=30, max_rows=10)
            self.assertEqual(empty_res["deleted_total"], 0)

            with db:
                telemetry.init(db)
                # 3 old rows (120 days ago) + 6 recent rows
                for i in range(3):
                    db.execute(
                        "INSERT INTO telemetry_records (ts, event_type, task_id) VALUES (?, 'old', ?)",
                        (_iso_ago(days=120), i + 1),
                    )
                for i in range(6):
                    db.execute(
                        "INSERT INTO telemetry_records (ts, event_type, task_id) VALUES (?, 'recent', ?)",
                        (_iso_ago(days=1, seconds=100 - i), 100 + i),
                    )

                res = telemetry.prune(db, keep_days=90, max_rows=4)
            self.assertEqual(res["deleted_age"], 3)
            self.assertEqual(res["deleted_overflow"], 2)
            self.assertEqual(res["deleted_total"], 5)
            self.assertEqual(res["remaining"], 4)

            kept_ids = [r[0] for r in db.execute("SELECT task_id FROM telemetry_records ORDER BY task_id")]
            self.assertEqual(kept_ids, [102, 103, 104, 105])

    def test_telemetry_only_csv_export_and_invalid_record_rejection(self):
        collector = telemetry.TelemetryCollector(self.db_path, flush_interval=0.5, batch_size=8)
        self.addCleanup(collector.stop)
        with self.assertRaises(ValueError):
            collector.emit("not-a-dict")

        collector.emit({
            "event_type": "solver_step",
            "project": "Solo, \"Quoted\"",
            "task_id": 7,
            "worker": "local",
            "model": "neutrino-2",
            "strategy": "plan_first",
            "duration_ms": 420,
            "input_tokens": 100,
            "output_tokens": 50,
            "status": "passed",
        })
        self.assertTrue(collector.flush(timeout=2.0))

        with closing(sqlite3.connect(self.db_path)) as db:
            mime, fname, raw = telemetry.export_records(db, fmt="csv")
        self.assertEqual(mime, "text/csv")
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["record_type"], "telemetry")
        self.assertEqual(rows[0]["project"], 'Solo, "Quoted"')
        self.assertEqual(rows[0]["strategy"], "plan_first")


class TelemetryLegacyAndEmptyDBTests(unittest.TestCase):
    def test_empty_database_never_crashes_and_returns_none_for_unavailable(self):
        db = sqlite3.connect(":memory:")  # Intentionally WITHOUT row_factory
        self.addCleanup(db.close)

        res = telemetry.compute_analytics(db)
        self.assertEqual(res["overview"]["total_tasks"], 0)
        self.assertIsNone(res["overview"]["first_pass_rate"])
        self.assertIsNone(res["overview"]["final_pass_rate"])
        self.assertIsNone(res["overview"]["local_independent_rate"])
        self.assertTrue(res["overview"]["high_end_ai_calls"]["proxy_metric"])
        self.assertIsNone(res["planning"]["plan_count"])
        self.assertIsNone(res["planning"]["max_split_depth"])
        self.assertFalse(res["solver"]["available"])
        self.assertIsNone(res["solver"]["total_attempts"])
        self.assertIsNone(res["solver"]["avg_attempts_per_solved_task"])
        self.assertIsNone(res["solver"]["escalation_rate"])
        self.assertIsNone(res["caching"]["kv_prefix_cache"]["hit_rate"])
        self.assertIsNone(res["scheduling_jev"]["queue_wait_ms"]["avg_ms"])
        self.assertIsNone(res["cost_and_budget"]["api_cost_usd"])
        self.assertEqual(res["cost_and_budget"]["api_cost_note"], "未配置单价，不估算")
        self.assertIsNone(res["cost_and_budget"]["power_kwh"])
        self.assertEqual(res["cost_and_budget"]["power_kwh_note"], "本机未接入功耗传感器")
        self.assertEqual(res["experiments"], [])
        self.assertEqual(res["recommendations"][0]["id"], "insufficient_samples")

        mime, fname, data = telemetry.export_records(db, fmt="csv")
        self.assertEqual(mime, "text/csv")
        self.assertTrue(fname.endswith(".csv"))
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))

    def test_older_v1_minimal_tasks_schema_gracefully_handles_missing_tables_and_columns(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        # Minimal V1 table missing cache_hit, prompt_tokens, cached_tokens, context, depends_on, worker, etc.
        db.execute("""
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY, title TEXT, prompt TEXT, project TEXT,
                kind TEXT, model TEXT, status TEXT, created TEXT, ms INTEGER, tokens INTEGER
            )
        """)
        db.execute(
            "INSERT INTO tasks VALUES (1, '旧任务', '写个函数', 'Legacy', 'code', 'neutrino-2', 'passed', ?, 1000, 0)",
            (_iso_ago(days=1),),
        )

        res = telemetry.compute_analytics(db)
        self.assertEqual(res["overview"]["total_tasks"], 1)
        self.assertEqual(res["overview"]["passed"], 1)
        self.assertEqual(res["overview"]["first_pass_rate"], 1.0)
        self.assertEqual(res["overview"]["local_independent_rate"], 1.0)
        m = res["models"]["items"][0]
        self.assertEqual(m["model"], "neutrino-2")
        # tokens=0 -> avg_tokens_per_sec cannot be fabricated, must be None
        self.assertIsNone(m["avg_tokens_per_sec"])
        # No context window known -> must be None
        self.assertIsNone(m["avg_context_utilization"])
        self.assertFalse(res["solver"]["available"])
        self.assertFalse(res["planning"]["plans_available"])
        self.assertIsNone(res["caching"]["artifact_cache_hits"]["stored_count"])


class TelemetryAnalyticsFullDomainTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        _create_full_schema(self.db)

        # Configure local (16384 context) + remote deepseek (no context limit set -> None unless passed)
        cfg = {
            "worker": "local",
            "judge": "jev",
            "mode": "async",
            "pool_mode": "pool",
            "custom": {
                "deepseek": {
                    "name": "DeepSeek-flash",
                    "protocol": "chat",
                    "url": "https://api.deepseek.com/v1",
                    "model": "deepseek-flash",
                    "secret": "ENCRYPTED_SECRET_NEVER_EXPORT",
                    "revision": "rev-ds",
                }
            },
            "limits": {
                "local": {"enabled": True, "context_limit": 16384, "daily_budget": 100000},
                "deepseek": {"enabled": True, "context_limit": 0, "daily_budget": 10000},
            },
        }
        self.db.execute("INSERT INTO configuration VALUES (1, ?)", (json.dumps(cfg),))

        ts_now = _iso_ago(seconds=60)
        ts_old = _iso_ago(days=45)

        # Insert tasks covering all 8 domains, granularity buckets, cache types, Jev reasons, retries, DAG deps
        tasks_data = [
            # id=1: root, <1K, local, passed on 1st try, KV cache hit, Jev async used (2000ms)
            (1, "实现解析器", "p" * 400, "Alpha", "code", "low", "low", "neutrino-2", "passed", ts_now, ts_now,
             2000, 400, "def parse(): pass", "", "本机 JevK5 预分析 2000ms · 指定推理强度", "", 0, None, "ok", 1,
             "local", "jev", "async", 5, "", "local", 300, 150, "c" * 200, "h1", 0, 0, 0, "[]"),
            # id=2: root, 1K-4K, local, failed (Jev timeout fallback 5000ms)
            (2, "修复边界 bug", "p" * 1500, "Alpha", "fix", "medium", "medium", "neutrino-2", "failed", ts_now, ts_now,
             4000, 800, "bad fix", "AssertionError sk-live-SECRETKEY1234567890", "决策超时 5000ms，回退 Python · 同类通过 1/2", "", 0, None, "fail", 1,
             "local", "jev", "sync", 5, "", "local", 1200, 600, "c" * 500, "h2", 0, 0, 0, "[]"),
            # id=3: retry child of #2 (parent=2), 1K-4K, local, passed (decision cache exact hit)
            (3, "修复边界 bug 重试", "p" * 1500, "Alpha", "fix", "medium", "medium", "neutrino-2", "passed", ts_now, ts_now,
             3000, 600, "good fix", "", "已验收分类缓存 #1 · 缓存亲和调度", "", 0, 2, "ok", 1,
             "local", "jev", "async", 5, "", "local", 1000, 500, "c" * 500, "h2", 0, 0, 0, "[]"),
            # id=4: root, 4K-12K, local, passed AFTER 2 solver attempts (so NOT first-pass!), Jev sync 500ms
            (4, "编写测试", "p" * 2000, "Alpha", "code", "low", "low", "neutrino-2", "passed", ts_now, ts_now,
             5000, 1000, "test ok", "", "本机 JevK5 同步分类 500ms · 指定推理强度", "", 0, None, "ok", 1,
             "local", "jev", "sync", 5, "", "local", 4000, 1000, "c" * 4000, "h4", 0, 0, 0, "[]"),
            # id=5: root, >12K, remote deepseek, passed, Jev fallback (not ready), similarity decision cache not hit
            (5, "大型重构评审", "p" * 6000, "Alpha", "review", "default", "default", "deepseek-flash", "passed", ts_now, ts_now,
             1000, 2000, "review ok", "", "预分析未就绪，回退 Python · Worker DeepSeek-flash", "", 0, None, "ok", 1,
             "deepseek", "jev", "async", 5, "", "rev-ds", 1500, 750, "c" * 7000, "h5", 0, 0, 0, "[]"),
            # id=6: root, <1K, local, artifact cache_hit=1, review status, similarity decision cache hit
            (6, "接口文档摘要", "p" * 300, "Alpha", "docs", "low", "low", "neutrino-2", "review", ts_now, ts_now,
             0, 0, "cached docs", "", "相似任务决策缓存 #1 (82%) · 工程结果缓存 #1", "", 0, None, "", 0,
             "local", "jev", "rules", 5, "", "local", None, None, "", "", 0, 0, 1, "[]"),
            # id=7: queued ready (depends on passed #1), grandchild depth 2 (parent=3 -> 2 -> None)
            (7, "后续收尾", "p" * 200, "Alpha", "docs", "low", "low", "neutrino-2", "queued", ts_now, ts_now,
             0, 0, "", "", "", "", 0, 3, "", 0,
             "local", "jev", "rules", 5, "docs", "local", None, None, "", "", 0, 0, 0, "[1]"),
            # id=8: queued blocked (depends on review #6, not passed yet)
            (8, "依赖阻塞任务", "p" * 200, "Alpha", "code", "low", "low", "neutrino-2", "queued", ts_now, ts_now,
             0, 0, "", "", "", "", 0, None, "", 0,
             "local", "jev", "async", 5, "", "local", None, None, "", "", 0, 0, 0, "[6]"),
            # id=9: paused invalidated by architecture change
            (9, "旧架构任务", "p" * 200, "Alpha", "code", "low", "low", "neutrino-2", "paused", ts_now, ts_now,
             0, 0, "", "", "架构基线变更，需重新核对或规划", "", 0, None, "", 0,
             "local", "jev", "async", 5, "", "local", None, None, "", "", 0, 0, 0, "[]"),
            # id=10: older task (45 days ago) in project Beta for filter testing
            (10, "历史 Beta 任务", "p" * 300, "Beta", "plan", "low", "low", "neutrino-2", "passed", ts_old, ts_old,
             1500, 300, "old plan", "", "Python 规则 · 指定推理强度", "", 0, None, "ok", 1,
             "local", "jev", "rules", 5, "", "local", None, None, "", "", 0, 0, 0, "[]"),
        ]
        self.db.executemany("""
            INSERT INTO tasks (
                id, title, prompt, project, kind, effort, selected, model, status, created, updated,
                ms, tokens, output, error, reason, checks, lab, parent, evidence, scored,
                worker, judge, mode, deadline, planned, revision, prompt_tokens, cached_tokens,
                context, context_hash, priority, no_cache, cache_hit, depends_on
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, tasks_data)

        # Artifact cache table
        self.db.execute("""
            INSERT INTO artifact_cache VALUES ('k1', 1, 'Alpha', 'docs', 'neutrino-2', 'local', 'h1', 'cached docs', ?, 3)
        """, (ts_now,))

        # Worker usage today
        today = telemetry.today_utc()
        self.db.execute("INSERT INTO worker_usage VALUES (?, 'local', 2800, 4)", (today,))
        self.db.execute("INSERT INTO worker_usage VALUES (?, 'deepseek', 8500, 5)", (today,))

        # Solver attempts: task #4 took 2 attempts (direct failed -> debug_loop passed); task #2 failed direct
        self.db.executemany("""
            INSERT INTO attempts (
                id, task_id, attempt_no, strategy, worker, model, revision, context_hash,
                error_type, error_hash, output_hash, checks_passed, checks_total,
                tests_passed, tests_total, ms, tokens, status, summary, created
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, [
            (1, 1, 1, "direct", "local", "neutrino-2", "local", "h1", "", "", "oh1", 1, 1, 2, 2, 2000, 400, "passed", "ok", ts_now),
            (2, 2, 1, "direct", "local", "neutrino-2", "local", "h2", "assertion", "eh1", "oh2", 0, 1, 0, 2, 4000, 800, "failed", "assert fail", ts_now),
            (3, 4, 1, "direct", "local", "neutrino-2", "local", "h4", "assertion", "eh2", "oh3", 0, 1, 1, 3, 2200, 450, "failed", "try 1 fail", ts_now),
            (4, 4, 2, "debug_loop", "local", "neutrino-2", "local", "h4", "", "", "oh4", 1, 1, 3, 3, 2800, 550, "passed", "try 2 pass", ts_now),
        ])

        # Escalations & events
        self.db.execute("""
            INSERT INTO escalations VALUES
            (1, 'fp1', 'Alpha', 'mod_a', '[2]', '边界失败升级', 'open', '{}', '', ?, ?)
        """, (ts_now, ts_now))
        self.db.execute("""
            INSERT INTO escalations VALUES
            (2, 'fp2', 'Alpha', 'mod_b', '[4]', '已解决升级', 'resolved', '{}', 'fixed', ?, ?)
        """, (ts_now, ts_now))
        self.db.execute("""
            INSERT INTO events VALUES (1, ?, 'warn', 'loop_guard', 2, 'local', 'repeated assertion')
        """, (ts_now,))

        # Plans & plan_requests
        self.db.execute("""
            INSERT INTO plans VALUES (1, 'Alpha', 'v1', 'L1', '核心迭代', 'arch', '{}', 'active', 6, ?, ?)
        """, (ts_now, ts_now))
        self.db.execute("""
            INSERT INTO plan_requests VALUES (1, 'Alpha', 'low_buffer', 1, 10, '{}', 'open', ?, ?)
        """, (ts_now, ts_now))

        # Telemetry records (queue_wait_ms + experiment tags)
        self.db.executemany("""
            INSERT INTO telemetry_records (
                ts, event_type, project, task_id, worker, model, revision, kind,
                strategy, experiment, duration_ms, queue_wait_ms, status
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, [
            (ts_now, "task_complete", "Alpha", 1, "local", "neutrino-2", "local", "code", "direct", "exp_v2", 2000, 120, "passed"),
            (ts_now, "task_complete", "Alpha", 4, "local", "neutrino-2", "local", "code", "debug_loop", "exp_v2", 5000, 280, "passed"),
        ])

        telemetry.save_experiment(
            self.db,
            name="exp_v2",
            kind="ab_benchmark",
            payload={"pass_rate": 0.85, "api_key": "sk-secret-do-not-store", "prompt": "secret prompt"},
        )

    def test_all_eight_domains_and_definitions(self):
        res = telemetry.compute_analytics(self.db, filters={"project": "Alpha"})

        # Definitions exist & document formulas
        self.assertIn("overview.first_pass_rate", res["definitions"])
        self.assertEqual(res["definitions"]["overview.high_end_ai_calls"]["kind"], "proxy")
        self.assertEqual(res["definitions"]["cost_and_budget.api_cost_usd"]["kind"], "unavailable")

        # 1. Overview (Alpha has tasks 1..9: passed={1,3,4,5}=4, failed={2}=1, review={6}=1, queued={7,8}=2, paused={9}=1)
        ov = res["overview"]
        self.assertEqual(ov["total_tasks"], 9)
        self.assertEqual(ov["passed"], 4)
        self.assertEqual(ov["failed"], 1)
        self.assertEqual(ov["review"], 1)
        self.assertEqual(ov["queued"], 2)
        self.assertEqual(ov["paused"], 1)
        self.assertEqual(ov["escalated_paused"], 1)
        # Decided root tasks in Alpha: #1 (passed, 1 attempt -> FP), #2 (failed -> not FP),
        # #4 (passed, 2 attempts -> NOT FP!), #5 (passed, 0 attempts -> FP). (#3 has parent=2 -> excluded!)
        # => first_pass_rate = 2 / 4 = 0.5
        self.assertEqual(ov["first_pass_n"], 4)
        self.assertEqual(ov["first_pass_passed"], 2)
        self.assertEqual(ov["first_pass_rate"], 0.5)
        # final_pass_rate = 4 / 5 = 0.8
        self.assertEqual(ov["final_pass_rate"], 0.8)
        # local_independent_rate = local passed (#1,#3,#4 = 3) / total passed (4) = 0.75
        self.assertEqual(ov["local_independent_rate"], 0.75)
        # total_local_runtime_ms = #1(2000) + #2(4000) + #3(3000) + #4(5000) = 14000 (#5 remote, #6 cache_hit)
        self.assertEqual(ov["total_local_runtime_ms"], 14000)
        # high_end_ai_calls proxy = 1 remote worker call (#5) + 2 escalations = 3
        hai = ov["high_end_ai_calls"]
        self.assertTrue(hai["proxy_metric"])
        self.assertEqual(hai["remote_worker_calls"], 1)
        self.assertEqual(hai["escalations"], 2)
        self.assertEqual(hai["open_escalations"], 1)
        self.assertEqual(hai["resolved_escalations"], 1)
        self.assertEqual(hai["value"], 3)

        # 2. Models
        by_model = {(m["model"], m["worker"]): m for m in res["models"]["items"]}
        loc = by_model[("neutrino-2", "local")]
        self.assertEqual(loc["n"], 8)
        self.assertEqual(loc["avg_ms"], 3500.0)  # (2000+4000+3000+5000)/4
        self.assertEqual(loc["total_tokens"], 2800)  # 400+800+600+1000
        self.assertEqual(loc["avg_tokens_per_sec"], 200.0)  # 2800 / 14s
        # Context utilization known for local (16384): avg(300,1200,1000,4000)/16384 = 1625/16384 = 0.0992
        self.assertEqual(loc["context_window"], 16384)
        self.assertEqual(loc["context_utilization_n"], 4)
        self.assertAlmostEqual(loc["avg_context_utilization"], round(1625 / 16384, 4), places=4)

        ds = by_model[("deepseek-flash", "deepseek")]
        self.assertEqual(ds["n"], 1)
        self.assertEqual(ds["avg_tokens_per_sec"], 2000.0)
        # Context limit = 0 in config -> must remain None unless provided via context_windows
        self.assertIsNone(ds["context_window"])
        self.assertIsNone(ds["avg_context_utilization"])

        # Passing live discovered context_windows populates deepseek utilization accurately
        res_ctx = telemetry.compute_analytics(
            self.db, filters={"project": "Alpha"}, context_windows={"deepseek": 100000}
        )
        ds_ctx = next(m for m in res_ctx["models"]["items"] if m["worker"] == "deepseek")
        self.assertEqual(ds_ctx["context_window"], 100000)
        self.assertAlmostEqual(ds_ctx["avg_context_utilization"], 0.015, places=4)

        # 3. Granularity buckets
        buckets = {b["bucket"]: b for b in res["granularity"]["buckets"]}
        self.assertEqual(list(buckets.keys()), ["<1K", "1K-4K", "4K-12K", ">12K"])
        self.assertEqual(buckets["<1K"]["n"], 5)       # #1(600), #6(300), #7(200), #8(200), #9(200)
        self.assertEqual(buckets["<1K"]["pass_rate"], 1.0)
        self.assertEqual(buckets["1K-4K"]["n"], 2)     # #2(2000), #3(2000)
        self.assertEqual(buckets["1K-4K"]["pass_rate"], 0.5)
        self.assertEqual(buckets["4K-12K"]["n"], 1)    # #4(6000)
        self.assertEqual(buckets["4K-12K"]["pass_rate"], 1.0)
        self.assertEqual(buckets[">12K"]["n"], 1)      # #5(13000)
        self.assertEqual(buckets[">12K"]["pass_rate"], 1.0)

        # 4. Planning
        pl = res["planning"]
        self.assertTrue(pl["plans_available"])
        self.assertEqual(pl["plan_count"], 1)
        self.assertEqual(pl["active_plans"], 1)
        self.assertEqual(pl["open_plan_requests"], 1)
        self.assertEqual(pl["ready_buffer"], 1)     # #7 depends on passed #1 -> ready
        self.assertEqual(pl["blocked_tasks"], 1)    # #8 depends on review #6 -> blocked
        self.assertEqual(pl["pre_analyzed_ready"], 1)
        self.assertEqual(pl["subtask_count"], 2)    # #3 (depth 1), #7 (depth 2)
        self.assertEqual(pl["max_split_depth"], 2)
        self.assertEqual(pl["avg_split_depth"], 1.5)
        self.assertEqual(pl["paused_count"], 1)
        self.assertEqual(pl["invalidated_count"], 1)

        # 5. Scheduling & Jev
        sj = res["scheduling_jev"]
        self.assertEqual(sj["modes"]["async"]["n"], 5)
        self.assertEqual(sj["modes"]["sync"]["n"], 2)
        self.assertEqual(sj["modes"]["rules"]["n"], 2)
        self.assertEqual(sj["jev_used_count"], 2)       # #1 (2000ms), #4 (500ms)
        self.assertEqual(sj["jev_fallback_count"], 2)   # #2 (timeout 5000ms), #5 (not ready)
        self.assertEqual(sj["jev_fallback_rate"], 0.5)
        self.assertEqual(sj["jev_latency_n"], 3)        # 2000, 5000, 500
        self.assertEqual(sj["jev_avg_ms"], 2500.0)
        self.assertEqual(sj["fallback_reasons"]["决策超时"], 1)
        self.assertEqual(sj["fallback_reasons"]["预分析未就绪"], 1)
        self.assertEqual(sj["cache_reorders"], 1)
        self.assertEqual(sj["queue_wait_ms"]["n"], 2)
        self.assertEqual(sj["queue_wait_ms"]["avg_ms"], 200.0)
        self.assertEqual(sj["queue_wait_ms"]["max_ms"], 280)

        # 6. Solver
        sv = res["solver"]
        self.assertTrue(sv["available"])
        self.assertEqual(sv["total_attempts"], 4)
        strats = {s["strategy"]: s for s in sv["by_strategy"]}
        self.assertEqual(strats["direct"]["attempts"], 3)
        self.assertAlmostEqual(strats["direct"]["success_rate"], round(1 / 3, 4), places=4)
        self.assertEqual(strats["debug_loop"]["attempts"], 1)
        self.assertEqual(strats["debug_loop"]["success_rate"], 1.0)
        # Solved tasks in attempts: #1 (1 attempt) and #4 (2 attempts) -> avg = 1.5
        self.assertEqual(sv["solved_tasks_n"], 2)
        self.assertEqual(sv["avg_attempts_per_solved_task"], 1.5)
        self.assertEqual(sv["loop_guard_triggers"], 1)
        self.assertEqual(sv["escalation_count"], 2)
        self.assertAlmostEqual(sv["escalation_rate"], round(2 / 9, 4), places=4)

        # 7. Caching (strictly separated!)
        ca = res["caching"]
        kv = ca["kv_prefix_cache"]
        # Tasks #1(300,150), #2(1200,600), #3(1000,500), #4(4000,1000), #5(1500,750) -> sum pt=8000, ct=3000
        self.assertEqual(kv["sample_count"], 5)
        self.assertEqual(kv["prompt_tokens"], 8000)
        self.assertEqual(kv["cached_tokens"], 3000)
        self.assertEqual(kv["hit_rate"], 0.375)
        dc = ca["decision_cache_hits"]
        self.assertEqual(dc["exact_hits"], 1)       # #3
        self.assertEqual(dc["similarity_hits"], 1)  # #6
        self.assertEqual(dc["hits"], 2)
        ac = ca["artifact_cache_hits"]
        self.assertEqual(ac["hits"], 1)             # #6
        self.assertEqual(ac["stored_count"], 1)
        self.assertEqual(ac["table_hits_sum"], 3)

        # 8. Cost & Budget
        cb = res["cost_and_budget"]
        self.assertEqual(cb["local_tokens"], 2800)
        self.assertEqual(cb["remote_tokens"], 2000)
        self.assertEqual(cb["total_tokens"], 4800)
        self.assertAlmostEqual(cb["local_token_share"], round(2800 / 4800, 4), places=4)
        self.assertIsNone(cb["api_cost_usd"])
        self.assertEqual(cb["api_cost_note"], "未配置单价，不估算")
        self.assertIsNone(cb["power_kwh"])
        self.assertEqual(cb["power_kwh_note"], "本机未接入功耗传感器")
        usage_map = {u["worker"]: u for u in cb["today_worker_usage"]}
        self.assertEqual(usage_map["deepseek"]["tokens"], 8500)
        self.assertEqual(usage_map["deepseek"]["budget_utilization"], 0.85)

        # 9. Experiments (sanitized!)
        self.assertEqual(len(res["experiments"]), 1)
        exp = res["experiments"][0]
        self.assertEqual(exp["name"], "exp_v2")
        self.assertEqual(exp["payload"]["api_key"], "[REDACTED]")
        self.assertNotIn("prompt", exp["payload"])

        # 10. Read-only Recommendations (should flag deepseek budget >= 80% & Jev 50% fallback)
        rec_ids = {r["id"] for r in res["recommendations"]}
        self.assertIn("budget_near_limit_deepseek", rec_ids)
        self.assertIn("jev_high_fallback", rec_ids)
        for rec in res["recommendations"]:
            self.assertTrue(rec["read_only"])
            self.assertIn("sample_count", rec)
            self.assertTrue(rec["caveat"])

    def test_filters_days_model_kind_strategy_experiment(self):
        # All projects without days filter includes #10 (Beta, 45 days ago)
        all_res = telemetry.compute_analytics(self.db)
        self.assertEqual(all_res["overview"]["total_tasks"], 10)

        # days=30 excludes 45-day-old task #10
        d30 = telemetry.compute_analytics(self.db, filters={"days": 30})
        self.assertEqual(d30["overview"]["total_tasks"], 9)

        # model filter
        ds_only = telemetry.compute_analytics(self.db, filters={"model": "deepseek-flash"})
        self.assertEqual(ds_only["overview"]["total_tasks"], 1)
        self.assertEqual(ds_only["overview"]["local_independent_rate"], 0.0)

        # kind filter
        fix_only = telemetry.compute_analytics(self.db, filters={"kind": "fix"})
        self.assertEqual(fix_only["overview"]["total_tasks"], 2)

        # strategy filter (only task #4 used debug_loop)
        strat_res = telemetry.compute_analytics(self.db, filters={"strategy": "debug_loop"})
        self.assertEqual(strat_res["overview"]["total_tasks"], 1)
        self.assertEqual(len(strat_res["solver"]["by_strategy"]), 1)
        self.assertEqual(strat_res["solver"]["by_strategy"][0]["strategy"], "debug_loop")

        # experiment filter (only #1 and #4 tagged with exp_v2)
        exp_res = telemetry.compute_analytics(self.db, filters={"experiment": "exp_v2"})
        self.assertEqual(exp_res["overview"]["total_tasks"], 2)
        self.assertEqual(len(exp_res["experiments"]), 1)

        # Non-matching strategy cleanly returns zero tasks and None rates
        none_res = telemetry.compute_analytics(self.db, filters={"strategy": "nonexistent_strategy"})
        self.assertEqual(none_res["overview"]["total_tasks"], 0)
        self.assertIsNone(none_res["overview"]["final_pass_rate"])

    def test_json_and_csv_exports_sanitized_and_rfc4180_bom(self):
        # JSON export
        mime_j, fname_j, bytes_j = telemetry.export_records(self.db, fmt="json", filters={"project": "Alpha"})
        self.assertEqual(mime_j, "application/json")
        self.assertTrue(fname_j.endswith(".json"))
        text_j = bytes_j.decode("utf-8")
        # Privacy check: zero raw secret keys, zero encrypted config secrets, zero raw prompt/output text
        self.assertNotIn("sk-live-SECRETKEY1234567890", text_j)
        self.assertNotIn("ENCRYPTED_SECRET_NEVER_EXPORT", text_j)
        self.assertNotIn("def parse(): pass", text_j)
        self.assertNotIn("p" * 400, text_j)

        parsed_j = json.loads(text_j)
        self.assertEqual(parsed_j["analytics"]["overview"]["total_tasks"], 9)
        self.assertEqual(len(parsed_j["tasks"]), 9)
        self.assertEqual(len(parsed_j["attempts"]), 4)
        for t in parsed_j["tasks"]:
            self.assertNotIn("prompt", t)
            self.assertNotIn("output", t)
            self.assertNotIn("context", t)
            self.assertIn("prompt_chars", t)
            self.assertIn("context_chars", t)
            self.assertIn("output_chars", t)

        # CSV export
        mime_c, fname_c, bytes_c = telemetry.export_records(self.db, fmt="csv", filters={"project": "Alpha"})
        self.assertEqual(mime_c, "text/csv")
        self.assertTrue(fname_c.endswith(".csv"))
        # Must start with UTF-8 BOM for clean Windows Excel opening
        self.assertTrue(bytes_c.startswith(b"\xef\xbb\xbf"))
        csv_text = bytes_c.decode("utf-8-sig")
        self.assertIn("\r\n", csv_text)
        self.assertNotIn("sk-live-SECRETKEY1234567890", csv_text)
        self.assertNotIn("def parse(): pass", csv_text)

        rows = list(csv.DictReader(io.StringIO(csv_text)))
        task_rows = [r for r in rows if r["record_type"] == "task"]
        attempt_rows = [r for r in rows if r["record_type"] == "attempt"]
        self.assertEqual(len(task_rows), 9)
        self.assertEqual(len(attempt_rows), 4)
        self.assertEqual(task_rows[0]["project"], "Alpha")
        self.assertEqual(task_rows[0]["prompt_chars"], "400")
        self.assertEqual(task_rows[0]["context_chars"], "200")

        with self.assertRaises(ValueError):
            telemetry.export_records(self.db, fmt="xlsx")

    def test_advisor_granularity_and_kv_cache_and_readonly(self):
        # Build a separate DB with enough decided local samples in 1K-4K (high pass) vs >12K (low pass)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        _create_full_schema(db)
        ts = _iso_ago(seconds=30)

        # 4 passing local tasks in 1K-4K (low KV cache hit 10%)
        for i in range(1, 5):
            db.execute("""
                INSERT INTO tasks (id, title, prompt, context, project, kind, model, revision, worker, status,
                                   created, updated, ms, tokens, prompt_tokens, cached_tokens, cache_hit)
                VALUES (?, ?, ?, '', 'Tune', 'code', 'neutrino-2', 'local', 'local', 'passed', ?, ?, 1500, 300, 1000, 100, 0)
            """, (i, f"small-{i}", "x" * 2000, ts, ts))

        # 4 failing local tasks in >12K (low KV cache hit 10%)
        for i in range(5, 9):
            db.execute("""
                INSERT INTO tasks (id, title, prompt, context, project, kind, model, revision, worker, status,
                                   created, updated, ms, tokens, prompt_tokens, cached_tokens, cache_hit)
                VALUES (?, ?, ?, ?, 'Tune', 'code', 'neutrino-2', 'local', 'local', 'failed', ?, ?, 9000, 1200, 4000, 400, 0)
            """, (i, f"huge-{i}", "x" * 3000, "y" * 11000, ts, ts))

        before_dump = list(db.iterdump())
        res = telemetry.compute_analytics(db)
        after_dump = list(db.iterdump())
        # Strictly read-only: DB must not be mutated
        self.assertEqual(before_dump, after_dump)

        self.assertEqual(res["granularity"]["best_local_bucket"], "1K-4K")
        rec_ids = {r["id"] for r in res["recommendations"]}
        self.assertIn("granularity_split_large", rec_ids)
        self.assertIn("kv_prefix_cache_low", rec_ids)
        for rec in res["recommendations"]:
            self.assertTrue(rec["read_only"])
            self.assertGreaterEqual(rec["sample_count"], 4)

    def test_experiment_store_validation_and_ordering(self):
        with self.assertRaises(ValueError):
            telemetry.save_experiment(self.db, "", "bench", {})
        with self.assertRaises(ValueError):
            telemetry.save_experiment(self.db, "valid", "", {})

        e2 = telemetry.save_experiment(
            self.db,
            name="cache_ab",
            kind="cache",
            payload={"hit_rate": 0.62, "delta_ms": -420},
        )
        self.assertIn("hit_rate=0.62", e2["summary"])
        exps = telemetry.list_experiments(self.db, limit=10)
        self.assertEqual([e["name"] for e in exps], ["cache_ab", "exp_v2"])

    def test_split_depth_cycle_protection_and_loop_guard_dedup(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        _create_full_schema(db)
        ts = _iso_ago(seconds=10)
        # Corrupt cyclic parent references 1 -> 2 -> 1 must not infinite-loop
        db.execute(
            "INSERT INTO tasks (id, title, prompt, project, kind, model, status, created, parent) VALUES (1, 'a', 'p', 'P', 'code', 'm', 'failed', ?, 2)",
            (ts,),
        )
        db.execute(
            "INSERT INTO tasks (id, title, prompt, project, kind, model, status, created, parent) VALUES (2, 'b', 'p', 'P', 'code', 'm', 'failed', ?, 1)",
            (ts,),
        )
        # Same task_id=1 logged as loop_guard across events, attempts, and telemetry_records -> counted once!
        db.execute("INSERT INTO events VALUES (1, ?, 'warn', 'loop_guard', 1, 'local', 'dup')", (ts,))
        db.execute(
            "INSERT INTO attempts (id, task_id, attempt_no, strategy, status, error_type, created) VALUES (1, 1, 2, 'debug_loop', 'loop_guard', 'loop_guard', ?)",
            (ts,),
        )
        db.execute(
            "INSERT INTO telemetry_records (ts, event_type, task_id, error_type) VALUES (?, 'loop_guard', 1, 'loop_guard')",
            (ts,),
        )
        # Distinct task_id=2 in attempts + telemetry_records -> counted once (total = 2)
        db.execute(
            "INSERT INTO attempts (id, task_id, attempt_no, strategy, status, error_type, created) VALUES (2, 2, 2, 'debug_loop', 'loop_guard', 'loop_guard', ?)",
            (ts,),
        )
        db.execute(
            "INSERT INTO telemetry_records (ts, event_type, task_id, error_type) VALUES (?, 'loop_guard', 2, 'loop_guard')",
            (ts,),
        )
        res = telemetry.compute_analytics(db)
        self.assertIsNotNone(res["planning"]["max_split_depth"])
        self.assertEqual(res["solver"]["loop_guard_triggers"], 2)


if __name__ == "__main__":
    unittest.main()
