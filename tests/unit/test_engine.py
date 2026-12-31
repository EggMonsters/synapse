"""Regression tests for transitions that cross the model/network boundary."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import synapse_core.scheduling.rules as rules_mod
from synapse_core.core.engine import Engine


def response(text):
    return dict(output=text, tokens=30, ms=250, error="")


class QueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.engine = Engine(Path(temp.name) / "test.db")

    def submit(self, **kwargs):
        return self.engine.submit(dict(prompt="Add a parser", kind="code", **kwargs))

    def test_cancellation_wins_over_late_model_response(self):
        task = self.submit()

        def cancel_in_flight(*args):
            self.engine.action(task["id"], "cancel", {})
            return response("late answer")

        with patch("synapse_core.providers.adapter.generate", side_effect=cancel_in_flight):
            self.engine.execute(self.engine.claim())
        state = self.engine.state()
        self.assertEqual(state["tasks"][0]["status"], "cancelled")
        self.assertFalse(state["tasks"][0]["output"])
        self.assertFalse(state["profiles"])

    def test_gate_approval_and_single_use(self):
        task = self.submit(checks="parse()")
        with patch("synapse_core.providers.adapter.generate", return_value=response("parse()")):
            self.engine.execute(self.engine.claim())
        self.assertFalse(self.engine.state()["profiles"])
        with self.assertRaises(ValueError):
            self.engine.action(task["id"], "approve", {})
        self.engine.action(task["id"], "approve", {"evidence": "tests passed"})
        with self.assertRaises(ValueError):
            self.engine.action(task["id"], "reject", {"evidence": "late"})
        self.assertEqual(self.engine.state()["profiles"][0]["passed"], 1)

    def test_feedback_changes_retry_and_preserves_original(self):
        effort = patch.object(os, "environ", {**os.environ, "SYNAPSE_REASONING_EFFORT": "1"})
        effort.start()
        self.addCleanup(effort.stop)
        task = self.submit()
        with patch("synapse_core.providers.adapter.generate", return_value=response("first version")):
            self.engine.execute(self.engine.claim())
        self.engine.action(task["id"], "reject", {"evidence": "missing empty case"})
        retry = self.engine.action(task["id"], "retry", {})
        self.assertNotEqual(retry["id"], task["id"])
        with patch("synapse_core.providers.adapter.generate", return_value=response("repair")) as generate:
            self.engine.execute(self.engine.claim())
        args = generate.call_args.args
        self.assertEqual(args[0]["selected"], "high")
        self.assertIn("missing empty case", args[1])
        self.assertEqual(self.engine.state()["tasks"][1]["output"], "first version")

    def test_interrupted_request_is_not_scored_or_replayed(self):
        self.submit()
        self.engine.claim()
        restarted = Engine(self.engine.path)
        self.assertIsNone(restarted.claim())
        self.assertFalse(restarted.state()["profiles"])
        self.assertEqual(restarted.state()["tasks"][0]["status"], "failed")

    def test_normal_task_precedes_lab_and_missing_check_fails(self):
        self.engine.benchmark({"effort": "low"})
        self.submit(checks="expected")
        task = self.engine.claim()
        self.assertFalse(task["lab"])
        with patch("synapse_core.providers.adapter.generate", return_value=response("wrong")):
            self.engine.execute(task)
        self.assertEqual(self.engine.state()["tasks"][0]["status"], "failed")
        self.assertEqual(self.engine.state()["profiles"][0]["passed"], 0)
        self.engine.action(task["id"], "retry", {})
        with patch("synapse_core.providers.adapter.generate", return_value=response("expected")) as retry:
            self.engine.execute(self.engine.claim())
        self.assertIn("缺少必需内容：expected", retry.call_args.args[1])

    def test_other_model_results_do_not_affect_selection(self):
        task = self.submit()
        self.assertEqual(rules_mod.route(task, [{"model": "other", "kind": "code"}])[0], "low")
