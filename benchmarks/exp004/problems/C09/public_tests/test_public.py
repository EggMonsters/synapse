"""Public tests for c09_file_manifest."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from c09_file_manifest import (
    diff_snapshots,
    format_diff_report,
    load_manifest,
    save_manifest,
    scan_directory,
)


class TestFileManifestPublic(unittest.TestCase):
    def test_scan_records_posix_relative_paths_and_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "b.txt").write_text("hello", encoding="utf-8")
            sub = root / "sub"
            sub.mkdir()
            (sub / "a.txt").write_text("world", encoding="utf-8")

            snap = scan_directory(root)
            self.assertEqual([r.rel_path for r in snap.records], ["b.txt", "sub/a.txt"])
            self.assertEqual(snap.records[0].size, 5)
            self.assertEqual(len(snap.records[0].sha256), 64)

    def test_diff_detects_added_removed_and_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "keep.txt").write_text("same", encoding="utf-8")
            (root / "edit.txt").write_text("v1", encoding="utf-8")
            (root / "drop.txt").write_text("gone", encoding="utf-8")
            snap1 = scan_directory(root)

            (root / "edit.txt").write_text("v2-longer", encoding="utf-8")
            (root / "drop.txt").unlink()
            (root / "add.txt").write_text("new", encoding="utf-8")
            snap2 = scan_directory(root)

            diff = diff_snapshots(snap1, snap2)
            self.assertTrue(diff.has_changes)
            self.assertEqual(
                format_diff_report(diff),
                {
                    "added": ["add.txt"],
                    "removed": ["drop.txt"],
                    "modified": ["edit.txt"],
                },
            )

    def test_save_and_load_manifest_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            root.mkdir()
            (root / "file.bin").write_bytes(b"\x00\x01\x02")
            snap = scan_directory(root)

            manifest_file = Path(tmp) / "manifest.json"
            save_manifest(snap, manifest_file)
            loaded = load_manifest(manifest_file)
            self.assertEqual(loaded, snap)


if __name__ == "__main__":
    unittest.main()
