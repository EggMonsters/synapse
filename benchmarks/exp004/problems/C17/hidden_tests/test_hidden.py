"""Hidden verification tests for c17_dir_tree."""

from __future__ import annotations

import unittest

from c17_dir_tree.path_cache import PathCache
from c17_dir_tree.tree import DirectoryTree


class TestHiddenDirectoryTree(unittest.TestCase):
    def _build_sample_tree(self) -> DirectoryTree:
        tree = DirectoryTree()
        a = tree.add_dir(tree.root_id, "a", node_id="a")
        b = tree.add_dir(tree.root_id, "b", node_id="b")
        c = tree.add_dir(a, "c", node_id="c")
        d = tree.add_dir(c, "d", node_id="d")
        tree.add_dir(d, "leaf", node_id="leaf")
        tree.add_dir(a, "sibling", node_id="sibling")
        tree.add_dir(b, "keep", node_id="keep")
        return tree

    def test_move_updates_entire_subtree_and_invalidates_old_paths(self) -> None:
        tree = self._build_sample_tree()
        tree.move_dir("c", "b")

        self.assertEqual(tree.get_path("c"), "/b/c")
        self.assertEqual(tree.get_path("d"), "/b/c/d")
        self.assertEqual(tree.get_path("leaf"), "/b/c/d/leaf")
        self.assertEqual(
            tree.list_subtree_paths("c"),
            ["/b/c", "/b/c/d", "/b/c/d/leaf"],
        )

        for stale in ("/a/c", "/a/c/d", "/a/c/d/leaf"):
            self.assertIsNone(tree.resolve_path(stale))

        self.assertEqual(tree.resolve_path("/b/c/d/leaf"), "leaf")
        self.assertEqual(tree.search("leaf"), ["/b/c/d/leaf"])
        self.assertEqual(tree.search("/a/c"), [])

    def test_siblings_and_unrelated_paths_unchanged_after_move(self) -> None:
        tree = self._build_sample_tree()
        tree.move_dir("c", "b")

        self.assertEqual(tree.get_path("sibling"), "/a/sibling")
        self.assertEqual(tree.resolve_path("/a/sibling"), "sibling")
        self.assertEqual(tree.get_path("keep"), "/b/keep")
        self.assertEqual(tree.resolve_path("/b/keep"), "keep")
        self.assertEqual(tree.search("sibling"), ["/a/sibling"])

    def test_duplicate_sibling_name_rejected_without_mutating_tree(self) -> None:
        tree = self._build_sample_tree()
        tree.add_dir("b", "c", node_id="b_c")
        before_paths = tree.search("")
        before_a_children = tree.list_children("a")
        before_b_children = tree.list_children("b")

        with self.assertRaises(ValueError):
            tree.move_dir("c", "b")

        self.assertEqual(tree.search(""), before_paths)
        self.assertEqual(tree.list_children("a"), before_a_children)
        self.assertEqual(tree.list_children("b"), before_b_children)
        self.assertEqual(tree.get_path("c"), "/a/c")
        self.assertEqual(tree.get_path("leaf"), "/a/c/d/leaf")
        self.assertEqual(tree.resolve_path("/a/c"), "c")
        self.assertEqual(tree.resolve_path("/b/c"), "b_c")

    def test_cycle_into_self_and_descendant_rejected_without_mutation(self) -> None:
        tree = self._build_sample_tree()
        before_paths = tree.search("")
        before_a_children = tree.list_children("a")

        with self.assertRaises(ValueError):
            tree.move_dir("c", "c")
        with self.assertRaises(ValueError):
            tree.move_dir("c", "d")
        with self.assertRaises(ValueError):
            tree.move_dir("c", "leaf")

        self.assertEqual(tree.search(""), before_paths)
        self.assertEqual(tree.list_children("a"), before_a_children)
        self.assertEqual(tree.get_path("c"), "/a/c")
        self.assertEqual(tree.get_path("leaf"), "/a/c/d/leaf")

    def test_move_back_and_reuse_old_path_for_new_directory(self) -> None:
        tree = self._build_sample_tree()
        tree.move_dir("c", "b")
        new_c = tree.add_dir("a", "c", node_id="new_c")

        self.assertEqual(tree.resolve_path("/a/c"), new_c)
        self.assertEqual(tree.resolve_path("/b/c"), "c")
        self.assertEqual(tree.search("/c"), ["/a/c", "/b/c", "/b/c/d", "/b/c/d/leaf"])

    def test_move_same_parent_is_noop_and_root_move_rejected(self) -> None:
        tree = self._build_sample_tree()
        before = tree.search("")
        tree.move_dir("c", "a")
        self.assertEqual(tree.search(""), before)
        with self.assertRaises(ValueError):
            tree.move_dir(tree.root_id, "a")

    def test_path_cache_set_path_evicts_stale_reverse_entry(self) -> None:
        cache = PathCache()
        cache.set_path("n1", "/alpha/beta")
        cache.set_path("n1", "/gamma/beta")

        self.assertIsNone(cache.get_node_id("/alpha/beta"))
        self.assertEqual(cache.get_node_id("/gamma/beta"), "n1")
        self.assertEqual(cache.search("beta"), ["/gamma/beta"])

    def test_unicode_directory_names_move_cleanly(self) -> None:
        tree = DirectoryTree()
        p1 = tree.add_dir(tree.root_id, "项目", node_id="p1")
        p2 = tree.add_dir(tree.root_id, "归档", node_id="p2")
        sub = tree.add_dir(p1, "文档", node_id="sub")
        child = tree.add_dir(sub, "设计", node_id="child")

        tree.move_dir(sub, p2)
        self.assertEqual(tree.get_path(child), "/归档/文档/设计")
        self.assertIsNone(tree.resolve_path("/项目/文档/设计"))
        self.assertEqual(tree.search("设计"), ["/归档/文档/设计"])


if __name__ == "__main__":
    unittest.main()
