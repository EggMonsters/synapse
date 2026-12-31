"""End-to-end offline integration tests for Synapse EXP-003 improvements and APM."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import synapse
import synapse_core.providers.config as providers
import synapse_core.solver as solver
import synapse_core.storage.task_repository as engine_mod
from synapse_core.core.engine import Engine


def _gen_resp(
    output="ok",
    *,
    tokens=40,
    ms=120,
    error="",
    prompt_tokens=20,
    cached_tokens=10,
    finish_reason="stop",
    completion_tokens=20,
    budget_note="",
):
    return {
        "output": output,
        "tokens": tokens,
        "ms": ms,
        "error": error,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "budget_note": budget_note,
        "finish_reason": finish_reason,
        "completion_tokens": completion_tokens,
    }


def _http_raw(base_url, path, data=None, headers=None):
    hdrs = dict(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(base_url + path, data=body, headers=hdrs, method=("POST" if data is not None else "GET"))
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, resp.read(), dict(resp.headers.items())
    except HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers.items())


class Exp003ImprovementsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work_dir = self.root / "repo"
        self.work_dir.mkdir(parents=True)
        self.db_path = self.work_dir / ".synapse" / "tasks.sqlite3"
        self.db_path.parent.mkdir(parents=True)
        self.engine = Engine(self.db_path, base_dir=self.work_dir)
        self.addCleanup(self.engine.stop)
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"mode": "rules", "strategy_mode": "LOCAL_FIRST"})

    def _start_http_server(self):
        p = patch.object(synapse.Handler, "log_message", lambda *a, **kw: None)
        p.start()
        self.addCleanup(p.stop)
        server = synapse.LocalServer(("127.0.0.1", 0), synapse.Handler)
        server.engine = self.engine
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), th.join(timeout=3)))
        return f"http://127.0.0.1:{server.server_port}"

    def test_p0_proactive_budget_autosplit_and_downstream_dag_rebind(self):
        # Create two large existing files on disk so output budget is oversized (>= 75% & >= 2 write_files)
        (self.work_dir / "mod_a.py").write_text(
            "\n".join(f"def alpha_{i}(x): return x + {i}" for i in range(280)),
            encoding="utf-8",
        )
        (self.work_dir / "mod_b.py").write_text(
            "\n".join(f"def beta_{i}(x): return x * {i}" for i in range(280)),
            encoding="utf-8",
        )

        parent = self.engine.submit({
            "project": "BudgetProj",
            "title": "重构双模块",
            "prompt": "完整实现 mod_a.py 和 mod_b.py 的全部重构与单元测试",
            "kind": "code",
            "write_files": ["mod_a.py", "mod_b.py"],
        })
        downstream = self.engine.submit({
            "project": "BudgetProj",
            "title": "下游集成",
            "prompt": "联调 mod_a 与 mod_b",
            "kind": "code",
            "depends_on": [parent["id"]],
        })

        # Proactive auto-split MUST bypass models.generate completely (0 wasted inference)
        claimed = self.engine.claim()
        self.assertEqual(claimed["id"], parent["id"])
        with patch("synapse_core.providers.adapter.generate", side_effect=AssertionError("oversized task must auto-split before generate")):
            self.engine.execute(claimed)

        with self.engine.connect() as db:
            p_after = engine_mod.get_task(db, parent["id"])
            d_after = engine_mod.get_task(db, downstream["id"])
            children = [
                engine_mod.as_task(r)
                for r in db.execute("SELECT * FROM tasks WHERE parent=? ORDER BY id ASC", (parent["id"],)).fetchall()
            ]
        self.assertEqual(p_after["status"], "paused")
        self.assertIn("已自动拆分为子任务", p_after["reason"])
        self.assertEqual(len(children), 2)
        self.assertEqual(children[0]["write_files"], ["mod_a.py"])
        self.assertEqual(children[1]["write_files"], ["mod_b.py"])
        self.assertEqual(children[1]["depends_on"], [children[0]["id"]])

        # Downstream queued task must be rebound to terminal leaf child (children[1])
        self.assertEqual(d_after["depends_on"], [children[1]["id"]])

        evs = self.engine.recent_events(task_id=parent["id"])
        self.assertTrue(any(e["event_type"] == "[AUTO_SPLIT]" for e in evs))

        # Completing both subtasks unlocks downstream task in DAG
        with self.engine.connect(True) as db:
            self.assertFalse(self.engine.deps_ready(db, d_after))
            db.execute("UPDATE tasks SET status='passed' WHERE id IN (?, ?)", (children[0]["id"], children[1]["id"]))
            self.assertTrue(self.engine.deps_ready(db, engine_mod.get_task(db, downstream["id"])))

    def test_p0_post_generation_truncation_autosplit_and_solve_decompose(self):
        # 1. Post-generation finish_reason == "length" triggers automatic DAG split
        parent = self.engine.submit({
            "project": "TruncProj",
            "title": "大单文件改造",
            "prompt": "实现复杂解析逻辑",
            "kind": "code",
            "write_files": ["parser.py"],
        })
        downstream = self.engine.submit({
            "project": "TruncProj",
            "title": "下游调用",
            "prompt": "调用 parser.py",
            "kind": "code",
            "depends_on": [parent["id"]],
        })

        self.engine.wake.clear()
        with patch(
            "synapse_core.providers.adapter.generate",
            return_value=_gen_resp(
                "def partial(): ...",
                error="输出达到 token 上限，请拆分任务后重试",
                finish_reason="length",
                tokens=4096,
                completion_tokens=3800,
            ),
        ):
            self.engine.execute(self.engine.claim())

        self.assertTrue(self.engine.wake.is_set())
        with self.engine.connect() as db:
            p_after = engine_mod.get_task(db, parent["id"])
            d_after = engine_mod.get_task(db, downstream["id"])
            children = [
                engine_mod.as_task(r)
                for r in db.execute("SELECT * FROM tasks WHERE parent=? ORDER BY id ASC", (parent["id"],)).fetchall()
            ]
        self.assertEqual(p_after["status"], "paused")
        self.assertEqual(len(children), 2)
        self.assertEqual(d_after["depends_on"], [children[-1]["id"]])

        # 2. Engine.action(task_id, "solve") creates real subtasks when step["action"] == "decompose"
        self.engine.auto_split_enabled = False
        manual = self.engine.submit({
            "project": "ManualDecomp",
            "title": "待手动触发拆分的超限任务",
            "prompt": "处理两个模块",
            "kind": "code",
            "write_files": ["x.py", "y.py"],
        })
        with patch(
            "synapse_core.providers.adapter.generate",
            return_value=_gen_resp("partial", error="输出达到 token 上限，请拆分任务后重试", finish_reason="length"),
        ):
            # Claim manual specifically by marking children passed or submitting high priority
            with self.engine.connect(True) as db:
                db.execute("UPDATE tasks SET status='cancelled' WHERE id != ?", (manual["id"],))
            self.engine.execute(self.engine.claim())

        self.engine.auto_split_enabled = True
        res = self.engine.action(manual["id"], "solve", {})
        self.assertEqual(res["solver_action"], "decompose")
        self.assertEqual(res["status"], "paused")
        self.assertEqual(len(res["child_ids"]), 2)

    def test_p0_preflight_test_command_fast_fail_zero_model_calls(self):
        tests_dir = self.work_dir / "tests"
        tests_dir.mkdir(parents=True)
        (tests_dir / "test_cli.py").write_text(
            "import unittest\n\nclass TestCli(unittest.TestCase):\n    def test_run(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )

        task = self.engine.submit({
            "project": "PreflightProj",
            "title": "修复 CLI 参数解析",
            "prompt": "修复 CLI",
            "kind": "fix",
            "test_command": "python -m unittest tests.test_cli.TestCLI",
        })

        with patch("synapse_core.providers.adapter.generate", side_effect=AssertionError("preflight failure must NOT invoke model")):
            self.engine.execute(self.engine.claim())

        with self.engine.connect() as db:
            row = engine_mod.get_task(db, task["id"])
            atts = solver.list_attempts(db, task["id"])
            trec = db.execute("SELECT * FROM telemetry_records WHERE task_id=?", (task["id"],)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIn("TestCLI", row["error"])
        self.assertIn("TestCli", row["error"])
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["error_type"], "invalid_test_target")
        self.assertIsNotNone(trec)
        self.assertEqual(trec["error_type"], "invalid_test_target")
        self.assertIsNotNone(trec["queue_wait_ms"])

        evs = self.engine.recent_events(task_id=task["id"])
        self.assertTrue(any(e["event_type"] == "[PREFLIGHT_FAIL]" for e in evs))

        snap = self.engine.perf_snapshot(sample_hw=False)
        self.assertGreaterEqual(snap["task_apm"]["total_tasks"], 1)
        self.assertEqual(snap["task_apm"]["recent"][0]["task_id"], task["id"])
        self.assertIsNotNone(snap["task_apm"]["recent"][0]["preflight_ms"])

    def test_p1_disk_source_change_invalidates_review_artifact_cache(self):
        src_dir = self.work_dir / "src"
        src_dir.mkdir(parents=True)
        svc = src_dir / "service.py"
        svc.write_text("def calc(a, b):\n    return a + b\n", encoding="utf-8")

        ctx = "--- 文件: src/service.py ---\ndef calc(a, b):\n    return a + b"
        payload = {
            "project": "CacheHealthProj",
            "kind": "review",
            "effort": "low",
            "prompt": "审查 src/service.py 的边界条件",
            "read_files": ["src/service.py"],
            "context": ctx,
        }

        # 1. First execution + approve stores artifact with disk file hashes
        t1 = self.engine.submit(payload)
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("Review v1: ok")):
            self.engine.execute(self.engine.claim())
        self.engine.action(t1["id"], "approve", {"evidence": "review verified"})

        snap1 = self.engine.perf_snapshot(sample_hw=False)
        self.assertEqual(snap1["extra"]["cache_health"]["total"], 1)
        self.assertEqual(snap1["extra"]["cache_health"]["valid"], 1)
        self.assertEqual(snap1["extra"]["cache_health"]["stale"], 0)

        # 2. Unchanged disk file hits cache (0 model calls)
        t2 = self.engine.submit(payload)
        with patch("synapse_core.providers.adapter.generate", side_effect=AssertionError("unchanged file must hit cache")):
            self.engine.execute(self.engine.claim())
        with self.engine.connect() as db:
            t2_row = engine_mod.get_task(db, t2["id"])
        self.assertTrue(t2_row["cache_hit"])
        self.assertEqual(t2_row["output"], "Review v1: ok")

        # 3. Modify src/service.py on disk -> verify_artifact_cache reports stale=1 & next run bypasses/evicts cache
        svc.write_text("def calc(a, b):\n    return a - b\n", encoding="utf-8")
        snap_stale = self.engine.perf_snapshot(sample_hw=False)
        self.assertEqual(snap_stale["extra"]["cache_health"]["stale"], 1)
        self.assertEqual(snap_stale["extra"]["cache_health"]["valid"], 0)

        t3 = self.engine.submit(payload)
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("Review v2: subtraction detected")) as gen:
            self.engine.execute(self.engine.claim())
        self.assertEqual(gen.call_count, 1)
        with self.engine.connect() as db:
            t3_row = engine_mod.get_task(db, t3["id"])
            cache_cnt = db.execute("SELECT count(*) FROM artifact_cache").fetchone()[0]
        self.assertFalse(t3_row["cache_hit"])
        self.assertEqual(t3_row["output"], "Review v2: subtraction detected")
        self.assertEqual(cache_cnt, 0)

    def test_p2_nonzero_temperature_only_when_decompose_unavailable(self):
        # Case A: decompose IS available -> loop guard escalates without non-zero temp
        t_avail = self.engine.submit({
            "project": "TempProj",
            "kind": "fix",
            "prompt": "修复边界错误 A",
            "write_files": ["a.py"],
        })
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("dup_out", error="AssertionError: same")):
            self.engine.execute(self.engine.claim())
        s1 = self.engine.action(t_avail["id"], "solve", {})
        self.assertEqual(s1["solver_action"], "retry")
        self.assertIsNone(s1["temperature"])
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("dup_out", error="AssertionError: same")):
            self.engine.execute(self.engine.claim())
        s2 = self.engine.action(s1["id"], "solve", {})
        self.assertEqual(s2["solver_action"], "escalate")

        # Case B: decompose is UNAVAILABLE (auto_split_enabled=False -> can_decompose=False) -> triggers temp=0.3!
        self.engine.auto_split_enabled = False
        t_no_dec = self.engine.submit({
            "project": "TempProj",
            "kind": "fix",
            "prompt": "修复边界错误 B",
            "write_files": ["b.py"],
        })
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("stuck_out", error="AssertionError: stuck")):
            self.engine.execute(self.engine.claim())
        r1 = self.engine.action(t_no_dec["id"], "solve", {})
        self.assertEqual(r1["solver_action"], "retry")
        self.assertIsNone(r1["temperature"])
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("stuck_out", error="AssertionError: stuck")):
            self.engine.execute(self.engine.claim())

        # Now loop is detected AND decompose unavailable -> P2 triggers temperature=0.3!
        r2 = self.engine.action(r1["id"], "solve", {})
        self.assertEqual(r2["solver_action"], "retry")
        self.assertEqual(r2["strategy"], "rollback_retry")
        self.assertAlmostEqual(r2["temperature"], 0.3)
        self.assertIn("拆分策略不可用，启用非零温度(0.3)换路评估", r2["decision"]["reason"])

        # Executing r2 passes _temperature=0.3 to models.generate and tags [temp=0.3] in attempt summary
        seen_temps = []

        def fake_gen(gen_task, feedback, prov):
            seen_temps.append(gen_task.get("_temperature"))
            return _gen_resp("stuck_out", error="AssertionError: stuck")

        with patch("synapse_core.providers.adapter.generate", side_effect=fake_gen):
            self.engine.execute(self.engine.claim())
        self.assertEqual(seen_temps, [0.3])

        with self.engine.connect() as db:
            atts = solver.list_attempts(db, t_no_dec["id"])
        self.assertTrue(any("[temp=0.3]" in (a.get("summary") or "") for a in atts))

        # Subsequent solve MUST NOT repeat non-zero temperature -> escalates cleanly
        r3 = self.engine.action(r2["id"], "solve", {})
        self.assertEqual(r3["solver_action"], "escalate")

    def test_apm_queue_wait_perf_endpoint_and_state_304_http(self):
        base_url = self._start_http_server()

        # Static monitor assets served cleanly
        st_js, raw_js, _ = _http_raw(base_url, "/monitor.js")
        st_css, raw_css, _ = _http_raw(base_url, "/monitor.css")
        self.assertEqual(st_js, 200)
        self.assertEqual(st_css, 200)
        self.assertIn(b"SynapseMonitor", raw_js)
        self.assertTrue(len(raw_css) > 0)

        # Execute a task to populate queue_wait_ms in telemetry_records and task_apm
        t = self.engine.submit({
            "project": "ApmProj",
            "kind": "code",
            "prompt": "简单函数实现",
        })
        time.sleep(0.02)
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("def ok(): return 1", tokens=60, ms=150)):
            self.engine.execute(self.engine.claim())

        with self.engine.connect() as db:
            trec = db.execute("SELECT queue_wait_ms, duration_ms FROM telemetry_records WHERE task_id=?", (t["id"],)).fetchone()
        self.assertIsNotNone(trec)
        self.assertIsNotNone(trec["queue_wait_ms"])
        self.assertGreaterEqual(trec["queue_wait_ms"], 0)

        # GET /api/state returns 200 + ETag
        st1, raw1, hdr1 = _http_raw(base_url, "/api/state")
        self.assertEqual(st1, 200)
        etag1 = hdr1.get("ETag") or hdr1.get("etag")
        self.assertTrue(etag1)
        state_obj = json.loads(raw1)
        self.assertIn("state_version", state_obj)

        # Re-requesting with matching If-None-Match returns 304 Not Modified with empty body!
        st304, raw304, hdr304 = _http_raw(base_url, "/api/state", headers={"If-None-Match": etag1})
        self.assertEqual(st304, 304)
        self.assertEqual(raw304, b"")
        self.assertEqual(hdr304.get("ETag") or hdr304.get("etag"), etag1)

        # Long-poll ?since_version=<cur>&wait=1 wakes up quickly when a new task is submitted
        cur_ver = state_obj["state_version"]
        t_start = time.monotonic()

        def submit_soon():
            time.sleep(0.08)
            self.engine.submit({"project": "ApmProj", "kind": "docs", "prompt": "唤醒长轮询"})

        bg = threading.Thread(target=submit_soon, daemon=True)
        bg.start()
        st2, raw2, hdr2 = _http_raw(
            base_url,
            f"/api/state?since_version={cur_ver}&wait=1",
            headers={"If-None-Match": etag1},
        )
        bg.join(timeout=2)
        self.assertEqual(st2, 200)
        self.assertLess(time.monotonic() - t_start, 0.9)
        etag2 = hdr2.get("ETag") or hdr2.get("etag")
        self.assertNotEqual(etag2, etag1)

        # GET /api/perf?sample=0 exposes HTTP APM (including 304 savings), task APM, and monitor UI extra contract
        st_perf, raw_perf, _ = _http_raw(base_url, "/api/perf?sample=0")
        self.assertEqual(st_perf, 200)
        perf = json.loads(raw_perf)
        self.assertIn("hardware", perf)
        self.assertIn("history", perf)
        self.assertIn("http_apm", perf)
        self.assertIn("task_apm", perf)
        self.assertIn("extra", perf)

        api_state_stats = perf["http_apm"]["api_state"]
        self.assertGreaterEqual(api_state_stats["calls"], 3)
        self.assertGreaterEqual(api_state_stats["not_modified_304"], 1)
        self.assertGreater(api_state_stats["saved_ratio_pct"], 0)

        self.assertEqual(perf["task_apm"]["total_tasks"], 1)
        self.assertEqual(perf["task_apm"]["ttft_note"], "非流式(stream=False)未采集")

        extra = perf["extra"]
        self.assertIn("workers_live", extra)
        self.assertIn("cache_health", extra)
        self.assertIn("queue_summary", extra)
        self.assertIn("recent_events", extra)
        self.assertIn("ready", extra["queue_summary"])
        self.assertIn("total", extra["cache_health"])


if __name__ == "__main__":
    unittest.main()
