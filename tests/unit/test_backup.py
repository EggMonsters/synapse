"""Deterministic tests for backup_manager (online backup, verify, prune, restore)."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import synapse_core.storage.backup as bm


def make_db(path, rows=3, wal=True):
    db = sqlite3.connect(str(path))
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, title TEXT)")
    for i in range(rows):
        db.execute("INSERT INTO tasks (title) VALUES (?)", (f"t{i}",))
    db.commit()
    return db  # left open on purpose (live WAL database)


def count(path):
    with closing(sqlite3.connect(str(path))) as db:
        return db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "tasks.sqlite3"
        self.live = make_db(self.db_path)
        self.addCleanup(self.live.close)
        self.bdir = self.root / "bk"

    def test_hot_backup_of_open_wal_db_includes_uncheckpointed_rows(self):
        self.assertTrue((self.root / "tasks.sqlite3-wal").exists())
        meta = bm.create_backup(self.db_path, self.bdir)
        bak = Path(meta["path"])
        self.assertTrue(bak.name.startswith("tasks-") and bak.name.endswith("-auto.sqlite3"))
        self.assertEqual(count(bak), 3)
        self.assertEqual(meta["task_count"], 3)
        self.assertFalse(list(self.bdir.glob("*-wal")) or list(self.bdir.glob("*.part")))
        side = json.loads(Path(str(bak) + ".json").read_text(encoding="utf-8"))
        for key in ("created", "source", "size_bytes", "sha256", "task_count"):
            self.assertIn(key, side)
        self.assertEqual(side["size_bytes"], bak.stat().st_size)
        self.assertEqual(side["sha256"], bm._sha256(bak))
        v = bm.verify_backup(bak)
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["integrity"], ["ok"])

    def test_default_dir_and_missing_source(self):
        meta = bm.create_backup(self.db_path, label="we ird/label!")
        self.assertEqual(Path(meta["path"]).parent, self.root / "backups")
        self.assertIn("we-ird-label", meta["name"])
        with self.assertRaises(FileNotFoundError):
            bm.create_backup(self.root / "nope.sqlite3", self.bdir)
        self.assertFalse((self.root / "nope.sqlite3").exists())
        with self.assertRaises(ValueError):
            bm.create_backup(self.db_path, self.bdir, keep=0)

    def test_prune_keeps_newest_and_removes_sidecars(self):
        names = []
        for i in range(5):
            self.live.execute("INSERT INTO tasks (title) VALUES ('x')")
            self.live.commit()
            names.append(bm.create_backup(self.db_path, self.bdir, keep=3)["name"])
        listed = bm.list_backups(self.bdir)
        self.assertEqual([e["name"] for e in listed], names[:1:-1])  # newest first
        self.assertEqual(len(list(self.bdir.glob("*.sqlite3"))), 3)
        self.assertEqual(len(list(self.bdir.glob("*.sqlite3.json"))), 3)
        self.assertEqual([e["task_count"] for e in listed], [8, 7, 6])

    def test_prune_ignores_other_databases(self):
        other = self.root / "other.sqlite3"
        odb = make_db(other, rows=1)
        self.addCleanup(odb.close)
        bm.create_backup(other, self.bdir, keep=1)
        for _ in range(3):
            bm.create_backup(self.db_path, self.bdir, keep=1)
        names = [e["name"] for e in bm.list_backups(self.bdir)]
        self.assertEqual(len(names), 2)
        self.assertEqual(sum(n.startswith("other-") for n in names), 1)

    def test_list_backups_empty_and_missing_dir(self):
        self.assertEqual(bm.list_backups(self.root / "absent"), [])
        self.assertEqual(bm.list_backups(self.root), [
            e for e in bm.list_backups(self.root)])  # tolerates non-backup dirs

    def test_verify_detects_tampering_missing_meta_and_corruption(self):
        bak = Path(bm.create_backup(self.db_path, self.bdir)["path"])
        # tampered content but still a valid SQLite file
        with closing(sqlite3.connect(str(bak))) as db:
            db.execute("INSERT INTO tasks (title) VALUES ('evil')")
            db.commit()
        v = bm.verify_backup(bak)
        self.assertFalse(v["ok"])
        self.assertFalse(v["sha256_ok"])
        self.assertTrue(v["integrity_ok"])
        # missing sidecar
        meta_file = Path(str(bak) + ".json")
        meta_file.unlink()
        v = bm.verify_backup(bak)
        self.assertFalse(v["ok"])
        self.assertIn("元数据", " ".join(v["errors"]))
        # garbage file with matching sha: integrity must still fail
        junk = self.bdir / "junk-1-x.sqlite3"
        junk.write_bytes(b"not a sqlite database" * 200)
        meta_file2 = Path(str(junk) + ".json")
        meta_file2.write_text(json.dumps({"sha256": bm._sha256(junk), "size_bytes": junk.stat().st_size}))
        v = bm.verify_backup(junk)
        self.assertTrue(v["sha256_ok"])
        self.assertFalse(v["integrity_ok"])
        self.assertFalse(v["ok"])
        self.assertFalse(bm.verify_backup(self.bdir / "ghost.sqlite3")["ok"])

    def test_restore_over_existing_creates_safety_snapshot(self):
        bak = bm.create_backup(self.db_path, self.bdir)["path"]
        for _ in range(4):
            self.live.execute("INSERT INTO tasks (title) VALUES ('later')")
        self.live.commit()
        self.assertEqual(count(self.db_path), 7)
        self.live.close()
        res = bm.restore_backup(bak, self.db_path)
        self.assertTrue(res["restored"])
        self.assertTrue(res["verification"]["ok"])
        self.assertEqual(count(self.db_path), 3)
        snap = res["safety_snapshot"]
        self.assertIn("-pre-restore", snap["name"])
        self.assertEqual(snap["task_count"], 7)
        self.assertEqual(count(snap["path"]), 7)
        self.assertTrue(bm.verify_backup(snap["path"])["ok"])
        with closing(sqlite3.connect(str(self.db_path))) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")

    def test_restore_into_new_target_and_without_snapshot(self):
        bak = bm.create_backup(self.db_path, self.bdir)["path"]
        target = self.root / "sub" / "restored.sqlite3"
        res = bm.restore_backup(bak, target)
        self.assertIsNone(res["safety_snapshot"])
        self.assertEqual(count(target), 3)
        self.assertEqual(res["task_count"], 3)
        self.assertFalse((target.parent / "backups").exists())

    def test_restore_refuses_corrupt_backup_and_leaves_target_untouched(self):
        bak = Path(bm.create_backup(self.db_path, self.bdir)["path"])
        raw = bytearray(bak.read_bytes())
        raw[-10:] = b"\x00" * 10
        bak.write_bytes(bytes(raw))
        before = count(self.db_path)
        with self.assertRaises(bm.BackupError):
            bm.restore_backup(bak, self.db_path)
        self.assertEqual(count(self.db_path), before)
        self.assertFalse((self.root / "backups").exists())
        with self.assertRaises(FileNotFoundError):
            bm.restore_backup(self.bdir / "ghost.sqlite3", self.db_path)

    def test_restore_verify_first_false_skips_checks_but_not_self_restore(self):
        bak = Path(bm.create_backup(self.db_path, self.bdir)["path"])
        Path(str(bak) + ".json").unlink()
        with self.assertRaises(bm.BackupError):
            bm.restore_backup(bak, self.root / "a.sqlite3")
        res = bm.restore_backup(bak, self.root / "a.sqlite3", verify_first=False)
        self.assertIsNone(res["verification"])
        self.assertEqual(count(self.root / "a.sqlite3"), 3)
        with self.assertRaises(bm.BackupError):
            bm.restore_backup(bak, bak, verify_first=False)

    def test_non_wal_and_no_tasks_table(self):
        plain = self.root / "plain.sqlite3"
        with closing(sqlite3.connect(str(plain))) as db:
            db.execute("CREATE TABLE other (x)")
            db.commit()
        meta = bm.create_backup(plain, self.bdir)
        self.assertIsNone(meta["task_count"])
        self.assertTrue(bm.verify_backup(meta["path"])["ok"])


if __name__ == "__main__":
    unittest.main()
