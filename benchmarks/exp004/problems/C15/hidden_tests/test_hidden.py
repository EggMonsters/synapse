import json
import tempfile
import unittest
from pathlib import Path

from c15_ttl_store import ManualClock, StoredRecord, TTLStore, is_expired, load_records, save_records


class TestHiddenTTLStore(unittest.TestCase):
    def test_exact_deadline_boundary_across_memory_save_and_load(self) -> None:
        self.assertTrue(is_expired(100.0, 100.0))
        self.assertFalse(is_expired(100.0, 99.999))
        self.assertFalse(is_expired(None, 999999.0))

        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "exact.json"
            clock = ManualClock(100.0)
            store = TTLStore(clock=clock)
            store.set("k", "v", ttl=20.0)
            store.save(snapshot)

            clock.set(120.0)
            self.assertFalse(store.exists("k"))
            self.assertEqual(store.keys(), [])
            self.assertEqual(load_records(snapshot, now=120.0), [])

            reloaded = TTLStore.from_file(snapshot, clock=clock)
            self.assertFalse(reloaded.exists("k"))

    def test_permanent_records_preserved_across_multiple_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "perm.json"
            clock = ManualClock(10.0)
            store = TTLStore(clock=clock)
            store.set("forever", [1, 2, 3], ttl=None)
            store.set("temp", "gone", ttl=5.0)
            self.assertEqual(store.save(snapshot), 2)

            clock.advance(50.0)
            s2 = TTLStore.from_file(snapshot, clock=clock)
            self.assertEqual(s2.keys(), ["forever"])
            self.assertEqual(s2.get("forever"), [1, 2, 3])
            self.assertEqual(s2.save(snapshot), 1)

            clock.advance(100_000.0)
            s3 = TTLStore.from_file(snapshot, clock=clock)
            self.assertEqual(s3.get("forever"), [1, 2, 3])

    def test_zero_ttl_never_visible_and_never_resurrects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "zero.json"
            clock = ManualClock(300.0)
            store = TTLStore(clock=clock)
            store.set("k", "initial", ttl=100.0)
            store.set("k", "zero_life", ttl=0)
            store.set("k2", "zero_float", ttl=0.0)

            self.assertFalse(store.exists("k"))
            self.assertFalse(store.exists("k2"))
            self.assertEqual(store.keys(), [])
            self.assertEqual(store.save(snapshot), 0)

            reloaded = TTLStore.from_file(snapshot, clock=clock)
            self.assertFalse(reloaded.exists("k"))
            self.assertFalse(reloaded.exists("k2"))
            self.assertEqual(reloaded.keys(), [])

    def test_recovery_does_not_extend_remaining_lifetime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "no_extend.json"
            clock = ManualClock(100.0)
            store = TTLStore(clock=clock)
            store.set("job", "active", ttl=50.0)

            clock.set(120.0)
            self.assertEqual(store.save(snapshot), 1)

            clock.set(130.0)
            reloaded = TTLStore.from_file(snapshot, clock=clock)
            self.assertEqual(reloaded.get("job"), "active")

            clock.set(149.5)
            self.assertEqual(reloaded.get("job"), "active")

            clock.set(150.0)
            self.assertIsNone(reloaded.get("job"))
            self.assertFalse(reloaded.exists("job"))

    def test_saved_while_alive_but_expired_before_reload_stays_gone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "downtime.json"
            clock = ManualClock(1000.0)
            store = TTLStore(clock=clock)
            store.set("short", "s", ttl=10.0)
            store.set("long", "l", ttl=100.0)
            self.assertEqual(store.save(snapshot), 2)

            clock.set(1050.0)
            reloaded = TTLStore.from_file(snapshot, clock=clock)
            self.assertIsNone(reloaded.get("short"))
            self.assertEqual(reloaded.get("long"), "l")
            self.assertEqual(reloaded.keys(), ["long"])

    def test_snapshot_persists_absolute_expires_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "abs.json"
            recs = [
                StoredRecord(key="live", value=1, expires_at=250.0),
                StoredRecord(key="dead", value=2, expires_at=200.0),
                StoredRecord(key="perm", value=3, expires_at=None),
            ]
            saved = save_records(snapshot, recs, now=200.0)
            self.assertEqual(saved, 2)

            raw = json.loads(snapshot.read_text(encoding="utf-8"))
            by_key = {entry["key"]: entry for entry in raw["records"]}
            self.assertEqual(set(by_key.keys()), {"live", "perm"})
            self.assertEqual(by_key["live"]["expires_at"], 250.0)
            self.assertIsNone(by_key["perm"]["expires_at"])

    def test_stored_none_value_distinguished_from_missing_and_delete(self) -> None:
        clock = ManualClock(50.0)
        store = TTLStore(clock=clock)
        store.set("nullable", None, ttl=10.0)
        self.assertTrue(store.exists("nullable"))
        self.assertIsNone(store.get("nullable", default="missing"))
        self.assertTrue(store.delete("nullable"))
        self.assertFalse(store.delete("nullable"))
        self.assertEqual(store.get("nullable", default="missing"), "missing")

    def test_validation_rejects_negative_ttl_and_negative_advance(self) -> None:
        clock = ManualClock(0.0)
        store = TTLStore(clock=clock)
        with self.assertRaises(ValueError):
            store.set("bad", 1, ttl=-1.0)
        with self.assertRaises(ValueError):
            store.set("bad_bool", 1, ttl=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            clock.advance(-5.0)

    def test_overwrite_updates_expiration_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "overwrite.json"
            clock = ManualClock(10.0)
            store = TTLStore(clock=clock)
            store.set("k", "v1", ttl=5.0)
            clock.set(12.0)
            store.set("k", "v2", ttl=None)
            store.save(snapshot)

            clock.set(100_000.0)
            reloaded = TTLStore.from_file(snapshot, clock=clock)
            self.assertEqual(reloaded.get("k"), "v2")


if __name__ == "__main__":
    unittest.main()
