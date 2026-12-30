"""Hidden verification tests for c18_build_graph."""

from __future__ import annotations

import unittest

from c18_build_graph.executor import BuildExecutor
from c18_build_graph.graph import BuildGraph
from c18_build_graph.model import BuildExecutionError, CycleError, TargetSpec


class TestHiddenBuildGraph(unittest.TestCase):
    def test_only_changed_leaf_and_transitive_downstream_rebuild(self) -> None:
        graph = BuildGraph()
        calls: list[str] = []
        leaf_val = {"x": "v1"}

        graph.set_target(TargetSpec("leaf", (), lambda _: (calls.append("leaf"), leaf_val["x"])[1], "1"))
        graph.set_target(TargetSpec("mid1", ("leaf",), lambda d: (calls.append("mid1"), d["leaf"] + ":m1")[1], "1"))
        graph.set_target(TargetSpec("mid2", ("mid1",), lambda d: (calls.append("mid2"), d["mid1"] + ":m2")[1], "1"))
        graph.set_target(TargetSpec("top", ("mid2",), lambda d: (calls.append("top"), d["mid2"] + ":top")[1], "1"))
        graph.set_target(TargetSpec("indep", (), lambda _: (calls.append("indep"), "static")[1], "1"))
        graph.set_target(TargetSpec("indep_child", ("indep",), lambda d: (calls.append("indep_child"), d["indep"] + ":c")[1], "1"))

        executor = BuildExecutor(graph)
        first = executor.build()
        self.assertEqual(first.snapshot_version, 1)
        calls.clear()

        leaf_val["x"] = "v2"
        graph.update_input("leaf", "2")
        second = executor.build()

        self.assertEqual(second.executed, ["leaf", "mid1", "mid2", "top"])
        self.assertEqual(sorted(second.skipped), ["indep", "indep_child"])
        self.assertEqual(calls, ["leaf", "mid1", "mid2", "top"])
        self.assertEqual(executor.store.current().outputs["top"], "v2:m1:m2:top")
        self.assertEqual(executor.store.current().outputs["indep_child"], "static:c")

    def test_diamond_dependency_executes_join_node_exactly_once(self) -> None:
        graph = BuildGraph()
        calls: list[str] = []
        state = {"a": "1", "b": "1", "c": "1"}

        graph.set_target(TargetSpec("a", (), lambda _: (calls.append("a"), state["a"])[1], "1"))
        graph.set_target(TargetSpec("b", ("a",), lambda d: (calls.append("b"), d["a"] + state["b"])[1], "1"))
        graph.set_target(TargetSpec("c", ("a",), lambda d: (calls.append("c"), d["a"] + state["c"])[1], "1"))
        graph.set_target(TargetSpec("d", ("b", "c"), lambda d: (calls.append("d"), f"{d['b']}|{d['c']}")[1], "1"))

        executor = BuildExecutor(graph)
        executor.build()

        # Case 1: root of diamond changes
        calls.clear()
        state["a"] = "2"
        graph.update_input("a", "2")
        res1 = executor.build()
        self.assertEqual(calls.count("d"), 1)
        self.assertEqual(res1.executed.count("d"), 1)
        self.assertEqual(set(res1.executed), {"a", "b", "c", "d"})
        self.assertEqual(executor.store.current().outputs["d"], "21|21")

        # Case 2: both branches change simultaneously
        calls.clear()
        state["b"] = "9"
        state["c"] = "8"
        graph.update_input("b", "9")
        graph.update_input("c", "8")
        res2 = executor.build()
        self.assertEqual(calls.count("d"), 1)
        self.assertEqual(res2.executed.count("d"), 1)
        self.assertEqual(set(res2.executed), {"b", "c", "d"})
        self.assertEqual(executor.store.current().outputs["d"], "29|28")

    def test_no_change_performs_zero_executions_and_preserves_version(self) -> None:
        graph = BuildGraph()
        counter = {"n": 0}
        graph.set_target(TargetSpec("x", (), lambda _: (counter.__setitem__("n", counter["n"] + 1), "ok")[1], "fp"))
        graph.set_target(TargetSpec("y", ("x",), lambda d: (counter.__setitem__("n", counter["n"] + 1), d["x"])[1], "fp"))

        executor = BuildExecutor(graph)
        executor.build()
        self.assertEqual(counter["n"], 2)

        res = executor.build()
        self.assertEqual(res.executed, [])
        self.assertEqual(res.skipped, ["x", "y"])
        self.assertEqual(res.snapshot_version, 1)
        self.assertEqual(counter["n"], 2)

    def test_cycle_rejected_before_any_execution_or_publication(self) -> None:
        graph = BuildGraph()
        calls: list[str] = []
        graph.set_target(TargetSpec("ok", (), lambda _: (calls.append("ok"), 1)[1], "1"))
        graph.set_target(TargetSpec("p", ("q",), lambda d: (calls.append("p"), d["q"])[1], "1"))
        graph.set_target(TargetSpec("q", ("p",), lambda d: (calls.append("q"), d["p"])[1], "1"))

        executor = BuildExecutor(graph)
        with self.assertRaises(CycleError):
            executor.build()

        self.assertEqual(calls, [])
        self.assertEqual(executor.store.current().version, 0)
        self.assertEqual(executor.store.current().outputs, {})

    def test_self_cycle_and_missing_dependency_rejected(self) -> None:
        g1 = BuildGraph()
        g1.set_target(TargetSpec("self_loop", ("self_loop",), lambda d: d, "1"))
        with self.assertRaises(CycleError):
            g1.topological_order()

        g2 = BuildGraph()
        g2.set_target(TargetSpec("orphan", ("missing",), lambda d: d, "1"))
        with self.assertRaises(ValueError):
            g2.topological_order()

    def test_failure_preserves_previous_snapshot_and_subsequent_fix_succeeds(self) -> None:
        graph = BuildGraph()
        mode = {"a": "v1", "fail_c": False}
        graph.set_target(TargetSpec("a", (), lambda _: mode["a"], "1"))
        graph.set_target(TargetSpec("b", ("a",), lambda d: d["a"] + "-b", "1"))

        def build_c(deps: dict[str, str]) -> str:
            if mode["fail_c"]:
                raise RuntimeError("compile error")
            return deps["b"] + "-c"

        graph.set_target(TargetSpec("c", ("b",), build_c, "1"))
        executor = BuildExecutor(graph)
        first = executor.build()
        self.assertEqual(first.snapshot_version, 1)

        mode["a"] = "v2"
        mode["fail_c"] = True
        graph.update_input("a", "2")
        with self.assertRaises(BuildExecutionError):
            executor.build()

        snap_after_fail = executor.store.current()
        self.assertEqual(snap_after_fail.version, 1)
        self.assertEqual(snap_after_fail.outputs, {"a": "v1", "b": "v1-b", "c": "v1-b-c"})
        self.assertEqual(snap_after_fail.input_fingerprints["a"], "1")

        # Recovery build must still detect "a" as changed relative to published snapshot v1
        mode["fail_c"] = False
        recovered = executor.build()
        self.assertEqual(recovered.executed, ["a", "b", "c"])
        self.assertEqual(recovered.snapshot_version, 2)
        self.assertEqual(executor.store.current().outputs, {"a": "v2", "b": "v2-b", "c": "v2-b-c"})

    def test_snapshot_isolation_from_caller_mutation(self) -> None:
        graph = BuildGraph()
        graph.set_target(TargetSpec("bag", (), lambda _: {"items": [1, 2]}, "1"))
        executor = BuildExecutor(graph)
        executor.build()

        snap = executor.store.current()
        snap.outputs["bag"]["items"].append(999)
        self.assertEqual(executor.store.current().outputs["bag"]["items"], [1, 2])


if __name__ == "__main__":
    unittest.main()
