"""Public contract tests for c17_dir_tree."""

from __future__ import annotations

import unittest

from c17_dir_tree.tree import DirectoryTree


class TestPublicDirectoryTree(unittest.TestCase):
    def test_add_and_lookup_paths(self) -> None:
        tree = DirectoryTree()
        src = tree.add_dir(tree.root_id, "src", node_id="src")
        core = tree.add_dir(src, "core", node_id="core")

        self.assertEqual(tree.get_path(src), "/src")
        self.assertEqual(tree.get_path(core), "/src/core")
        self.assertEqual(tree.resolve_path("/src/core"), "core")

    def test_move_removes_old_path_from_search(self) -> None:
        tree = DirectoryTree()
        old_parent = tree.add_dir(tree.root_id, "old", node_id="old")
        new_parent = tree.add_dir(tree.root_id, "new", node_id="new")
        target = tree.add_dir(old_parent, "docs", node_id="docs")

        tree.move_dir(target, new_parent)

        self.assertEqual(tree.get_path(target), "/new/docs")
        self.assertIsNone(tree.resolve_path("/old/docs"))
        self.assertEqual(tree.search("docs"), ["/new/docs"])

    def test_invalid_name_rejected(self) -> None:
        tree = DirectoryTree()
        with self.assertRaises(ValueError):
            tree.add_dir(tree.root_id, "bad/name")


if __name__ == "__main__":
    unittest.main()
