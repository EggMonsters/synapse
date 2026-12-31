"""Unit tests for consolidated synapse_core.common utilities."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import timezone
from pathlib import Path

from synapse_core.common import (
    append_reason,
    atomic_write_json,
    clean_path_list,
    extract_context_files,
    fetch_dicts,
    get_repo_root,
    is_loopback_url,
    normalize_rel_path,
    parse_iso_ts,
    parse_json_list,
    parse_json_obj,
    sha256_file,
    sha256_text,
    strip_matching_quotes,
    table_columns,
    table_exists,
    today_utc,
    truncate_text,
    utc_now,
)


class CommonUtilitiesTests(unittest.TestCase):
    def test_time_helpers(self):
        ts = utc_now()
        dt = parse_iso_ts(ts)
        self.assertIsNotNone(dt)
        self.assertEqual(dt.tzinfo, timezone.utc)
        self.assertEqual(len(today_utc()), 10)
        self.assertEqual(parse_iso_ts("2026-01-01T00:00:00Z").tzinfo, timezone.utc)
        self.assertIsNone(parse_iso_ts("not-a-timestamp"))

    def test_json_helpers(self):
        self.assertEqual(parse_json_list('["a", "b"]'), ["a", "b"])
        self.assertEqual(parse_json_list("{bad"), [])
        self.assertEqual(parse_json_obj('{"k": 1}'), {"k": 1})
        self.assertEqual(parse_json_obj("[1,2]"), {})
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "out.json"
            atomic_write_json(target, {"ok": True}, sort_keys=True)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})

    def test_loopback_detection(self):
        self.assertTrue(is_loopback_url("http://127.0.0.1:8765/v1"))
        self.assertTrue(is_loopback_url("http://localhost:8787"))
        self.assertTrue(is_loopback_url("http://[::1]:8080/v1"))
        self.assertFalse(is_loopback_url("https://api.deepseek.com/v1"))
        self.assertFalse(is_loopback_url(""))

    def test_paths_and_headers(self):
        self.assertTrue((get_repo_root() / "synapse.py").is_file())
        self.assertEqual(normalize_rel_path(r".\src\foo.py:10-20"), "src/foo.py")
        self.assertEqual(normalize_rel_path("bar.py (AST:fn)"), "bar.py")
        self.assertEqual(clean_path_list(["./a\\b.py", "a/b.py"], "files"), ["a/b.py"])
        ctx = "--- 文件: a.py ---\ncode\n--- 文件: b.py ---\ncode"
        self.assertEqual(extract_context_files(ctx), ("a.py", "b.py"))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "x.txt"
            p.write_text("hello", encoding="utf-8")
            self.assertEqual(sha256_file(p), sha256_text("hello"))

    def test_text_helpers(self):
        self.assertEqual(truncate_text("abcdef", 4), "abc…")
        self.assertEqual(append_reason("a", "b"), "a · b")
        self.assertEqual(append_reason("a · b", "b"), "a · b")
        self.assertEqual(strip_matching_quotes('"hello"'), "hello")

    def test_sqlite_helpers(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.assertFalse(table_exists(db, "items"))
        db.execute("CREATE TABLE items (id INTEGER, name TEXT)")
        db.execute("INSERT INTO items VALUES (1, 'alpha')")
        self.assertTrue(table_exists(db, "items"))
        self.assertEqual(table_columns(db, "items"), {"id", "name"})
        self.assertEqual(fetch_dicts(db, "SELECT * FROM items"), [{"id": 1, "name": "alpha"}])


if __name__ == "__main__":
    unittest.main()
