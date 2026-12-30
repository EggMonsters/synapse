"""Public tests for c08_job_queue."""

from __future__ import annotations

import unittest

from c08_job_queue import DuplicateJobError, PriorityJobQueue


class TestPriorityJobQueuePublic(unittest.TestCase):
    def test_higher_priority_dequeues_first_and_fifo_on_ties(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("low-1", 1, {"step": 1})
        q.enqueue("high-1", 10, {"step": 2})
        q.enqueue("high-2", 10, {"step": 3})
        q.enqueue("mid-1", 5, {"step": 4})

        order = [q.dequeue(), q.dequeue(), q.dequeue(), q.dequeue()]
        self.assertEqual([j.job_id for j in order if j is not None], ["high-1", "high-2", "mid-1", "low-1"])
        self.assertIsNone(q.dequeue())

    def test_duplicate_active_job_rejected(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("job-1", 5)
        with self.assertRaises(DuplicateJobError):
            q.enqueue("job-1", 9)
        self.assertEqual(len(q), 1)
        peeked = q.peek()
        self.assertIsNotNone(peeked)
        assert peeked is not None
        self.assertEqual(peeked.priority, 5)

    def test_cancel_and_snapshot_roundtrip(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("a", 3)
        q.enqueue("b", 8)
        q.enqueue("c", 3)
        self.assertTrue(q.cancel("b"))
        self.assertFalse(q.cancel("missing"))

        snap = q.save_snapshot()
        restored = PriorityJobQueue()
        restored.load_snapshot(snap)
        self.assertEqual([j.job_id for j in restored.list_jobs()], ["a", "c"])


if __name__ == "__main__":
    unittest.main()
