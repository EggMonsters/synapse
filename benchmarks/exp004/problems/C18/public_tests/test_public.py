"""Public contract tests for c18_build_graph."""

from __future__ import annotations

import unittest

from c18_build_graph.executor import BuildExecutor
from c18_build_graph.graph import BuildGraph
from c18_build_graph.model import BuildExecutionError, TargetSpec


class TestPublicBuildGraph(unittest.TestCase):
    def test_initial_build_and_unchanged_rebuild(self) -> None:
        graph = BuildGraph()
        calls: list[str] = []
        graph.set_target(TargetSpec("a", (), lambda _: (calls.append("a"), "v1")[1], "f1"))
        graph.set_target(TargetSpec("b", ("a",), lambda d: (calls.append("b"), d["a"] + "+b")[1], "f1"))

        executor = BuildExecutor(graph)
        first = executor.build()
        self.assertEqual(first.executed, ["a", "b"])
        self.assertEqual(first.snapshot_version, 1)
        self.assertEqual(executor.store.current().outputs, {"a": "v1", "b": "v1+b"})

        second = executor.build()
        self.assertEqual(second.executed, [])
        self.assertEqual(second.skipped, ["a", "b"])
        self.assertEqual(second.snapshot_version, 1)
        self.assertEqual(calls, ["a", "b"])

    def test_leaf_change_rebuilds_transitive_dependents(self) -> None:
        graph = BuildGraph()
        val = {"a": "1"}
        graph.set_target(TargetSpec("a", (), lambda _: val["a"], "1"))
        graph.set_target(TargetSpec("b", ("a",), lambda d: d["a"] + "-b", "1"))
        graph.set_target(TargetSpec("c", ("b",), lambda d: d["b"] + "-c", "1"))

        executor = BuildExecutor(graph)
        executor.build()

        val["a"] = "2"
        graph.update_input("a", "2")
        res = executor.build()

        self.assertEqual(res.executed, ["a", "b", "c"])
        self.assertEqual(executor.store.current().outputs["c"], "2-b-c")

    def test_failed_build_does_not_publish_new_snapshot(self) -> None:
        graph = BuildGraph()
        should_fail = {"flag": False}
        graph.set_target(TargetSpec("a", (), lambda _: "ok" if not should_fail["flag"] else "new", "1"))

        def build_b(deps: dict[str, str]) -> str:
            if should_fail["flag"]:
                raise RuntimeError("boom")
            return deps["a"] + "-b"

        graph.set_target(TargetSpec("b", ("a",), build_b, "1"))
        executor = BuildExecutor(graph)
        executor.build()
        before = executor.store.current()

        should_fail["flag"] = True
        graph.update_input("a", "2")
        with self.assertRaises(BuildExecutionError):
            executor.build()

        after = executor.store.current()
        self.assertEqual(after.version, before.version)
        self.assertEqual(after.outputs, before.outputs)


if __name__ == "__main__":
    unittest.main()
