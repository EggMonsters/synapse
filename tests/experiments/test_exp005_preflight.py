import unittest
from experiments.exp005.preflight import TABLES, records, schedule, verify_receipt


class PreparationTests(unittest.TestCase):
    def test_schedule_balanced_and_anonymous(self):
        tasks = records(TABLES / "tasks.csv")
        blocks = records(TABLES / "blocks.csv")
        schedule(tasks, blocks)
        for t in tasks:
            self.assertFalse(t["base_sha"] or t["change_ref"] or t["stage2_private_ref"])
            self.assertEqual(t["status"], "prepared")
            self.assertEqual(len(t["private_eval_digest"]), 64)
        self.assertEqual(len({r["private_eval_digest"] for r in tasks}), 12)
        self.assertEqual(len({r["repo_ref"] for r in tasks}), 3)
        with self.assertRaises(ValueError):
            schedule(tasks, blocks[:-1])
        blocks[0]["first_arm"] = blocks[0]["second_arm"]
        with self.assertRaises(ValueError):
            schedule(tasks, blocks)

    def test_negative_control_requires_hidden_failure(self):
        row = dict(scenario_id="R1-S1", image_digest="image", private_eval_digest="private")
        meta = dict(public_sha256="public")
        cases = {"tests/test_a.py::test_1": "PASSED", "test_hidden_1.py::a": "FAILED",
                 "test_hidden_1.py::b": "PASSED", "test_public_1.py::c": "FAILED"}
        record = dict(ok=True, code=1, image="image", private_digest="private",
                      public_digest="public", cases=cases)
        verify_receipt(record, row, meta, 0)
        for changed in (dict(image="wrong"), dict(code=2), dict(public_digest="modified"),
                        dict(cases={**cases, "test_hidden_1.py::a": "PASSED"}),
                        dict(cases={**cases, "tests/test_a.py::test_1": "FAILED"})):
            with self.assertRaises(ValueError):
                verify_receipt({**record, **changed}, row, meta, 0)
