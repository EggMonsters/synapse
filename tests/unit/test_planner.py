"""Deterministic unit tests for Synapse V2 planner.py."""

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import synapse_core.context as context_assembler
import synapse_core.storage.task_repository as engine
import synapse_core.solver.planner as planner
import synapse_core.verification.gates as quality_gates
from synapse_core.core.engine import Engine


def _sample_blueprint(**overrides):
    bp = {
        "project": "Alpha",
        "version": "v1.0",
        "level": "L2",
        "title": "认证与计费模块实现",
        "architecture": {"modules": ["auth", "billing"], "api": "v2"},
        "risk_map": {"protected_paths": ["auth/*", "db/schema.sql"]},
        "tasks": [
            {
                "ref": "T3",
                "title": "集成认证和计费入口",
                "prompt": "将认证中间件接入计费接口并补充单测",
                "kind": "code",
                "effort": "medium",
                "priority": 2,
                "read_files": ["auth/token.py", "billing/ledger.py"],
                "write_files": ["api/routes.py"],
                "target_function": "register_routes",
                "checks": ["def register_routes", "verify_token"],
                "test_command": "python -m unittest test_routes -v",
                "depends_on_refs": ["T1", "T2"],
            },
            {
                "ref": "T1",
                "title": "实现令牌校验工具",
                "prompt": "实现 JWT 校验函数 verify_token",
                "kind": "code",
                "effort": "low",
                "priority": 3,
                "write_files": ["core/token.py"],
                "checks": "def verify_token",
            },
            {
                "ref": "T2",
                "title": "实现账本记录器",
                "prompt": "实现计费账本写入逻辑",
                "kind": "code",
                "effort": "low",
                "priority": 1,
                "write_files": ["billing/ledger.py"],
                "depends_on_refs": ["T1"],
            },
        ],
    }
    bp.update(overrides)
    return bp


class BlueprintValidationTests(unittest.TestCase):
    def test_valid_out_of_order_dag_and_non_mutation(self):
        bp = _sample_blueprint()
        snapshot = copy.deepcopy(bp)

        res = planner.validate_blueprint(bp)
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["order"], ["T1", "T2", "T3"])
        # T1 writes core/token.py, T2 depends on T1 and writes billing/ledger.py,
        # T3 depends on T1 & T2 -> no unordered write conflict and no risk_map hit
        self.assertEqual(res["warnings"], [])
        self.assertEqual(bp, snapshot)

    def test_required_fields_and_invalid_values_rejected(self):
        res_not_dict = planner.validate_blueprint(["not", "a", "dict"])
        self.assertFalse(res_not_dict["ok"])
        self.assertEqual(res_not_dict["order"], [])

        bad = {
            "project": "",
            "version": "   ",
            "level": "L9",
            "title": None,
            "tasks": [
                {
                    "ref": "A",
                    "title": "",
                    "prompt": "",
                    "kind": "deploy",
                    "effort": "ultra",
                    "priority": True,  # bool must be rejected even though isinstance(True, int)
                    "risk": "extreme",
                },
                {
                    "ref": "A",  # duplicate ref
                    "title": "Valid",
                    "prompt": "Do work",
                    "priority": 99,
                    "depends_on_refs": ["UNKNOWN_REF"],
                },
            ],
        }
        res = planner.validate_blueprint(bad)
        self.assertFalse(res["ok"])
        self.assertEqual(res["order"], [])
        joined = "\n".join(res["errors"])
        self.assertIn("project", joined)
        self.assertIn("version", joined)
        self.assertIn("level", joined)
        self.assertIn("title", joined)
        self.assertIn("kind", joined)
        self.assertIn("effort", joined)
        self.assertIn("priority", joined)
        self.assertIn("risk", joined)
        self.assertIn("重复的任务 ref：A", joined)

    def test_unknown_ref_and_duplicate_dep_entry(self):
        bp_unknown = _sample_blueprint(tasks=[
            {"ref": "T1", "title": "A", "prompt": "p", "depends_on_refs": ["NO_SUCH"]},
        ])
        res = planner.validate_blueprint(bp_unknown)
        self.assertFalse(res["ok"])
        self.assertTrue(any("NO_SUCH" in e for e in res["errors"]))

        # Duplicate ref inside same task's depends_on_refs must NOT trigger false cycle
        bp_dup_dep = _sample_blueprint(tasks=[
            {"ref": "T1", "title": "A", "prompt": "p1"},
            {"ref": "T2", "title": "B", "prompt": "p2", "depends_on_refs": ["T1", "T1"]},
        ])
        res2 = planner.validate_blueprint(bp_dup_dep)
        self.assertTrue(res2["ok"], res2["errors"])
        self.assertEqual(res2["order"], ["T1", "T2"])

    def test_cycle_detection_rejects_self_two_node_three_node_and_partial_cycles(self):
        # Self-cycle
        bp_self = _sample_blueprint(tasks=[
            {"ref": "A", "title": "Self", "prompt": "p", "depends_on_refs": ["A"]},
        ])
        r_self = planner.validate_blueprint(bp_self)
        self.assertFalse(r_self["ok"])
        self.assertEqual(r_self["order"], [])
        self.assertTrue(any("自身" in e for e in r_self["errors"]))

        # 2-node cycle A <-> B
        bp_two = _sample_blueprint(tasks=[
            {"ref": "A", "title": "A", "prompt": "p", "depends_on_refs": ["B"]},
            {"ref": "B", "title": "B", "prompt": "p", "depends_on_refs": ["A"]},
        ])
        r_two = planner.validate_blueprint(bp_two)
        self.assertFalse(r_two["ok"])
        self.assertEqual(r_two["order"], [])
        self.assertTrue(any("环检测" in e for e in r_two["errors"]))

        # 3-node cycle with acyclic stem + unrelated acyclic node
        bp_three = _sample_blueprint(tasks=[
            {"ref": "OK", "title": "Independent", "prompt": "p"},
            {"ref": "STEM", "title": "Stem", "prompt": "p", "depends_on_refs": ["A"]},
            {"ref": "A", "title": "A", "prompt": "p", "depends_on_refs": ["B"]},
            {"ref": "B", "title": "B", "prompt": "p", "depends_on_refs": ["C"]},
            {"ref": "C", "title": "C", "prompt": "p", "depends_on_refs": ["A"]},
        ])
        r_three = planner.validate_blueprint(bp_three)
        self.assertFalse(r_three["ok"])
        self.assertEqual(r_three["order"], [])
        cycle_err = next(e for e in r_three["errors"] if "环检测" in e)
        self.assertIn("A -> B -> C -> A", cycle_err)
        self.assertNotIn("STEM", cycle_err)

    def test_diamond_dag_is_valid_and_deterministic(self):
        bp = _sample_blueprint(tasks=[
            {"ref": "D", "title": "Join", "prompt": "p", "depends_on_refs": ["B", "C"]},
            {"ref": "C", "title": "Right", "prompt": "p", "depends_on_refs": ["A"]},
            {"ref": "B", "title": "Left", "prompt": "p", "depends_on_refs": ["A"]},
            {"ref": "A", "title": "Root", "prompt": "p"},
        ])
        res = planner.validate_blueprint(bp)
        self.assertTrue(res["ok"])
        self.assertEqual(res["order"][0], "A")
        self.assertEqual(res["order"][-1], "D")
        self.assertEqual(set(res["order"]), {"A", "B", "C", "D"})
        # Repeat calls produce identical order
        self.assertEqual(res["order"], planner.validate_blueprint(bp)["order"])

    def test_write_conflict_and_risk_map_warnings(self):
        bp = _sample_blueprint(
            risk_map={
                "protected_paths": ["auth/*", "db/schema.sql"],
                "engine.py": "critical",
                "utils/safe.py": "low",
                "docs/readme.md": {"protected": False},
            },
            tasks=[
                {
                    "ref": "T1",
                    "title": "修改登录",
                    "prompt": "修改认证逻辑",
                    "write_files": ["auth\\login.py", "shared.py"],
                },
                {
                    "ref": "T2",
                    "title": "并行修改共享文件",
                    "prompt": "也修改 shared.py 和 engine.py",
                    "read_files": ["auth/login.py"],
                    "write_files": ["./shared.py", "engine.py", "utils/safe.py", "docs/readme.md"],
                },
                {
                    "ref": "T3",
                    "title": "串行收尾",
                    "prompt": "在 T1 之后更新 shared.py",
                    "write_files": ["shared.py"],
                    "depends_on_refs": ["T1", "T2"],
                },
            ],
        )
        res = planner.validate_blueprint(bp)
        self.assertTrue(res["ok"], res["errors"])
        warnings_text = "\n".join(res["warnings"])
        # T1 & T2 are unordered -> write conflict on shared.py AND read-write hazard on auth/login.py
        self.assertIn("T1 与 T2 同时写入 shared.py", warnings_text)
        self.assertIn("T2 读取 auth/login.py", warnings_text)
        # T3 depends on both T1 & T2 -> NO conflict warning involving T3
        self.assertFalse(any("T3" in w for w in res["warnings"]))
        # risk_map warnings fire on auth/login.py and engine.py, NOT on utils/safe.py or docs/readme.md
        self.assertIn("auth/login.py", warnings_text)
        self.assertIn("engine.py", warnings_text)
        self.assertNotIn("utils/safe.py", warnings_text)
        self.assertNotIn("docs/readme.md", warnings_text)

    def test_risk_map_accepts_list_json_string_and_multiline_formats(self):
        for rm in (
            ["migrations/", "*.sql"],
            json.dumps({"protected_paths": ["migrations/*", "db/schema.sql"]}),
            "migrations/\ndb/schema.sql",
        ):
            bp = _sample_blueprint(
                risk_map=rm,
                tasks=[
                    {"ref": "M1", "title": "迁移", "prompt": "修改表结构", "write_files": ["migrations/001.py", "db/schema.sql"]},
                ],
            )
            res = planner.validate_blueprint(bp)
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(len(res["warnings"]), 2)


class ImporterAndVersionManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")
        with self.engine.connect(True) as db:
            planner.init(db)

    def test_schema_init_idempotent_and_columns_match_spec(self):
        # Also test on raw sqlite3 connection without row_factory
        raw_db = sqlite3.connect(":memory:")
        self.addCleanup(raw_db.close)
        planner.init(raw_db)
        planner.init(raw_db)  # idempotent

        plan_cols = [r[1] for r in raw_db.execute("PRAGMA table_info(plans)").fetchall()]
        req_cols = [r[1] for r in raw_db.execute("PRAGMA table_info(plan_requests)").fetchall()]
        self.assertEqual(
            plan_cols,
            ["id", "project", "version", "level", "title", "architecture", "risk_map",
             "status", "total_tasks", "created", "updated"],
        )
        self.assertEqual(
            req_cols,
            ["id", "project", "reason", "buffer_ready", "buffer_target", "payload",
             "status", "created", "updated"],
        )

    def test_import_blueprint_resolves_dag_refs_into_real_engine_task_ids(self):
        bp = _sample_blueprint()
        with self.engine.connect(True) as db:
            res = planner.import_blueprint(db, engine.insert_task, bp)
            self.assertEqual(res["project"], "Alpha")
            self.assertEqual(res["version"], "v1.0")
            self.assertEqual(len(res["created_ids"]), 3)
            self.assertEqual(set(res["ref_to_id"].keys()), {"T1", "T2", "T3"})

            id1 = res["ref_to_id"]["T1"]
            id2 = res["ref_to_id"]["T2"]
            id3 = res["ref_to_id"]["T3"]
            self.assertEqual(res["created_ids"], [id1, id2, id3])

            t1 = engine.get_task(db, id1)
            t2 = engine.get_task(db, id2)
            t3 = engine.get_task(db, id3)
            self.assertEqual(t1["depends_on"], [])
            self.assertEqual(t2["depends_on"], [id1])
            self.assertEqual(t3["depends_on"], [id1, id2])
            self.assertEqual(t3["target_function"], "register_routes")
            self.assertEqual(t3["test_command"], "python -m unittest test_routes -v")
            self.assertEqual(t3["checks"], "def register_routes\nverify_token")
            self.assertEqual(t3["read_files"], ["auth/token.py", "billing/ledger.py"])
            self.assertEqual(t3["write_files"], ["api/routes.py"])
            self.assertEqual(t3["priority"], 2)

            # Verify engine's own deps_ready aligns with imported DAG
            self.assertTrue(self.engine.deps_ready(db, t1))
            self.assertFalse(self.engine.deps_ready(db, t2))
            self.assertFalse(self.engine.deps_ready(db, t3))

            # Verify plans table row
            plan = planner.get_plan(db, res["plan_id"])
            self.assertEqual(plan["status"], "active")
            self.assertEqual(plan["total_tasks"], 3)
            self.assertEqual(plan["architecture_parsed"], {"api": "v2", "modules": ["auth", "billing"]})

    def test_import_rejects_invalid_blueprint_and_rolls_back_on_insert_error(self):
        bad_bp = _sample_blueprint(tasks=[
            {"ref": "A", "title": "A", "prompt": "p", "depends_on_refs": ["B"]},
            {"ref": "B", "title": "B", "prompt": "p", "depends_on_refs": ["A"]},
        ])
        with self.engine.connect(True) as db:
            with self.assertRaises(ValueError) as ctx:
                planner.import_blueprint(db, engine.insert_task, bad_bp)
            self.assertIn("环检测", str(ctx.exception))
            self.assertEqual(planner.list_plans(db), [])

        # Mid-import failure must roll back the plans row AND already-inserted tasks!
        call_count = {"n": 0}

        def flaky_insert(db, task_dict):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("disk full simulated")
            return engine.insert_task(db, task_dict)

        with self.engine.connect(True) as db:
            with self.assertRaises(RuntimeError):
                planner.import_blueprint(db, flaky_insert, _sample_blueprint())
            self.assertEqual(planner.list_plans(db), [])
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_plan_version_superseding_per_level(self):
        bp_l0 = _sample_blueprint(level="L0", version="arch-v1", title="总架构", tasks=[
            {"ref": "A1", "title": "架构冻结", "prompt": "确认接口", "kind": "plan"},
        ])
        bp_l2_v1 = _sample_blueprint(level="L2", version="2.0", title="模块蓝图 v2.0", tasks=[
            {"ref": "M1", "title": "模块一", "prompt": "实现模块一"},
        ])
        bp_l2_v2 = _sample_blueprint(level="L2", version="2.1", title="模块蓝图 v2.1", tasks=[
            {"ref": "M2", "title": "模块二", "prompt": "实现模块二"},
        ])

        with self.engine.connect(True) as db:
            r0 = planner.import_blueprint(db, engine.insert_task, bp_l0)
            r1 = planner.import_blueprint(db, engine.insert_task, bp_l2_v1)
            r2 = planner.import_blueprint(db, engine.insert_task, bp_l2_v2)

            # L0 stays active; L2 v2.0 becomes superseded; L2 v2.1 is active
            self.assertEqual(planner.get_plan(db, r0["plan_id"])["status"], "active")
            self.assertEqual(planner.get_plan(db, r1["plan_id"])["status"], "superseded")
            self.assertEqual(planner.get_plan(db, r2["plan_id"])["status"], "active")

            active_l0 = planner.get_active_plan(db, "Alpha", level="L0")
            active_l2 = planner.get_active_plan(db, "Alpha", level="L2")
            self.assertEqual(active_l0["version"], "arch-v1")
            self.assertEqual(active_l2["version"], "2.1")

            updated = planner.update_plan_status(db, r2["plan_id"], "completed")
            self.assertEqual(updated["status"], "completed")
            with self.assertRaises(ValueError):
                planner.update_plan_status(db, r2["plan_id"], "invalid_status")
            with self.assertRaises(KeyError):
                planner.get_plan(db, 999999)

    def test_import_with_external_dep_close_open_requests_and_autocommit_db(self):
        # Test external depends_on + close_open_requests=True on real Engine DB
        with self.engine.connect(True) as db:
            base = engine.insert_task(db, {"project": "Alpha", "title": "既有基础", "prompt": "base"})
            req = planner.ensure_planning_request(db, "Alpha", target=5, low_watermark=3)
            self.assertIsNotNone(req)
            bp = _sample_blueprint(tasks=[
                {"ref": "N1", "title": "接续任务一", "prompt": "p1", "depends_on": [base["id"]]},
                {"ref": "N2", "title": "接续任务二", "prompt": "p2", "depends_on_refs": ["N1"]},
            ])
            res = planner.import_blueprint(db, engine.insert_task, bp, close_open_requests=True)
            t_n1 = engine.get_task(db, res["ref_to_id"]["N1"])
            t_n2 = engine.get_task(db, res["ref_to_id"]["N2"])
            self.assertEqual(t_n1["depends_on"], [base["id"]])
            self.assertEqual(t_n2["depends_on"], [t_n1["id"]])
            self.assertEqual(planner.list_plan_requests(db, status="open", project="Alpha"), [])
            self.assertEqual(planner.list_plan_requests(db, status="fulfilled", project="Alpha")[0]["id"], req["id"])

        # Test autocommit connection + mock insert_fn returning plain int IDs
        auto_db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(auto_db.close)
        planner.init(auto_db)
        seq = {"id": 100}
        recorded = []

        def mock_insert(_db, task_dict):
            seq["id"] += 1
            recorded.append((seq["id"], task_dict))
            return seq["id"]

        res2 = planner.import_blueprint(auto_db, mock_insert, _sample_blueprint())
        self.assertEqual(res2["created_ids"], [101, 102, 103])
        self.assertEqual(recorded[2][1]["depends_on"], [101, 102])


class SubtaskDecompositionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")
        with self.engine.connect(True) as db:
            planner.init(db)

    def test_sequential_subtask_split_from_needs_decomposition_parent(self):
        with self.engine.connect(True) as db:
            upstream = engine.insert_task(db, {"project": "Beta", "kind": "code", "prompt": "前置接口"})
            parent = engine.insert_task(db, {
                "project": "Beta",
                "kind": "code",
                "effort": "medium",
                "priority": 3,
                "prompt": "一次性实现整个支付子系统",
                "depends_on": [upstream["id"]],
                "context": "--- 文件: pay.py ---\ndef pay(): pass",
            })
            # Parent returned NEEDS_DECOMPOSITION and entered failed state with output
            db.execute(
                "UPDATE tasks SET status='failed', output='NEEDS_DECOMPOSITION: 拆成三步' WHERE id=?",
                (parent["id"],),
            )
            parent = engine.get_task(db, parent["id"])

            res = planner.split_task_into_subtasks(db, engine.insert_task, parent, [
                {"title": "定义支付模型", "prompt": "定义 Payment 数据结构", "write_files": ["pay/model.py"]},
                {"title": "实现扣款逻辑", "prompt": "实现 charge()", "write_files": ["pay/service.py"]},
                {"prompt": "补充支付单元测试", "write_files": ["test_pay.py"]},  # auto title from prompt
            ])
            self.assertEqual(res["parent_id"], parent["id"])
            self.assertEqual(len(res["child_ids"]), 3)
            self.assertEqual(list(res["ref_to_id"].keys()), ["S1", "S2", "S3"])

            c1, c2, c3 = [engine.get_task(db, cid) for cid in res["child_ids"]]
            self.assertEqual(c1["project"], "Beta")
            self.assertEqual(c1["parent"], parent["id"])
            self.assertEqual(c1["priority"], 3)
            # Root child inherits upstream dep (NOT parent_id, avoiding deadlock!)
            self.assertEqual(c1["depends_on"], [upstream["id"]])
            self.assertEqual(c2["depends_on"], [c1["id"]])
            self.assertEqual(c3["depends_on"], [c2["id"]])
            self.assertEqual(c3["title"], "补充支付单元测试")
            self.assertIn("def pay()", c1["context"])

    def test_explicit_dag_subtask_split_and_stalled_empty_output_parent(self):
        with self.engine.connect(True) as db:
            # Parent stalled with empty output -> engine.insert_task would reject parent=... directly,
            # so split_task_into_subtasks must insert cleanly AND still link parent FK in SQLite!
            stalled = engine.insert_task(db, {"project": "Gamma", "kind": "fix", "prompt": "修复并发死锁"})
            db.execute("UPDATE tasks SET status='failed', output='', error='timeout' WHERE id=?", (stalled["id"],))

            res = planner.split_task_into_subtasks(db, engine.insert_task, stalled["id"], [
                {"ref": "J", "title": "汇总验证", "prompt": "联调验证", "depends_on_refs": ["A", "B"]},
                {"ref": "A", "title": "修锁顺序", "prompt": "统一加锁顺序", "write_files": ["lock.py"]},
                {"ref": "B", "title": "加超时保护", "prompt": "增加锁超时", "write_files": ["timeout.py"]},
            ])
            self.assertEqual(res["parent_id"], stalled["id"])
            id_a = res["ref_to_id"]["A"]
            id_b = res["ref_to_id"]["B"]
            id_j = res["ref_to_id"]["J"]
            self.assertEqual(res["child_ids"], [id_a, id_b, id_j])

            ta, tb, tj = [engine.get_task(db, i) for i in (id_a, id_b, id_j)]
            self.assertEqual(ta["parent"], stalled["id"])
            self.assertEqual(tb["parent"], stalled["id"])
            self.assertEqual(tj["parent"], stalled["id"])
            self.assertEqual(ta["depends_on"], [])
            self.assertEqual(tb["depends_on"], [])
            self.assertEqual(tj["depends_on"], [id_a, id_b])

            # Reject cyclic subtask specs without inserting any child rows
            before_count = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
            with self.assertRaises(ValueError):
                planner.split_task_into_subtasks(db, engine.insert_task, stalled["id"], [
                    {"ref": "X", "title": "X", "prompt": "p", "depends_on_refs": ["Y"]},
                    {"ref": "Y", "title": "Y", "prompt": "p", "depends_on_refs": ["X"]},
                ])
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], before_count)

    def test_auto_ref_avoids_collision_with_explicit_ref(self):
        with self.engine.connect(True) as db:
            parent = engine.insert_task(db, {"project": "RefCol", "prompt": "大任务"})
            res = planner.split_task_into_subtasks(db, engine.insert_task, parent, [
                {"title": "未命名子任务", "prompt": "步骤一"},
                {"ref": "S1", "title": "显式 S1", "prompt": "步骤二"},
            ])
            self.assertEqual(len(res["child_ids"]), 2)
            self.assertIn("S1", res["ref_to_id"])
            self.assertEqual(len(res["ref_to_id"]), 2)

    def test_parallel_split_explicit_sequential_false(self):
        with self.engine.connect(True) as db:
            parent = engine.insert_task(db, {"project": "Par", "prompt": "并行拆分"})
            res = planner.split_task_into_subtasks(
                db,
                engine.insert_task,
                parent,
                [
                    {"title": "分支一", "prompt": "独立分支一", "write_files": ["a.py"]},
                    {"title": "分支二", "prompt": "独立分支二", "write_files": ["b.py"]},
                ],
                sequential=False,
            )
            c1, c2 = [engine.get_task(db, cid) for cid in res["child_ids"]]
            self.assertEqual(c1["depends_on"], [])
            self.assertEqual(c2["depends_on"], [])


class PlanningBufferAndRollingHorizonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Engine(Path(self.temp.name) / "tasks.sqlite3")
        with self.engine.connect(True) as db:
            planner.init(db)

    def test_buffer_status_counts_ready_blocked_and_excludes_lab(self):
        with self.engine.connect(True) as db:
            # Passed task (unblocks downstream)
            t_pass = engine.insert_task(db, {"project": "Nova", "title": "基础库", "prompt": "p1", "write_files": ["base.py"]})
            db.execute("UPDATE tasks SET status='passed' WHERE id=?", (t_pass["id"],))

            # Ready queued #1 (no deps)
            t_r1 = engine.insert_task(db, {"project": "Nova", "title": "就绪一", "prompt": "p2"})
            # Ready queued #2 (depends on passed task!)
            t_r2 = engine.insert_task(db, {"project": "Nova", "title": "就绪二", "prompt": "p3", "depends_on": [t_pass["id"]]})

            # Running task
            t_run = engine.insert_task(db, {"project": "Nova", "title": "执行中", "prompt": "p4"})
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (t_run["id"],))

            # Blocked queued #1 (depends on running)
            t_b1 = engine.insert_task(db, {"project": "Nova", "title": "阻塞一", "prompt": "p5", "depends_on": [t_run["id"]]})
            # Review task (NOT yet passed -> still blocks downstream!)
            t_rev = engine.insert_task(db, {"project": "Nova", "title": "待验收", "prompt": "p6"})
            db.execute("UPDATE tasks SET status='review' WHERE id=?", (t_rev["id"],))
            # Blocked queued #2 (depends on review)
            t_b2 = engine.insert_task(db, {"project": "Nova", "title": "阻塞二", "prompt": "p7", "depends_on": [t_rev["id"]]})

            # Paused, escalated, failed
            t_paused = engine.insert_task(db, {"project": "Nova", "title": "暂停任务", "prompt": "p8"})
            db.execute("UPDATE tasks SET status='paused', error='架构变更' WHERE id=?", (t_paused["id"],))
            t_esc = engine.insert_task(db, {"project": "Nova", "title": "升级任务", "prompt": "p9"})
            db.execute("UPDATE tasks SET status='escalated', error='循环守卫触发' WHERE id=?", (t_esc["id"],))
            t_fail = engine.insert_task(db, {"project": "Nova", "title": "失败任务", "prompt": "p10"})
            db.execute("UPDATE tasks SET status='failed', error='AssertionError' WHERE id=?", (t_fail["id"],))

            # Lab benchmark task (MUST be excluded from planning buffer!)
            engine.insert_task(db, {"project": "Nova", "title": "能力评估", "prompt": "lab"}, benchmark=True)
            # Another project's ready task (excluded when filtering project='Nova')
            engine.insert_task(db, {"project": "Other", "title": "他项目任务", "prompt": "other"})

            st = planner.buffer_status(db, project="Nova", target=10, low_watermark=3)
            self.assertEqual(st["ready_count"], 2)
            self.assertEqual(st["ready_ids"], [t_r1["id"], t_r2["id"]])
            self.assertEqual(st["blocked_count"], 2)
            self.assertEqual(st["blocked_ids"], [t_b1["id"], t_b2["id"]])
            self.assertEqual(st["running_count"], 1)
            self.assertEqual(st["review_count"], 1)
            self.assertEqual(st["passed_count"], 1)
            self.assertEqual(st["failed_count"], 1)
            self.assertEqual(st["paused_count"], 1)
            self.assertEqual(st["escalated_count"], 1)
            self.assertEqual(st["escalated_or_paused_count"], 2)
            self.assertTrue(st["needs_replenish"])
            self.assertEqual(st["shortfall"], 8)

            # Global (project=None) includes Other's 1 ready task -> ready_count=3 >= low_watermark=3
            st_all = planner.buffer_status(db, project=None, target=10, low_watermark=3)
            self.assertEqual(st_all["ready_count"], 3)
            self.assertFalse(st_all["needs_replenish"])
            self.assertEqual(st_all["shortfall"], 7)

            # Approving t_rev unblocks t_b2 -> Nova ready_count rises from 2 to 3!
            db.execute("UPDATE tasks SET status='passed' WHERE id=?", (t_rev["id"],))
            st_after = planner.buffer_status(db, project="Nova", target=10, low_watermark=3)
            self.assertEqual(st_after["ready_count"], 3)
            self.assertEqual(st_after["blocked_count"], 1)
            self.assertFalse(st_after["needs_replenish"])

    def test_ensure_planning_request_watermark_trigger_payload_dedup_and_close(self):
        with self.engine.connect(True) as db:
            # Import an L0 architecture plan with 3 ready tasks (at low_watermark=3 -> no trigger!)
            bp_arch = {
                "project": "Horizon",
                "version": "arch-2.3",
                "level": "L0",
                "title": "Horizon 核心架构",
                "architecture": "分层架构：API -> Service -> SQLite",
                "risk_map": {"protected_paths": ["core/security.py"]},
                "tasks": [
                    {"ref": "R1", "title": "任务一", "prompt": "p1", "write_files": ["a.py"]},
                    {"ref": "R2", "title": "任务二", "prompt": "p2", "write_files": ["b.py"]},
                    {"ref": "R3", "title": "任务三", "prompt": "p3", "write_files": ["c.py"]},
                ],
            }
            imported = planner.import_blueprint(db, engine.insert_task, bp_arch)

            # ready_count == 3 >= low_watermark == 3 -> MUST NOT create planning request
            self.assertIsNone(planner.ensure_planning_request(db, "Horizon", target=10, low_watermark=3))
            self.assertEqual(planner.list_plan_requests(db, status="open"), [])

            # Complete R1 and fail R2 -> ready_count drops to 1 (< 3), shortfall == 9!
            db.execute("UPDATE tasks SET status='passed', output='SUPER_SECRET_LARGE_OUTPUT' WHERE id=?", (imported["ref_to_id"]["R1"],))
            db.execute("UPDATE tasks SET status='failed', error='ModuleNotFoundError: foo' WHERE id=?", (imported["ref_to_id"]["R2"],))

            req1 = planner.ensure_planning_request(db, "Horizon", target=10, low_watermark=3)
            self.assertIsNotNone(req1)
            self.assertTrue(req1["created_new"])
            self.assertEqual(req1["status"], "open")
            self.assertEqual(req1["project"], "Horizon")
            self.assertEqual(req1["buffer_ready"], 1)
            self.assertEqual(req1["buffer_target"], 10)

            payload = req1["payload"]
            self.assertEqual(payload["architecture_version"], "arch-2.3")
            self.assertEqual(payload["shortfall"], 9)
            self.assertEqual(len(payload["completed_summary"]), 1)
            self.assertEqual(payload["completed_summary"][0]["id"], imported["ref_to_id"]["R1"])
            self.assertEqual(len(payload["failed_summary"]), 1)
            self.assertIn("ModuleNotFoundError", payload["failed_summary"][0]["error"])
            self.assertEqual(len(payload["active_tasks"]), 1)
            # Minimal-context check: raw output is never dumped into planning request
            self.assertNotIn("SUPER_SECRET_LARGE_OUTPUT", req1["payload_raw"])

            # Dedup check: second call for same project returns existing open request, no duplicate row!
            req2 = planner.ensure_planning_request(db, "Horizon", target=10, low_watermark=3)
            self.assertFalse(req2["created_new"])
            self.assertEqual(req2["id"], req1["id"])
            self.assertEqual(len(planner.list_plan_requests(db, status="open")), 1)

            # Separate project creates its own independent request
            req_other = planner.ensure_planning_request(db, "OtherProj", target=5, low_watermark=2)
            self.assertTrue(req_other["created_new"])
            self.assertEqual(len(planner.list_plan_requests(db, status="open")), 2)
            self.assertEqual(len(planner.list_plan_requests(db, status="open", project="Horizon")), 1)

            # Close Horizon's request -> list_plan_requests reflects status change
            closed = planner.close_plan_request(db, req1["id"])
            self.assertEqual(closed["status"], "closed")
            self.assertEqual(planner.list_plan_requests(db, status="open", project="Horizon"), [])
            self.assertEqual(len(planner.list_plan_requests(db, status="closed", project="Horizon")), 1)
            self.assertEqual(len(planner.list_plan_requests(db, status="all")), 2)

            # Once closed and still low, a new planning request CAN be created
            req3 = planner.ensure_planning_request(db, "Horizon", target=10, low_watermark=3)
            self.assertTrue(req3["created_new"])
            self.assertNotEqual(req3["id"], req1["id"])

            with self.assertRaises(KeyError):
                planner.close_plan_request(db, 999999)

    def test_graceful_on_empty_legacy_db(self):
        raw_db = sqlite3.connect(":memory:")
        self.addCleanup(raw_db.close)
        st = planner.buffer_status(raw_db, project="Legacy", target=8, low_watermark=2)
        self.assertEqual(st["ready_count"], 0)
        self.assertEqual(st["blocked_count"], 0)
        self.assertTrue(st["needs_replenish"])
        self.assertEqual(st["shortfall"], 8)
        self.assertEqual(planner.list_plans(raw_db), [])
        self.assertEqual(planner.list_plan_requests(raw_db), [])

    def test_buffer_shortfall_clamps_to_zero_when_over_target(self):
        with self.engine.connect(True) as db:
            for i in range(6):
                engine.insert_task(db, {"project": "Full", "prompt": f"task {i}"})
            st = planner.buffer_status(db, project="Full", target=4, low_watermark=2)
            self.assertEqual(st["ready_count"], 6)
            self.assertFalse(st["needs_replenish"])
            self.assertEqual(st["shortfall"], 0)
            self.assertIsNone(planner.ensure_planning_request(db, "Full", target=4, low_watermark=2))


class OutputBudgetAndPreflightValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work_dir = Path(self.temp.name)

    def test_estimate_output_tokens_weights_disk_context_and_thresholds(self):
        small_task = {
            "kind": "code",
            "prompt": "添加一个辅助函数",
            "write_files": ["util.py"],
        }
        est_small = context_assembler.estimate_output_tokens(small_task, max_tokens=4096)
        self.assertFalse(est_small["warn"])
        self.assertFalse(est_small["oversized"])
        self.assertEqual(est_small["suggested_splits"], [])
        self.assertEqual(est_small["max_tokens"], 4096)
        self.assertIn("安全", est_small["reason"])

        # Kind weight: code/fix estimate higher than review/docs on identical large input
        big_code = "\n".join(f"def func_{i}(x):\n    return x + {i}" for i in range(220))
        ctx_block = f"--- 文件: core/service.py ---\n{big_code}"
        est_code = context_assembler.estimate_output_tokens(
            {"kind": "code", "prompt": "完整实现全部核心模块与单元测试", "write_files": ["core/service.py"], "context": ctx_block},
            max_tokens=4096,
        )
        est_fix = context_assembler.estimate_output_tokens(
            {"kind": "fix", "prompt": "完整实现全部核心模块与单元测试", "write_files": ["core/service.py"], "context": ctx_block},
            max_tokens=4096,
        )
        est_review = context_assembler.estimate_output_tokens(
            {"kind": "review", "prompt": "完整实现全部核心模块与单元测试", "write_files": ["core/service.py"], "context": ctx_block},
            max_tokens=4096,
        )
        est_docs = context_assembler.estimate_output_tokens(
            {"kind": "docs", "prompt": "完整实现全部核心模块与单元测试", "write_files": ["core/service.py"], "context": ctx_block},
            max_tokens=4096,
        )
        self.assertGreater(est_code["estimated_output_tokens"], est_review["estimated_output_tokens"])
        self.assertGreater(est_fix["estimated_output_tokens"], est_docs["estimated_output_tokens"])

        # Disk file sizes with base_dir trigger warn & oversized with conservative per-file splits
        f1 = self.work_dir / "mod_a.py"
        f2 = self.work_dir / "mod_b.py"
        f1.write_text("\n".join(f"def a_{i}(v): return v * {i}" for i in range(250)), encoding="utf-8")
        f2.write_text("\n".join(f"def b_{i}(v): return v + {i}" for i in range(250)), encoding="utf-8")

        est_disk = context_assembler.estimate_output_tokens(
            {
                "kind": "code",
                "prompt": "重构 mod_a.py 与 mod_b.py 并补充完整实现与单元测试",
                "write_files": ["mod_a.py", "mod_b.py"],
            },
            max_tokens=4096,
            base_dir=self.work_dir,
        )
        self.assertTrue(est_disk["warn"])
        self.assertTrue(est_disk["oversized"])
        self.assertGreaterEqual(est_disk["ratio"], 0.75)
        self.assertEqual(len(est_disk["suggested_splits"]), 2)
        self.assertIn("mod_a.py", est_disk["suggested_splits"][0])
        self.assertIn("mod_b.py", est_disk["suggested_splits"][1])

    def test_validate_blueprint_budget_warning_and_preflight_test_command(self):
        # Create a real large file and a valid test file inside work_dir
        (self.work_dir / "big_a.py").write_text("x = 1\n" * 900, encoding="utf-8")
        (self.work_dir / "big_b.py").write_text("y = 2\n" * 900, encoding="utf-8")
        (self.work_dir / "test_ok.py").write_text(
            "import unittest\nclass OkTest(unittest.TestCase):\n    def test_a(self): pass\n",
            encoding="utf-8",
        )

        bp = _sample_blueprint(
            risk_map={},
            tasks=[
                {
                    "ref": "BIG",
                    "title": "大任务写入两个大文件",
                    "prompt": "完整实现 big_a.py 与 big_b.py 的重写和单元测试",
                    "kind": "code",
                    "write_files": ["big_a.py", "big_b.py"],
                    "test_command": "python -m unittest test_ok.py",
                },
                {
                    "ref": "BAD_TEST",
                    "title": "包含不存在测试文件的任务",
                    "prompt": "修复小问题",
                    "kind": "fix",
                    "write_files": ["small.py"],
                    "test_command": "python -m unittest test_missing_xyz.py",
                },
            ],
        )

        res = planner.validate_blueprint(bp, cwd=self.work_dir, max_tokens=4096)
        # Output budget warning must NOT flip ok to False
        self.assertTrue(res["ok"], res["errors"])
        joined = "\n".join(res["warnings"])
        self.assertIn("输出 Token 预算告警", joined)
        self.assertIn("BIG", joined)
        # Preflight catches missing test_missing_xyz.py but passes test_ok.py
        self.assertIn("测试命令预检失败", joined)
        self.assertIn("BAD_TEST", joined)
        self.assertNotIn("test_ok.py", joined)

        # Safe compatibility when quality_gates.preflight_test_command is absent
        with patch.object(quality_gates, "preflight_test_command", None):
            res_compat = planner.validate_blueprint(bp, cwd=self.work_dir, max_tokens=4096)
            self.assertTrue(res_compat["ok"])
            self.assertFalse(any("测试命令预检" in w for w in res_compat["warnings"]))


if __name__ == "__main__":
    unittest.main()
