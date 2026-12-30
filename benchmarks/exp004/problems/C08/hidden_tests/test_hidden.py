"""Hidden tests for c08_job_queue."""

from __future__ import annotations

import json
import unittest

from c08_job_queue import (
    DuplicateJobError,
    PriorityJobQueue,
    QueueError,
    SnapshotError,
)


class TestPriorityJobQueueHidden(unittest.TestCase):
    def test_cancelled_job_can_be_re_enqueued_without_stale_priority_leak(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("j1", 100, "old")
        q.enqueue("j2", 50, "mid")
        self.assertTrue(q.cancel("j1"))
        self.assertFalse(q.is_active("j1"))

        # Re-enqueue j1 at lower priority than j2; stale heap entry (-100) must not win
        q.enqueue("j1", 10, "new")
        self.assertTrue(q.is_active("j1"))

        first = q.dequeue()
        second = q.dequeue()
        assert first is not None and second is not None
        self.assertEqual(first.job_id, "j2")
        self.assertEqual(second.job_id, "j1")
        self.assertEqual(second.payload, "new")
        self.assertEqual(second.priority, 10)

    def test_dequeued_job_can_be_re_enqueued(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("task", 5, "v1")
        first = q.dequeue()
        assert first is not None
        self.assertEqual(first.payload, "v1")
        q.enqueue("task", 5, "v2")
        second = q.dequeue()
        assert second is not None
        self.assertEqual(second.payload, "v2")

    def test_empty_queue_snapshot_and_restore_clears_existing_items(self) -> None:
        empty = PriorityJobQueue()
        snap = empty.save_snapshot()

        populated = PriorityJobQueue()
        populated.enqueue("x", 1)
        populated.load_snapshot(snap)
        self.assertEqual(len(populated), 0)
        self.assertIsNone(populated.peek())
        self.assertIsNone(populated.dequeue())

    def test_restore_preserves_same_priority_fifo_and_uniqueness(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("first", 5)
        q.enqueue("second", 5)
        q.enqueue("third", 5)
        snap = q.save_snapshot()

        q2 = PriorityJobQueue()
        q2.load_snapshot(snap)
        # Newly enqueued same-priority job must go behind restored jobs
        q2.enqueue("fourth", 5)

        # Uniqueness constraint must still hold after restore
        with self.assertRaises(DuplicateJobError):
            q2.enqueue("second", 99)

        ids = []
        while (job := q2.dequeue()) is not None:
            ids.append(job.job_id)
        self.assertEqual(ids, ["first", "second", "third", "fourth"])

    def test_corrupted_snapshot_does_not_mutate_existing_state(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("keep-1", 7, {"v": 1})
        q.enqueue("keep-2", 2, {"v": 2})

        bad_snapshots = [
            "not json at all",
            json.dumps(["a", "list"]),
            json.dumps({"version": 999, "next_seq": 1, "entries": []}),
            json.dumps({"version": True, "next_seq": 1, "entries": []}),
            json.dumps({"version": 1, "next_seq": -1, "entries": []}),
            json.dumps(
                {
                    "version": 1,
                    "next_seq": 5,
                    "entries": [
                        {"job_id": "dup", "priority": 1, "payload": None, "seq": 0},
                        {"job_id": "dup", "priority": 2, "payload": None, "seq": 1},
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "next_seq": 1,
                    "entries": [
                        {"job_id": "oob", "priority": 1, "payload": None, "seq": 1},
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "next_seq": 2,
                    "entries": [
                        {"job_id": "boolp", "priority": True, "payload": None, "seq": 0},
                    ],
                }
            ),
        ]

        for bad in bad_snapshots:
            with self.assertRaises(SnapshotError):
                q.load_snapshot(bad)

        self.assertEqual(len(q), 2)
        self.assertEqual([j.job_id for j in q.list_jobs()], ["keep-1", "keep-2"])

    def test_bool_priority_and_invalid_job_id_rejected(self) -> None:
        q = PriorityJobQueue()
        with self.assertRaises(QueueError):
            q.enqueue("j1", True)  # type: ignore[arg-type]
        with self.assertRaises(QueueError):
            q.enqueue("j1", False)  # type: ignore[arg-type]
        with self.assertRaises(QueueError):
            q.enqueue("j1", 3.5)  # type: ignore[arg-type]
        with self.assertRaises(QueueError):
            q.enqueue("   ", 1)
        with self.assertRaises(QueueError):
            q.enqueue(123, 1)  # type: ignore[arg-type]
        self.assertEqual(len(q), 0)

    def test_negative_and_zero_priorities_ordering(self) -> None:
        q = PriorityJobQueue()
        q.enqueue("neg", -5)
        q.enqueue("zero", 0)
        q.enqueue("pos", 5)
        self.assertEqual([j.job_id for j in q.list_jobs()], ["pos", "zero", "neg"])


if __name__ == "__main__":
    unittest.main()
