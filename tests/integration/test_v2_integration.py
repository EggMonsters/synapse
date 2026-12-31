"""End-to-end integration tests for Synapse V2 core controller, HTTP API, and CLI client.

Covers:
- Backward-compatible V2 provider config & strict validation
- Fencing token / task lease protection against stale/late worker overwrites
- local_only_projects privacy enforcement & high_end_daily_budget caps
- LOCAL_FIRST vs BALANCED vs FAST pool routing
- Solver multi-strategy retry, strategy directive preserving KV system prefix,
  NEEDS_DECOMPOSITION signal detection, Loop Guard, escalation with downstream
  unblocks_count prioritization, escalation resolution, pause/resume, experience reuse
- Blueprint import -> DAG execution -> rolling-horizon buffer & replenish
- ADR CRUD
- Recovery Manager (interrupted running tasks, duplicates, orphan worktree pruning)
  & Architecture-Change Invalidation (dry-run and apply)
- Live loopback HTTP routes (/api/analytics, /api/analytics/export JSON+CSV BOM,
  /api/escalations, /api/events, /api/plans/*, /api/adrs, /api/recovery/*,
  /api/tasks/<id>/(pause|resume|solve)) and client.py CLI subcommands.
"""

import csv
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import os
import synapse
import synapse_core.cli.client as client
import synapse_core.context.prompt_builder as prompt_builder
import synapse_core.providers.config as providers
import synapse_core.solver as solver
from synapse_core.core.engine import Engine


def _gen_resp(text="ok", tokens=40, ms=120, error="", prompt_tokens=None, cached_tokens=None):
    return {
        "output": text,
        "tokens": tokens,
        "ms": ms,
        "error": error,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "budget_note": "",
    }


def _http_call(base_url, path, body=None, headers=None):
    url = base_url.rstrip("/") + path
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=hdrs, method="POST" if data is not None else "GET")
    opener = build_opener(ProxyHandler({}))
    with opener.open(req, timeout=10) as resp:
        return resp.status, resp.read(), dict(resp.headers.items())


class V2ProviderAndRoutingTests(unittest.TestCase):
    def setUp(self):
        env_fixture = patch.object(os, "environ", {
            **os.environ,
            "SYNAPSE_MODEL_URL": "http://127.0.0.1:19000/v1",
            "SYNAPSE_MODEL": "local-fixture",
        })
        env_fixture.start()
        self.addCleanup(env_fixture.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")

    def _add_worker(self, name, url, model="remote-gpt", concurrency=2, context_limit=128000, daily_budget=0):
        with self.engine.connect(True) as db:
            before = set(providers.load(db)["custom"])
            providers.change(db, "save", {
                "name": name,
                "protocol": "chat",
                "url": url,
                "model": model,
                "effort": False,
                "concurrency": concurrency,
                "timeout": 120,
                "daily_budget": daily_budget,
                "context_limit": context_limit,
            })
            after = set(providers.load(db)["custom"])
            return next(iter(after - before))

    def test_provider_defaults_backward_compat_and_strict_validation(self):
        # Simulate legacy DB row without V2 config fields
        with self.engine.connect(True) as db:
            legacy = {
                "worker": "local",
                "judge": "jev",
                "mode": "rules",
                "lookahead": 4,
                "timeout": 5,
                "custom": {},
            }
            db.execute("UPDATE configuration SET data=? WHERE id=1", (json.dumps(legacy),))
            loaded = providers.load(db)
            self.assertEqual(loaded["strategy_mode"], "LOCAL_FIRST")
            self.assertEqual(loaded["local_only_projects"], [])
            self.assertEqual(loaded["high_end_daily_budget"], 0)
            pub = providers.public(loaded)
            self.assertEqual(pub["strategy_mode"], "LOCAL_FIRST")
            self.assertEqual(pub["local_only_projects"], [])
            self.assertEqual(pub["high_end_daily_budget"], 0)

            # Valid update with dedup & trimming
            updated = providers.change(db, "select", {
                "strategy_mode": "BALANCED",
                "local_only_projects": [" SecretA ", "SecretB", "SecretA", ""],
                "high_end_daily_budget": 25,
            })
            self.assertEqual(updated["strategy_mode"], "BALANCED")
            self.assertEqual(updated["local_only_projects"], ["SecretA", "SecretB"])
            self.assertEqual(updated["high_end_daily_budget"], 25)

            # Strict validation rejects bad strategy_mode, bad local_only_projects, bad budget
            for bad in (
                {"strategy_mode": "TURBO"},
                {"strategy_mode": "local_first"},
                {"strategy_mode": 123},
                {"local_only_projects": "SecretA"},
                {"local_only_projects": [123]},
                {"local_only_projects": ["bad\nname"]},
                {"high_end_daily_budget": -1},
                {"high_end_daily_budget": 10001},
                {"high_end_daily_budget": True},
                {"high_end_daily_budget": "10"},
            ):
                with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                    providers.change(db, "select", bad)

    def test_local_only_projects_privacy_in_pool_and_single_mode(self):
        remote_id = self._add_worker("Remote Cloud", "https://api.remote.example/v1")
        with self.engine.connect(True) as db:
            providers.change(db, "select", {
                "pool_mode": "pool",
                "mode": "rules",
                "strategy_mode": "FAST",
                "local_only_projects": ["PrivateVault"],
                "worker_limits": {"local": {"enabled": True, "concurrency": 1, "context_limit": 16384}},
            })

        # Public project prefers remote in FAST mode
        t_pub = self.engine.submit({"project": "PublicApp", "kind": "code", "prompt": "Public helper"})
        c_pub = self.engine.claim()
        self.assertEqual(c_pub["id"], t_pub["id"])
        self.assertEqual(c_pub["worker"], remote_id)
        self.engine._release_task_slot(c_pub)

        # PrivateVault MUST stay on loopback local worker even in FAST mode
        t_priv1 = self.engine.submit({"project": "PrivateVault", "kind": "code", "prompt": "Secret task 1"})
        t_priv2 = self.engine.submit({"project": "PrivateVault", "kind": "code", "prompt": "Secret task 2"})
        c1 = self.engine.claim()
        self.assertEqual(c1["id"], t_priv1["id"])
        self.assertEqual(c1["worker"], "local")

        # While local slot (concurrency=1) is occupied, t_priv2 MUST NOT spill over to remote!
        self.assertIsNone(self.engine.claim())
        self.engine._release_task_slot(c1)

        # Even explicit preferred_worker=remote_id is blocked for local_only_projects!
        t_priv_pin = self.engine.submit({
            "project": "PrivateVault",
            "kind": "code",
            "prompt": "Attempted exfiltration",
            "preferred_worker": remote_id,
        })
        # Cancel t_priv2 so only t_priv_pin is queued
        self.engine.action(t_priv2["id"], "cancel", {})
        self.assertIsNone(self.engine.claim())
        self.engine.action(t_priv_pin["id"], "cancel", {})

        # Single mode with remote as primary worker blocks PrivateVault without head-of-line blocking public tasks
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"pool_mode": "single", "worker": remote_id})
        t_priv_single = self.engine.submit({"project": "PrivateVault", "kind": "code", "prompt": "Single mode private"})
        self.assertIsNone(self.engine.claim())
        t_pub_single = self.engine.submit({"project": "PublicApp", "kind": "code", "prompt": "Single mode public"})
        c_pub_single = self.engine.claim()
        self.assertIsNotNone(c_pub_single)
        self.assertEqual(c_pub_single["id"], t_pub_single["id"])
        self.assertEqual(c_pub_single["worker"], remote_id)
        self.engine._release_task_slot(c_pub_single)
        self.assertIsNone(self.engine.claim())
        self.engine.action(t_priv_single["id"], "cancel", {})

    def test_strategy_mode_local_first_vs_fast_and_high_end_daily_budget(self):
        remote_id = self._add_worker("Cloud HighEnd", "https://api.cloud.example/v1", concurrency=2, context_limit=128000)
        with self.engine.connect(True) as db:
            providers.change(db, "select", {
                "pool_mode": "pool",
                "mode": "rules",
                "strategy_mode": "LOCAL_FIRST",
                "worker_limits": {"local": {"enabled": True, "concurrency": 1, "context_limit": 16384}},
            })

        # LOCAL_FIRST: prefers local first (+80 loopback bonus), overflows 2nd concurrent task to remote
        t1 = self.engine.submit({"project": "Proj", "kind": "code", "prompt": "Task 1"})
        t2 = self.engine.submit({"project": "Proj", "kind": "code", "prompt": "Task 2"})
        c1 = self.engine.claim()
        c2 = self.engine.claim()
        self.assertEqual(c1["id"], t1["id"])
        self.assertEqual(c1["worker"], "local")
        self.assertEqual(c2["id"], t2["id"])
        self.assertEqual(c2["worker"], remote_id)
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("done")):
            self.engine.execute(c1)
            self.engine.execute(c2)

        # Switch to FAST: prefers non-loopback/high-context remote (+60 bonus) when both idle
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"strategy_mode": "FAST", "high_end_daily_budget": 2})
        t3 = self.engine.submit({"project": "Proj", "kind": "code", "prompt": "Task 3 fast"})
        c3 = self.engine.claim()
        self.assertEqual(c3["id"], t3["id"])
        self.assertEqual(c3["worker"], remote_id)
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("done-3")):
            self.engine.execute(c3)

        # Now non-loopback calls today == 2 >= high_end_daily_budget (2) -> remote is blocked!
        t4 = self.engine.submit({"project": "Proj", "kind": "code", "prompt": "Task 4 after budget"})
        c4 = self.engine.claim()
        self.assertEqual(c4["id"], t4["id"])
        self.assertEqual(c4["worker"], "local")
        self.engine._release_task_slot(c4)

        # When local is also disabled, remote remains blocked -> claim() returns None
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"worker_limits": {"local": {"enabled": False}}})
        self.engine.submit({"project": "Proj", "kind": "code", "prompt": "Task 5 no workers"})
        self.assertIsNone(self.engine.claim())


class V2FencingTokenTests(unittest.TestCase):
    def setUp(self):
        env_fixture = patch.object(os, "environ", {
            **os.environ,
            "SYNAPSE_MODEL_URL": "http://127.0.0.1:19000/v1",
            "SYNAPSE_MODEL": "local-fixture",
        })
        env_fixture.start()
        self.addCleanup(env_fixture.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")

    def test_stale_worker_cannot_overwrite_recovered_and_reassigned_task(self):
        task = self.engine.submit({"project": "Lease", "kind": "code", "prompt": "Compute checksum"})
        claimed_a = self.engine.claim()
        self.assertEqual(claimed_a["fencing_token"], 1)

        # Simulate Worker A stuck in models.generate while recovery requeues task and Worker B claims it
        claimed_b_holder = {}

        def stale_worker_a_generate(t_arg, parent_fb, provider):
            # Recovery moves interrupted running task back to queued; Worker B claims with fencing_token=2
            rec = self.engine.recover(interrupted_action="queued")
            self.assertIn(task["id"], rec["recovered_ids"])
            self.engine._release_task_slot(claimed_a)
            claimed_b = self.engine.claim()
            self.assertIsNotNone(claimed_b)
            self.assertEqual(claimed_b["id"], task["id"])
            self.assertEqual(claimed_b["fencing_token"], 2)
            claimed_b_holder["task"] = claimed_b
            return _gen_resp("STALE_OUTPUT_FROM_A", tokens=99, ms=500)

        with patch("synapse_core.providers.adapter.generate", side_effect=stale_worker_a_generate):
            self.engine.execute(claimed_a)

        # Verify stale Worker A did NOT overwrite the task!
        with self.engine.connect() as db:
            row = dict(db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone())
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["fencing_token"], 2)
        self.assertEqual(row["output"], "")
        events = self.engine.recent_events(task_id=task["id"])
        self.assertTrue(any(ev["event_type"] == "[FENCING_BLOCKED]" for ev in events))

        # Verify stale exception path ALSO cannot clobber Worker B's lease
        stale_copy = dict(claimed_a, _slot_held=False)
        with patch("synapse_core.providers.adapter.generate", side_effect=RuntimeError("stale crash")):
            self.engine._execute_and_release(stale_copy)
        with self.engine.connect() as db:
            row_after_err = dict(db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone())
        self.assertEqual(row_after_err["status"], "running")
        self.assertEqual(row_after_err["error"], "")

        # Now fresh Worker B (fencing_token=2) completes cleanly
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("FRESH_OUTPUT_FROM_B", tokens=42, ms=80)):
            self.engine.execute(claimed_b_holder["task"])
        with self.engine.connect() as db:
            final_row = dict(db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone())
        self.assertEqual(final_row["status"], "review")
        self.assertEqual(final_row["output"], "FRESH_OUTPUT_FROM_B")
        self.assertEqual(final_row["fencing_token"], 2)


class V2SolverEscalationAndExperienceTests(unittest.TestCase):
    def setUp(self):
        env_fixture = patch.object(os, "environ", {
            **os.environ,
            "SYNAPSE_MODEL_URL": "http://127.0.0.1:19000/v1",
            "SYNAPSE_MODEL": "local-fixture",
        })
        env_fixture.start()
        self.addCleanup(env_fixture.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"mode": "rules", "strategy_mode": "BALANCED"})

    def test_multi_strategy_retry_preserves_system_prefix_escalates_with_unblocks_and_resolves(self):
        shared_ctx = "--- 文件: core.py ---\ndef calc(x):\n    return x + 1\n"
        t1 = self.engine.submit({
            "project": "SolverDemo",
            "kind": "fix",
            "prompt": "修复 calc 边界条件",
            "context": shared_ctx,
            "write_files": ["core.py"],
            "checks": "def calc",
        })
        # Create 2 transitive downstream dependents: t1 -> down1 -> down2
        down1 = self.engine.submit({
            "project": "SolverDemo",
            "kind": "code",
            "prompt": "下游步骤 1",
            "depends_on": [t1["id"]],
        })
        down2 = self.engine.submit({
            "project": "SolverDemo",
            "kind": "code",
            "prompt": "下游步骤 2",
            "depends_on": [down1["id"]],
        })
        # Also create an independent task with 0 downstream blockers for priority sorting check
        solo = self.engine.submit({
            "project": "SolverDemo",
            "kind": "fix",
            "prompt": "独立无下游阻塞任务",
            "write_files": ["other.py"],
            "checks": "REQUIRED_SOLO",
        })

        # Capture composed messages for attempt 1 (direct) vs attempt 2 (debug_loop)
        captured_messages = []

        def capture_generate(task_arg, parent_fb, provider):
            msgs = prompt_builder.compose_messages(
                task_arg, prompt_builder.GUIDES, memory=task_arg.get("_memory") or "", parent_feedback=parent_fb, layered=True
            )
            captured_messages.append((task_arg.get("strategy"), msgs))
            return _gen_resp("AssertionError: failed attempt 1", tokens=30, ms=50, error="AssertionError: expected 2 got 1")

        # Attempt 1 on t1 fails
        with patch("synapse_core.providers.adapter.generate", side_effect=capture_generate):
            c1 = self.engine.claim()
            self.assertEqual(c1["id"], t1["id"])
            self.engine.execute(c1)

        # Solve attempt 1 -> retry with debug_loop (attempt_no=2)
        s1 = self.engine.action(t1["id"], "solve", {})
        self.assertEqual(s1["solver_action"], "retry")
        self.assertEqual(s1["strategy"], "debug_loop")
        self.assertEqual(s1["attempt_no"], 2)
        t2_id = s1["id"]
        self.assertEqual(s1["parent"], t1["id"])

        # Pause solo so t2 is claimed next
        paused_solo = self.engine.action(solo["id"], "pause", {"reason": "先让重试链执行"})
        self.assertEqual(paused_solo["status"], "paused")

        # Attempt 2 on t2 fails with a distinct error (progress, no loop)
        def capture_generate_2(task_arg, parent_fb, provider):
            msgs = prompt_builder.compose_messages(
                task_arg, prompt_builder.GUIDES, memory=task_arg.get("_memory") or "", parent_feedback=parent_fb, layered=True
            )
            captured_messages.append((task_arg.get("strategy"), msgs))
            return _gen_resp("ValueError: edge case", tokens=35, ms=60, error="ValueError: negative input")

        with patch("synapse_core.providers.adapter.generate", side_effect=capture_generate_2):
            c2 = self.engine.claim()
            self.assertEqual(c2["id"], t2_id)
            self.engine.execute(c2)

        # Assert KV Prefix Cache invariant: system message is byte-for-byte identical between direct & debug_loop!
        self.assertEqual(len(captured_messages), 2)
        self.assertEqual(captured_messages[0][0], "direct")
        self.assertEqual(captured_messages[1][0], "debug_loop")
        self.assertEqual(captured_messages[0][1][0], captured_messages[1][1][0])
        self.assertIn("报错定向修复", captured_messages[1][1][1]["content"])

        # Solve attempt 2 -> retry with plan_first (attempt_no=3)
        s2 = self.engine.action(t2_id, "solve", {})
        self.assertEqual(s2["solver_action"], "retry")
        self.assertEqual(s2["strategy"], "plan_first")
        self.assertEqual(s2["attempt_no"], 3)
        t3_id = s2["id"]

        # Attempt 3 fails -> reaches BALANCED cap (3/3)
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("still failing", error="RuntimeError: overflow")):
            c3 = self.engine.claim()
            self.assertEqual(c3["id"], t3_id)
            self.engine.execute(c3)

        # Solve attempt 3 -> escalates with unblocks_count == 2!
        s3 = self.engine.action(t3_id, "solve", {})
        self.assertEqual(s3["solver_action"], "escalate")
        self.assertEqual(s3["status"], "escalated")
        self.assertEqual(s3["unblocks_count"], 2)
        self.assertEqual(s3["downstream_task_ids"], [down1["id"], down2["id"]])
        esc_main = s3["escalation"]
        self.assertEqual(esc_main["status"], "open")
        self.assertEqual(esc_main["unblocks_count"], 2)
        self.assertIn(t1["id"], esc_main["task_ids"])
        self.assertIn(t3_id, esc_main["task_ids"])
        self.assertGreaterEqual(len(esc_main["report"]["progression"]), 3)

        # Resume solo, fail it with FAST mode (cap=1) to create a lower-priority escalation (unblocks_count=0)
        resumed_solo = self.engine.action(solo["id"], "resume", {"reason": "恢复执行"})
        self.assertEqual(resumed_solo["status"], "queued")
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("bad solo")):
            self.engine.execute(self.engine.claim())
        s_solo = self.engine.action(solo["id"], "solve", {"strategy_mode": "FAST"})
        self.assertEqual(s_solo["solver_action"], "escalate")
        self.assertEqual(s_solo["unblocks_count"], 0)

        # Verify list_escalations sorts highest unblocks_count first!
        open_escs = self.engine.list_escalations(status="open")
        self.assertEqual(len(open_escs), 2)
        self.assertEqual(open_escs[0]["id"], esc_main["id"])
        self.assertEqual(open_escs[0]["unblocks_count"], 2)
        self.assertEqual(open_escs[1]["unblocks_count"], 0)

        # Verify state() exposes V2 fields
        st = self.engine.state()
        self.assertEqual(st["strategy_mode"], "BALANCED")
        self.assertEqual(st["escalations_open"], 2)
        self.assertEqual(st["solver"]["open_escalations"], 2)
        self.assertIn("ready_count", st["buffer"])
        self.assertTrue(len(st["events"]) > 0)

        # Resolve main escalation & resume escalated tasks
        resolved = self.engine.resolve_escalation(esc_main["id"], "使用 Decimal 替代 float", resume_tasks=True)
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["resolution"], "使用 Decimal 替代 float")
        with self.engine.connect() as db:
            t3_status = db.execute("SELECT status FROM tasks WHERE id=?", (t3_id,)).fetchone()["status"]
        self.assertEqual(t3_status, "queued")

    def test_needs_decomposition_signal_experience_reuse_and_pass_reject_events(self):
        # 1a. NEEDS_DECOMPOSITION detection in _execute_body auto-splits into DAG subtasks
        t_big = self.engine.submit({
            "project": "DecompProj",
            "kind": "code",
            "prompt": "一次性重写全部 10 个子系统",
        })
        decomp_out = "NEEDS_DECOMPOSITION: 范围过大\n1. 先拆核心接口\n2. 再拆实现模块"
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp(decomp_out)):
            self.engine.execute(self.engine.claim())
        with self.engine.connect() as db:
            big_row = dict(db.execute("SELECT * FROM tasks WHERE id=?", (t_big["id"],)).fetchone())
            children = [
                dict(r) for r in db.execute(
                    "SELECT * FROM tasks WHERE parent=? ORDER BY id ASC", (t_big["id"],)
                ).fetchall()
            ]
        self.assertIn("NEEDS_DECOMPOSITION", big_row["reason"])
        self.assertEqual(big_row["status"], "paused")
        self.assertEqual(len(children), 2)
        self.assertEqual(json.loads(children[1]["depends_on"]), [children[0]["id"]])
        evs = self.engine.recent_events(task_id=t_big["id"])
        self.assertTrue(any(e["event_type"] == "[DECOMPOSE]" for e in evs))
        self.assertTrue(any(e["event_type"] == "[AUTO_SPLIT]" for e in evs))

        # 1b. When auto_split_enabled=False, solve falls back cleanly to escalation
        with self.engine.connect(True) as db:
            for ch in children:
                db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (ch["id"],))
        self.engine.auto_split_enabled = False
        try:
            t_no_split = self.engine.submit({
                "project": "DecompProj",
                "kind": "code",
                "prompt": "禁止拆分时应回退升级的大任务",
            })
            with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp(decomp_out)):
                self.engine.execute(self.engine.claim())
            res_decomp = self.engine.action(t_no_split["id"], "solve", {})
            self.assertEqual(res_decomp["solver_action"], "escalate")
            self.assertEqual(res_decomp["status"], "escalated")
            self.assertEqual(res_decomp["escalation"]["status"], "open")
        finally:
            self.engine.auto_split_enabled = True

        # 2. Fail attempt 1 -> reject -> solve (debug_loop) -> approve -> records experience & [PASS]/[REJECT] events
        t_fix = self.engine.submit({
            "project": "ExpProj",
            "kind": "fix",
            "prompt": "修复除零异常",
            "checks": "def safe_div",
        })
        claimed_fix = self.engine.claim()
        self.assertEqual(claimed_fix["id"], t_fix["id"])
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("def safe_div(a,b): return a/b")):
            self.engine.execute(claimed_fix)
        self.engine.action(t_fix["id"], "reject", {"evidence": "AssertionError: ZeroDivisionError not caught"})
        rej_evs = self.engine.recent_events(task_id=t_fix["id"])
        self.assertTrue(any(e["event_type"] == "[REJECT]" for e in rej_evs))

        s_retry = self.engine.action(t_fix["id"], "solve", {})
        self.assertEqual(s_retry["solver_action"], "retry")
        self.assertEqual(s_retry["strategy"], "debug_loop")
        child_id = s_retry["id"]
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("def safe_div(a,b): return 0 if b==0 else a/b")):
            self.engine.execute(self.engine.claim())
        self.engine.action(child_id, "approve", {"evidence": "All unit tests passed"})

        pass_evs = self.engine.recent_events(task_id=child_id)
        self.assertTrue(any(e["event_type"] == "[PASS]" for e in pass_evs))
        with self.engine.connect() as db:
            exp = solver.lookup_experience(db, "ExpProj", "fix", "assertion")
        self.assertIsNotNone(exp)
        self.assertEqual(exp["strategy"], "debug_loop")
        self.assertGreaterEqual(exp["successes"], 1)

    def test_loop_guard_triggers_across_retry_chain_and_records_analytics(self):
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"strategy_mode": "LOCAL_FIRST"})
        t1 = self.engine.submit({
            "project": "LoopProj",
            "kind": "fix",
            "prompt": "修复死循环问题",
            "write_files": ["loop.py"],
        })
        # Attempt 1 fails
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("same broken output", error="AssertionError: same fail")):
            self.engine.execute(self.engine.claim())
        s1 = self.engine.action(t1["id"], "solve", {})
        self.assertEqual(s1["solver_action"], "retry")
        self.assertEqual(s1["strategy"], "debug_loop")

        # Attempt 2 returns exact same output & error -> Loop Guard MUST trigger before LOCAL_FIRST cap (5)!
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("same broken output", error="AssertionError: same fail")):
            self.engine.execute(self.engine.claim())
        s2 = self.engine.action(s1["id"], "solve", {})
        self.assertEqual(s2["solver_action"], "escalate")
        self.assertTrue(s2["progress"]["loop_detected"])
        self.assertEqual(s2["status"], "escalated")

        evs = self.engine.recent_events(task_id=s1["id"])
        self.assertTrue(any(e["event_type"] == "[LOOP_GUARD]" for e in evs))
        ana = self.engine.analytics({"project": "LoopProj"})
        self.assertGreaterEqual(ana["solver"]["loop_guard_triggers"], 1)
        # Single local escalation must count as exactly 1 high_end_ai_call (never double-counted!)
        he = ana["overview"]["high_end_ai_calls"]
        self.assertEqual(he["value"], 1)
        self.assertEqual(he["escalations"], 1)
        self.assertEqual(he["remote_worker_calls"], 0)
        self.assertEqual(he["telemetry_flagged_calls"], 0)


class V2PlannerAdrRecoveryAndHttpCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "tasks.sqlite3"
        self.engine = Engine(self.db_path)
        self.addCleanup(self.engine.stop)
        with self.engine.connect(True) as db:
            providers.change(db, "select", {"mode": "rules"})

    def _start_http_server(self):
        p = patch.object(synapse.Handler, "log_message", lambda *a, **kw: None)
        p.start()
        self.addCleanup(p.stop)
        server = synapse.LocalServer(("127.0.0.1", 0), synapse.Handler)
        server.engine = self.engine
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        return f"http://127.0.0.1:{port}"

    def test_blueprint_dag_buffer_replenish_adr_recovery_invalidation(self):
        bp = {
            "project": "PlanProj",
            "version": "v2.0",
            "level": "L2",
            "title": "订单引擎重构",
            "architecture": "分层事件总线",
            "risk_map": {"protected_paths": ["tests/*"]},
            "tasks": [
                {
                    "ref": "T1",
                    "title": "定义接口",
                    "prompt": "定义订单接口",
                    "kind": "code",
                    "write_files": ["order_api.py"],
                },
                {
                    "ref": "T2",
                    "title": "实现服务",
                    "prompt": "实现订单服务",
                    "kind": "code",
                    "read_files": ["order_api.py"],
                    "write_files": ["order_svc.py"],
                    "depends_on_refs": ["T1"],
                },
                {
                    "ref": "T3",
                    "title": "集成回归",
                    "prompt": "验证订单集成",
                    "kind": "review",
                    "read_files": ["order_svc.py"],
                    "depends_on_refs": ["T2"],
                },
            ],
        }
        imp = self.engine.import_plan(bp)
        self.assertEqual(len(imp["created_ids"]), 3)
        t1_id = imp["ref_to_id"]["T1"]
        t2_id = imp["ref_to_id"]["T2"]
        t3_id = imp["ref_to_id"]["T3"]

        # Buffer: 1 ready (T1), 2 blocked (T2, T3) -> needs replenish (1 < 3)
        buf = self.engine.buffer_status(project="PlanProj")
        self.assertEqual(buf["ready_count"], 1)
        self.assertEqual(buf["blocked_count"], 2)
        self.assertTrue(buf["needs_replenish"])

        rep1 = self.engine.replenish_plan("PlanProj")
        self.assertTrue(rep1["needed"])
        self.assertIsNotNone(rep1["request"])
        self.assertTrue(rep1["request"]["created_new"])
        rep2 = self.engine.replenish_plan("PlanProj")
        self.assertFalse(rep2["request"]["created_new"])
        self.assertEqual(rep2["request"]["id"], rep1["request"]["id"])

        # Architecture-Change Invalidation: changing order_api.py affects T1, T2, T3 transitively!
        unrelated = self.engine.submit({
            "project": "PlanProj",
            "kind": "docs",
            "prompt": "更新 README",
            "read_files": ["README.md"],
        })
        dry = self.engine.invalidate(["order_api.py"], apply=False, project="PlanProj")
        self.assertEqual(dry["affected_ids"], sorted([t1_id, t2_id, t3_id]))
        self.assertEqual(dry["applied_ids"], [])
        self.assertEqual(dry["unaffected_count"], 1)

        applied = self.engine.invalidate(["order_api.py"], apply=True, project="PlanProj")
        self.assertEqual(applied["applied_ids"], sorted([t1_id, t2_id, t3_id]))
        with self.engine.connect() as db:
            st_t1 = db.execute("SELECT status FROM tasks WHERE id=?", (t1_id,)).fetchone()["status"]
            st_un = db.execute("SELECT status FROM tasks WHERE id=?", (unrelated["id"],)).fetchone()["status"]
        self.assertEqual(st_t1, "paused")
        self.assertEqual(st_un, "queued")

        # ADR CRUD
        adr1 = self.engine.add_adr({
            "project": "PlanProj",
            "version": "v2.0",
            "title": "采用 SQLite WAL",
            "decision": "统一使用本地 SQLite WAL",
            "rationale": "零运维且支持并发读",
            "alternatives": "PostgreSQL",
            "revisit_when": "单机 QPS > 5000",
        })
        self.assertEqual(adr1["project"], "PlanProj")
        self.assertEqual(len(self.engine.list_adrs(project="PlanProj")), 1)
        self.assertEqual(len(self.engine.list_adrs(project="OtherProj")), 0)

        # Recovery: create orphan worktree + interrupted running task + duplicate submission
        wt_dir = Path(self.temp.name) / "worktrees"
        orphan = wt_dir / "task-9999"
        orphan.mkdir(parents=True)
        (orphan / "stale.txt").write_text("orphan", encoding="utf-8")
        # Claim unrelated so it is 'running', plus add duplicate submission
        self.engine.submit({"project": "PlanProj", "kind": "docs", "prompt": "更新 README", "read_files": ["README.md"]})
        running_t = self.engine.claim()
        self.assertEqual(running_t["id"], unrelated["id"])

        rec = self.engine.recover(prune_orphans=True)
        self.assertTrue(rec["ok"])
        self.assertIn(unrelated["id"], rec["recovered_ids"])
        self.assertEqual(len(rec["orphan_worktrees"]), 1)
        self.assertTrue(rec["orphan_worktrees"][0]["pruned"])
        self.assertFalse(orphan.exists())
        self.assertEqual(len(rec["duplicate_submissions"]), 1)

    def test_http_endpoints_analytics_export_and_cli_subcommands(self):
        # Start telemetry collector (like real serve()) and execute a task containing a secret in prompt
        self.engine.telemetry.start()
        t1 = self.engine.submit({
            "project": "ApiProj",
            "kind": "code",
            "prompt": "使用 token sk-secret1234567890abcdef 测试脱敏",
            "title": "脱敏与统计测试",
        })
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp(
            "def f(): return 1", tokens=100, ms=200, prompt_tokens=60, cached_tokens=30
        )):
            self.engine.execute(self.engine.claim())
        self.engine.action(t1["id"], "approve", {"evidence": "verified ok"})

        base_url = self._start_http_server()

        # Cross-origin request must be blocked with 403
        with self.assertRaises(HTTPError) as ctx:
            _http_call(base_url, "/api/analytics", headers={"Origin": "http://evil.example"})
        self.assertEqual(ctx.exception.code, 403)

        # GET /api/analytics with filters
        status, raw, _ = _http_call(base_url, "/api/analytics?project=ApiProj&days=7&kind=code")
        self.assertEqual(status, 200)
        ana = json.loads(raw.decode("utf-8"))
        self.assertEqual(ana["overview"]["passed"], 1)
        self.assertEqual(ana["caching"]["kv_prefix_cache"]["cached_tokens"], 30)
        self.assertIsNone(ana["cost_and_budget"]["api_cost_usd"])
        self.assertNotIn("sk-secret1234567890abcdef", raw.decode("utf-8"))

        # GET /api/analytics/export?format=json
        status, raw_json, hdrs_json = _http_call(base_url, "/api/analytics/export?format=json&project=ApiProj")
        self.assertEqual(status, 200)
        self.assertIn("attachment; filename=", hdrs_json.get("Content-Disposition", ""))
        self.assertTrue(hdrs_json.get("Content-Type", "").startswith("application/json"))
        exported_json = json.loads(raw_json.decode("utf-8"))
        self.assertIn("analytics", exported_json)
        self.assertNotIn("sk-secret1234567890abcdef", raw_json.decode("utf-8"))

        # GET /api/analytics/export?format=csv (UTF-8 BOM + RFC-4180)
        status, raw_csv, hdrs_csv = _http_call(base_url, "/api/analytics/export?format=csv&project=ApiProj")
        self.assertEqual(status, 200)
        self.assertIn("attachment; filename=", hdrs_csv.get("Content-Disposition", ""))
        self.assertTrue(hdrs_csv.get("Content-Type", "").startswith("text/csv"))
        self.assertTrue(raw_csv.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.DictReader(io.StringIO(raw_csv.decode("utf-8-sig"))))
        self.assertTrue(any(r["record_type"] == "task" and r["project"] == "ApiProj" for r in rows))
        self.assertNotIn("sk-secret1234567890abcdef", raw_csv.decode("utf-8-sig"))

        # Verify client.py CLI subcommands against live HTTP server
        def run_cli(*argv):
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                code = client.main(list(argv), base_url)
            return code, buf_out.getvalue(), buf_err.getvalue()

        # 1. analytics + export to file
        out_csv = Path(self.temp.name) / "export.csv"
        out_json = Path(self.temp.name) / "export.json"
        code, out, err = run_cli("analytics", "--project", "ApiProj", "--days", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["overview"]["passed"], 1)

        code, out, err = run_cli("analytics", "--export", "csv", "--out", str(out_csv))
        self.assertEqual(code, 0, err)
        self.assertTrue(out_csv.read_bytes().startswith(b"\xef\xbb\xbf"))

        code, out, err = run_cli("analytics", "--export", "json", "--out", str(out_json))
        self.assertEqual(code, 0, err)
        self.assertIn("analytics", json.loads(out_json.read_text(encoding="utf-8")))

        # 2. plan import, list, buffer, replenish
        bp_file = Path(self.temp.name) / "bp.json"
        bp_file.write_text(json.dumps({
            "project": "CliProj",
            "version": "v1.0",
            "level": "L1",
            "title": "CLI 蓝图",
            "tasks": [
                {"ref": "A", "title": "步 A", "prompt": "实现 A", "write_files": ["a.py"]},
                {"ref": "B", "title": "步 B", "prompt": "实现 B", "depends_on_refs": ["A"]},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        code, out, err = run_cli("plan", "import", str(bp_file))
        self.assertEqual(code, 0, err)
        imp_data = json.loads(out)
        task_a_id = imp_data["ref_to_id"]["A"]

        code, out, err = run_cli("plan", "list", "--project", "CliProj")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)["plans"]), 1)

        code, out, err = run_cli("plan", "buffer", "--project", "CliProj")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["ready_count"], 1)

        code, out, err = run_cli("plan", "replenish", "--project", "CliProj")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["needed"])

        # 3. pause, resume, invalidate, recover
        code, out, err = run_cli("pause", str(task_a_id), "--reason", "等待确认")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "paused")

        code, out, err = run_cli("resume", str(task_a_id))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "queued")

        code, out, err = run_cli("invalidate", "--file", "a.py", "--project", "CliProj")
        self.assertEqual(code, 0, err)
        self.assertIn(task_a_id, json.loads(out)["affected_ids"])

        code, out, err = run_cli("recover", "--prune-orphans")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["ok"])

        # 4. adr add & list
        code, out, err = run_cli("adr", "add", "--project", "CliProj", "--title", "无外部依赖", "--decision", "仅使用标准库")
        self.assertEqual(code, 0, err)
        code, out, err = run_cli("adr", "list", "--project", "CliProj")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)["adrs"]), 1)

        # 5. solve -> escalate (FAST mode cap=1) -> escalations list & resolve
        with patch("synapse_core.providers.adapter.generate", return_value=_gen_resp("broken", error="RuntimeError: boom")):
            self.engine.execute(self.engine.claim())
        code, out, err = run_cli("solve", str(task_a_id), "--mode", "FAST")
        self.assertEqual(code, 0, err)
        solve_res = json.loads(out)
        self.assertEqual(solve_res["solver_action"], "escalate")
        esc_id = solve_res["escalation"]["id"]

        code, out, err = run_cli("escalations", "list", "--status", "open")
        self.assertEqual(code, 0, err)
        self.assertTrue(any(e["id"] == esc_id for e in json.loads(out)["escalations"]))

        code, out, err = run_cli("escalations", "resolve", str(esc_id), "--resolution", "已修复根因", "--resume-tasks")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "resolved")

        # 6. GET /api/events
        status, raw_ev, _ = _http_call(base_url, "/api/events?limit=20")
        self.assertEqual(status, 200)
        ev_types = {e["event_type"] for e in json.loads(raw_ev.decode("utf-8"))["events"]}
        self.assertIn("[PASS]", ev_types)
        self.assertIn("[ESCALATE]", ev_types)
        self.assertIn("[RESOLVE]", ev_types)

    def test_http_providers_select_and_error_status_codes(self):
        base_url = self._start_http_server()

        # Update V2 provider settings over HTTP
        status, raw, _ = _http_call(base_url, "/api/providers/select", {
            "strategy_mode": "FAST",
            "local_only_projects": ["TopSecret"],
            "high_end_daily_budget": 12,
        })
        self.assertEqual(status, 200)
        pub = json.loads(raw.decode("utf-8"))
        self.assertEqual(pub["strategy_mode"], "FAST")
        self.assertEqual(pub["local_only_projects"], ["TopSecret"])
        self.assertEqual(pub["high_end_daily_budget"], 12)

        # Verify GET /api/state reflects updated settings
        status, raw_st, _ = _http_call(base_url, "/api/state")
        self.assertEqual(status, 200)
        st = json.loads(raw_st.decode("utf-8"))
        self.assertEqual(st["strategy_mode"], "FAST")
        self.assertEqual(st["local_only_projects"], ["TopSecret"])

        # 400 on invalid strategy_mode
        with self.assertRaises(HTTPError) as ctx_mode:
            _http_call(base_url, "/api/providers/select", {"strategy_mode": "INVALID"})
        self.assertEqual(ctx_mode.exception.code, 400)

        # 400 on invalid analytics days param
        with self.assertRaises(HTTPError) as ctx_days:
            _http_call(base_url, "/api/analytics?days=notanint")
        self.assertEqual(ctx_days.exception.code, 400)

        # 404 on unknown escalation ID
        with self.assertRaises(HTTPError) as ctx_esc:
            _http_call(base_url, "/api/escalations/99999/resolve", {"resolution": "none"})
        self.assertEqual(ctx_esc.exception.code, 404)

    def test_legacy_db_schema_migration_and_async_telemetry_lifecycle(self):
        legacy_db = Path(self.temp.name) / "legacy.sqlite3"
        conn = sqlite3.connect(legacy_db)
        with conn:
            conn.execute("""
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY, title TEXT, prompt TEXT, project TEXT,
                    kind TEXT, effort TEXT, selected TEXT DEFAULT '', model TEXT,
                    status TEXT DEFAULT 'queued', created TEXT, updated TEXT,
                    ms INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
                    output TEXT DEFAULT '', error TEXT DEFAULT '', reason TEXT DEFAULT '',
                    checks TEXT, lab INTEGER, parent INTEGER,
                    evidence TEXT DEFAULT '', scored INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                INSERT INTO tasks (title, prompt, project, kind, effort, model, status, created, updated, lab)
                VALUES ('Old Task', 'Legacy prompt', 'OldProj', 'code', 'low', 'neutrino-2', 'passed',
                        '2026-01-01T00:00:00.000+00:00', '2026-01-01T00:00:01.000+00:00', 0)
            """)
        conn.close()

        migrated = Engine(legacy_db)
        self.addCleanup(migrated.stop)
        with migrated.connect() as db:
            cols = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
            self.assertTrue({"fencing_token", "strategy", "attempt_no", "arch_version"}.issubset(cols))
            tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"adrs", "attempts", "escalations", "plans", "telemetry_records"}.issubset(tables))
            providers.change(db, "select", {"mode": "rules"})

        st = migrated.state()
        self.assertEqual(len(st["tasks"]), 1)
        self.assertEqual(st["tasks"][0]["strategy"], "direct")
        self.assertEqual(st["tasks"][0]["attempt_no"], 1)
        self.assertEqual(st["tasks"][0]["fencing_token"], 0)
        self.assertEqual(st["tasks"][0]["arch_version"], "v1")

        # Start real background engine + TelemetryCollector, execute a task, and cleanly stop/flush
        done_ev = threading.Event()

        def fake_gen(task_arg, fb, prov):
            done_ev.set()
            return _gen_resp("async ok", tokens=50, ms=25)

        with patch("synapse_core.providers.discovery.discover", return_value=dict(
            id="neutrino-2", url="http://127.0.0.1:19000/v1", online=True, context=16384, error="", revision="local", effort=True
        )), patch("synapse_core.providers.discovery.judge_online", return_value=False), patch("synapse_core.providers.adapter.generate", side_effect=fake_gen):
            migrated.start()
            self.assertTrue(migrated.telemetry.stats()["running"])
            new_t = migrated.submit({"project": "OldProj", "kind": "code", "prompt": "Async telemetry task"})
            self.assertTrue(done_ev.wait(timeout=5))
            migrated.stop(timeout=5)
            self.assertFalse(migrated.telemetry.stats()["running"])

        with migrated.connect() as db:
            tel_rows = db.execute("SELECT * FROM telemetry_records WHERE task_id=?", (new_t["id"],)).fetchall()
        self.assertGreaterEqual(len(tel_rows), 1)


if __name__ == "__main__":
    unittest.main()
