import tempfile
import unittest
from pathlib import Path

from c15_ttl_store import ManualClock, TTLStore


class TestPublicTTLStore(unittest.TestCase):
    def test_basic_set_get_and_expire_with_manual_clock(self) -> None:
        clock = ManualClock(1000.0)
        store = TTLStore(clock=clock)
        store.set("session", "abc", ttl=30.0)
        self.assertEqual(store.get("session"), "abc")

        clock.advance(29.0)
        self.assertEqual(store.get("session"), "abc")

        clock.advance(2.0)
        self.assertIsNone(store.get("session"))
        self.assertFalse(store.exists("session"))

    def test_expired_record_does_not_resurrect_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "store.json"
            clock = ManualClock(500.0)
            store = TTLStore(clock=clock)
            store.set("ephemeral", "v1", ttl=10.0)
            store.save(snapshot)

            clock.advance(25.0)
            reloaded = TTLStore.from_file(snapshot, clock=clock)
            self.assertIsNone(reloaded.get("ephemeral"))
            self.assertEqual(reloaded.keys(), [])

    def test_permanent_record_survives_time_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "store.json"
            clock = ManualClock(100.0)
            store = TTLStore(clock=clock)
            store.set("config", {"mode": "prod"}, ttl=None)
            store.save(snapshot)

            clock.advance(10_000.0)
            reloaded = TTLStore.from_file(snapshot, clock=clock)
            self.assertEqual(reloaded.get("config"), {"mode": "prod"})

    def test_expires_exactly_at_deadline(self) -> None:
        clock = ManualClock(200.0)
        store = TTLStore(clock=clock)
        store.set("token", "xyz", ttl=5.0)
        clock.set(205.0)
        self.assertFalse(store.exists("token"))
        self.assertEqual(store.get("token", "expired"), "expired")


if __name__ == "__main__":
    unittest.main()
