"""Hidden tests for c09_file_manifest."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from c09_file_manifest import (
    ManifestError,
    diff_snapshots,
    format_diff_report,
    hash_file,
    load_manifest,
    scan_directory,
    update_manifest,
)


class TestFileManifestHidden(unittest.TestCase):
    def test_same_size_content_change_detected_as_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "config.txt"
            target.write_bytes(b"ABCD1234")
            snap1 = scan_directory(root)

            target.write_bytes(b"WXYZ1234")
            snap2 = scan_directory(root)

            diff = diff_snapshots(snap1, snap2)
            self.assertEqual(diff.modified, ("config.txt",))
            self.assertEqual(diff.added, ())
            self.assertEqual(diff.removed, ())

    def test_rename_reported_as_removed_and_added(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_path = root / "old_name.txt"
            old_path.write_text("identical-payload", encoding="utf-8")
            snap1 = scan_directory(root)

            old_path.rename(root / "new_name.txt")
            snap2 = scan_directory(root)

            diff = diff_snapshots(snap1, snap2)
            self.assertEqual(diff.removed, ("old_name.txt",))
            self.assertEqual(diff.added, ("new_name.txt",))
            self.assertEqual(diff.modified, ())

    def test_update_manifest_excludes_self_inside_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text("alpha", encoding="utf-8")
            manifest_path = root / "manifest.json"

            snap1, diff1 = update_manifest(root, manifest_path)
            self.assertEqual([r.rel_path for r in snap1.records], ["a.txt"])
            self.assertEqual(diff1.added, ("a.txt",))
            self.assertTrue(manifest_path.is_file())

            # Second update without file changes must report zero diff and still exclude manifest.json
            snap2, diff2 = update_manifest(root, manifest_path)
            self.assertEqual([r.rel_path for r in snap2.records], ["a.txt"])
            self.assertFalse(diff2.has_changes)
            self.assertEqual(
                format_diff_report(diff2),
                {"added": [], "removed": [], "modified": []},
            )

    def test_empty_directory_produces_no_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap1 = scan_directory(root)
            snap2 = scan_directory(root)
            self.assertEqual(snap1.records, ())
            diff = diff_snapshots(snap1, snap2)
            self.assertFalse(diff.has_changes)
            self.assertEqual(
                format_diff_report(diff),
                {"added": [], "removed": [], "modified": []},
            )

    def test_stable_lexicographical_sorting_across_nested_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = ["z/2.txt", "a/10.txt", "a/2.txt", "m.txt", "b/sub/c.txt"]
            for rel in paths:
                full = root / rel
                full.parent.mkdir(parents=True, exist_ok=True)
                full.write_text(rel, encoding="utf-8")

            snap1 = scan_directory(root)
            expected_sorted = sorted(paths)
            self.assertEqual([r.rel_path for r in snap1.records], expected_sorted)

            # Remove some, add some, modify some in arbitrary order
            (root / "z/2.txt").unlink()
            (root / "a/10.txt").unlink()
            (root / "m.txt").write_text("changed-m", encoding="utf-8")
            (root / "a/2.txt").write_text("changed-a2", encoding="utf-8")
            (root / "d.txt").write_text("new-d", encoding="utf-8")
            (root / "a/1.txt").write_text("new-a1", encoding="utf-8")

            snap2 = scan_directory(root)
            report = format_diff_report(diff_snapshots(snap1, snap2))
            self.assertEqual(report["added"], ["a/1.txt", "d.txt"])
            self.assertEqual(report["removed"], ["a/10.txt", "z/2.txt"])
            self.assertEqual(report["modified"], ["a/2.txt", "m.txt"])

    def test_symlinks_to_files_and_dirs_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            outside = Path(tmp) / "outside"
            root.mkdir()
            outside.mkdir()

            real_file = root / "real.txt"
            real_file.write_text("real", encoding="utf-8")
            secret_file = outside / "secret.txt"
            secret_file.write_text("secret", encoding="utf-8")

            file_link = root / "link_to_file.txt"
            dir_link = root / "link_to_dir"
            try:
                os.symlink(secret_file, file_link)
                os.symlink(outside, dir_link, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink creation unavailable in this environment: {exc}")

            snap = scan_directory(root)
            self.assertEqual([r.rel_path for r in snap.records], ["real.txt"])

    def test_invalid_inputs_and_corrupted_manifest_raise_manifest_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "does_not_exist"
            with self.assertRaises(ManifestError):
                scan_directory(missing)

            sample = root / "sample.txt"
            sample.write_text("ok", encoding="utf-8")
            with self.assertRaises(ManifestError):
                hash_file(sample, chunk_size=0)
            with self.assertRaises(ManifestError):
                hash_file(sample, chunk_size=True)  # type: ignore[arg-type]

            bad_json = root / "bad.json"
            bad_json.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ManifestError):
                load_manifest(bad_json)

            bad_schema = root / "bad_schema.json"
            bad_schema.write_text('{"version": 1, "records": [{"rel_path": "a", "size": true, "sha256": "' + "a" * 64 + '"}]}', encoding="utf-8")
            with self.assertRaises(ManifestError):
                load_manifest(bad_schema)


if __name__ == "__main__":
    unittest.main()
