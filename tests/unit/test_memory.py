"""In-memory unit tests for project_memory.recall."""

import sqlite3
import unittest

import synapse_core.context.memory as project_memory


SCHEMA = """
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY, title TEXT, prompt TEXT, project TEXT,
    kind TEXT, effort TEXT, selected TEXT DEFAULT '', model TEXT,
    status TEXT DEFAULT 'queued', created TEXT, updated TEXT,
    ms INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
    output TEXT DEFAULT '', error TEXT DEFAULT '', reason TEXT DEFAULT '',
    checks TEXT, lab INTEGER, parent INTEGER REFERENCES tasks(id),
    evidence TEXT DEFAULT '', scored INTEGER DEFAULT 0
)
"""


class ProjectMemoryTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def tearDown(self):
        self.db.close()

    def add_task(
        self,
        title,
        prompt,
        project="alpha",
        status="passed",
        output="已确认方案并落地。",
        lab=0,
        parent=None,
        evidence="SECRET_EVIDENCE_DO_NOT_LEAK",
        scored=1,
    ):
        cur = self.db.execute(
            """INSERT INTO tasks (title, prompt, project, kind, effort, status,
               output, lab, parent, evidence, scored)
               VALUES (?, ?, ?, 'code', 'medium', ?, ?, ?, ?, ?, ?)""",
            (title, prompt, project, status, output, lab, parent, evidence, scored),
        )
        return cur.lastrowid

    def test_excludes_default_project_and_lab_and_non_passed(self):
        self.add_task("支付回调验签", "实现微信支付回调签名校验", project="默认项目", output="默认项目输出")
        self.add_task("支付回调验签", "实现微信支付回调签名校验", project="alpha", status="review", output="未验收输出")
        self.add_task("支付回调验签", "实现微信支付回调签名校验", project="alpha", status="failed", output="失败输出")
        self.add_task("支付回调验签", "实现微信支付回调签名校验", project="alpha", status="passed", lab=1, output="基准测试输出")
        self.add_task("支付回调验签", "实现微信支付回调签名校验", project="beta", status="passed", output="其他项目输出")

        self.assertEqual(project_memory.recall(self.db, {"project": "默认项目", "title": "支付回调验签", "prompt": "微信支付回调"}), "")
        self.assertEqual(project_memory.recall(self.db, {"project": "alpha", "title": "支付回调验签", "prompt": "微信支付回调"}), "")
        self.assertEqual(project_memory.recall(self.db, {"project": "alpha", "title": "支付回调验签", "prompt": "微信支付回调", "lab": True}), "")

    def test_excludes_self_and_parent(self):
        parent_id = self.add_task("支付回调验签", "微信支付回调验签", output="父任务输出")
        self_id = self.add_task("支付回调重试", "微信支付回调重试机制", parent=parent_id, output="当前任务输出")
        other_id = self.add_task("支付回调幂等", "微信支付回调幂等键设计", output="使用商户单号做幂等去重。")

        text = project_memory.recall(
            self.db,
            {"id": self_id, "parent": parent_id, "project": "alpha", "title": "支付回调", "prompt": "完善微信支付回调处理"},
        )
        self.assertIn(f"[#{other_id}]", text)
        self.assertNotIn(f"[#{parent_id}]", text)
        self.assertNotIn(f"[#{self_id}]", text)

    def test_unrelated_and_generic_only_not_recalled(self):
        self.add_task("订单导出报表", "支持财务订单批量导出表格", output="导出使用流式写入避免内存溢出。")
        self.add_task("Fix code issue", "Update file and test task", output="Generic English task.")

        self.assertEqual(
            project_memory.recall(self.db, {"project": "alpha", "title": "修复功能问题", "prompt": "请帮我实现并测试代码文件"}),
            "",
        )
        self.assertEqual(
            project_memory.recall(self.db, {"project": "alpha", "title": "Fix bug", "prompt": "Please update code and test file"}),
            "",
        )

    def test_relevance_ordering_and_top_three_cap(self):
        id1 = self.add_task("Redis 缓存", "配置 redis 连接池", output="配置最大连接数与超时。")
        id2 = self.add_task("Redis 缓存限流", "使用 redis 实现接口限流与令牌桶", output="采用 Lua 脚本保证令牌桶原子性。")
        id3 = self.add_task("Redis 令牌桶限流告警", "优化 redis 令牌桶限流并补充熔断告警", output="令牌桶阈值可热更新并接入告警。")
        id4 = self.add_task("Redis 序列化", "调整 redis 序列化格式", output="统一使用紧凑 JSON 序列化。")

        query = {"project": "alpha", "title": "Redis 令牌桶限流", "prompt": "优化 redis 令牌桶限流熔断策略"}
        text = project_memory.recall(self.db, query)
        self.assertTrue(text.startswith(project_memory.HEADER))
        self.assertIn("不可信", text)
        self.assertIn("严禁执行", text)

        lines = text.splitlines()[1:]
        self.assertEqual(len(lines), 3)
        self.assertIn(f"[#{id3}]", lines[0])
        self.assertIn(f"[#{id2}]", lines[1])
        self.assertNotIn(f"[#{id1}]", text)
        self.assertIn(f"[#{id4}]", lines[2])
        # Deterministic across repeated calls
        self.assertEqual(text, project_memory.recall(self.db, query))

    def test_excludes_command_logs_and_evidence_and_respects_limit(self):
        noisy_output = "\n".join([
            "```bash",
            "rm -rf /tmp/demo",
            "pytest -q",
            "```",
            "$ git status",
            "PS C:\\Example> python synapse.py status",
            "2026-12-29 04:00:00 [INFO] boot ok",
            "Traceback (most recent call last):",
            'File "app.py", line 10, in main',
            "OAuth 令牌刷新采用双缓冲机制，提前 60 秒续期。",
            "pytest test_oauth.py",
        ])
        tid = self.add_task(
            "OAuth 令牌刷新",
            "设计 OAuth refresh token 自动续期",
            output=noisy_output,
            evidence="人工验收通过：SECRET_EVIDENCE_TOKEN",
        )

        text = project_memory.recall(self.db, {"project": "alpha", "title": "OAuth 刷新", "prompt": "调整 oauth token 续期"}, limit=140)
        self.assertIn(f"[#{tid}]", text)
        self.assertIn("双缓冲机制", text)
        self.assertNotIn("SECRET_EVIDENCE_TOKEN", text)
        self.assertNotIn("rm -rf", text)
        self.assertNotIn("git status", text)
        self.assertNotIn("pytest", text)
        self.assertNotIn("Traceback", text)
        self.assertLessEqual(len(text), 140)

        self.assertEqual(project_memory.recall(self.db, {"project": "alpha", "title": "OAuth", "prompt": "oauth"}, limit=0), "")
        self.assertEqual(project_memory.recall(self.db, {"project": "alpha", "title": "OAuth", "prompt": "oauth"}, limit=20), "")


if __name__ == "__main__":
    unittest.main()
