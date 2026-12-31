"""Deterministic tests for Synapse V2.1 code_health.py."""

import tempfile
import textwrap
import unittest
from pathlib import Path

import synapse_core.verification.code_health as ch

HERE = Path(__file__).resolve().parents[2]


def _src(text):
    return textwrap.dedent(text).lstrip("\n")


def _fn(report, qualname):
    return next(f for f in report["functions"] if f["qualname"] == qualname)


class FileAnalysisTests(unittest.TestCase):
    def test_complexity_counts_all_branch_kinds(self):
        r = ch.analyze_python_file(_src("""
            def simple():
                return 1

            def branchy(xs, a, b, c):
                if a and b or c:
                    pass
                for x in xs:
                    while x:
                        x -= 1
                try:
                    pass
                except ValueError:
                    pass
                with open("f") as fh:
                    pass
                y = 1 if a else 2
                return [i for i in xs if i if i > 1]
        """))
        self.assertTrue(r["ok"])
        self.assertEqual(_fn(r, "simple")["complexity"], 1)
        # 1 + if(1) + BoolOp(And:1 + Or:1) + for(1) + while(1) + except(1) + with(1) + ifexp(1) + 2 comp ifs = 11
        self.assertEqual(_fn(r, "branchy")["complexity"], 11)
        self.assertEqual(r["max_complexity"], 11)
        self.assertEqual(r["avg_complexity"], 6.0)

    def test_nested_and_methods_measured_independently(self):
        r = ch.analyze_python_file(_src("""
            import os
            from . import sibling

            class K:
                def m(self, a):
                    def inner(b):
                        if b:
                            return 1
                        return 2
                    if a:
                        return inner(a)
                    return 0
        """))
        self.assertEqual(_fn(r, "K.m")["complexity"], 2)
        self.assertEqual(_fn(r, "K.m.inner")["complexity"], 2)
        self.assertEqual(r["imports"], ["os", ".sibling"])
        self.assertGreaterEqual(_fn(r, "K.m")["lines"], 6)
        self.assertEqual(r["total_lines"], 12)

    def test_syntax_error_reported_not_raised(self):
        r = ch.analyze_python_file("x = 1\ndef broken(:\n    pass\n", "bad.py")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_line"], 2)
        self.assertEqual(r["path"], "bad.py")

    def test_path_input_and_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "m.py"
            p.write_text("def f():\n    return 1\n", encoding="utf-8")
            r = ch.analyze_python_file(str(p), "m.py")
            self.assertTrue(r["ok"])
            self.assertEqual(r["path"], "m.py")
            r2 = ch.analyze_python_file(p)
            self.assertEqual(len(r2["functions"]), 1)
            bad = ch.analyze_python_file(Path(tmp) / "nope.py")
            self.assertFalse(bad["ok"])

    def test_duplicate_hash_ignores_names_and_docstrings_but_not_logic(self):
        r = ch.analyze_python_file(_src("""
            def a(items, limit):
                '''doc a'''
                total = 0
                for item in items:
                    if item > limit:
                        total += item
                return total

            def b(values, cap):
                result = 0
                for v in values:
                    if v > cap:
                        result += v
                return result

            def c(items, limit):
                total = 0
                for item in items:
                    if item >= limit:
                        total += item
                return total
        """))
        a, b, c = (_fn(r, n)["body_hash"] for n in "abc")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)


class ProjectAnalysisTests(unittest.TestCase):
    def _make(self, tmp, files):
        root = Path(tmp)
        for rel, text in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        return root

    def test_exclusions_and_empty_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make(tmp, {
                "keep.py": "x = 1\n",
                ".venv/lib.py": "x = 1\n",
                "__pycache__/c.py": "x = 1\n",
                ".synapse/s.py": "x = 1\n",
                ".git/g.py": "x = 1\n",
                "sub/mod.py": "y = 2\n",
            })
            r = ch.analyze_project(tmp)
            paths = sorted(f["path"] for f in r["files"])
            self.assertEqual(paths, ["keep.py", "sub/mod.py"])
        with tempfile.TemporaryDirectory() as tmp:
            r = ch.analyze_project(tmp)
            self.assertEqual(r["max_complexity"], 0)
            self.assertEqual(r["avg_complexity"], 0.0)
            self.assertEqual(r["debt_items"], [])

    def test_high_complexity_and_long_function_debt(self):
        branches = "\n".join(f"    if x == {i}:\n        return {i}" for i in range(14))
        long_body = "\n".join(f"    v{i} = {i}" for i in range(105))
        with tempfile.TemporaryDirectory() as tmp:
            self._make(tmp, {
                "big.py": f"def cx(x):\n{branches}\n    return -1\n\ndef long_fn():\n{long_body}\n    return 0\n",
            })
            r = ch.analyze_project(tmp)
            syms = {h["symbol"]: h for h in r["high_complexity_functions"]}
            self.assertEqual(set(syms), {"cx", "long_fn"})
            self.assertEqual(syms["cx"]["complexity"], 15)
            self.assertEqual(r["max_complexity"], 15)
            cats = {(d["category"], d["symbol"], d["severity"]) for d in r["debt_items"]}
            self.assertIn(("high_complexity", "cx", "advisory"), cats)
            self.assertIn(("long_function", "long_fn", "advisory"), cats)
            for d in r["debt_items"]:
                self.assertEqual(set(d), {"severity", "category", "path", "symbol", "message", "metric"})

    def test_duplicates_across_files(self):
        body_a = "    t = 0\n    for i in xs:\n        if i > 1:\n            t += i\n    return t\n"
        body_b = "    acc = 0\n    for i in xs:\n        if i > 1:\n            acc += i\n    return acc\n"
        with tempfile.TemporaryDirectory() as tmp:
            self._make(tmp, {
                "a.py": f"def f(xs):\n{body_a}",
                "b.py": f"def g(xs):\n{body_b}",
                "c.py": "def h(xs):\n    return len(xs)\n",
            })
            r = ch.analyze_project(tmp)
            self.assertEqual(len(r["duplicate_functions"]), 1)
            grp = r["duplicate_functions"][0]
            self.assertEqual(grp["count"], 2)
            self.assertEqual([l["path"] for l in grp["locations"]], ["a.py", "b.py"])
            self.assertTrue(any(d["category"] == "duplicate_function" for d in r["debt_items"]))

    def test_circular_imports_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make(tmp, {
                "a.py": "import b\n",
                "b.py": "from c import thing\n",
                "c.py": "import a\n",
                "d.py": "import a\nimport os\n",
                "e.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import f\n",
                "f.py": "import e\n",
                "lazy.py": "def go():\n    import lazy2\n",
                "lazy2.py": "import lazy\n",
            })
            r = ch.analyze_project(tmp)
            cycles = [c["cycle"] for c in r["circular_imports"]]
            self.assertEqual(cycles, [["a", "b", "c", "a"]])
            blocking = [d for d in r["debt_items"] if d["category"] == "circular_import"]
            self.assertEqual(len(blocking), 1)
            self.assertEqual(blocking[0]["severity"], "blocking")
            self.assertEqual(r["summary"]["circular_import_count"], 1)

    def test_package_relative_imports_and_multiple_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make(tmp, {
                "pkg/__init__.py": "",
                "pkg/x.py": "from . import y\n",
                "pkg/y.py": "from .x import foo\n",
            })
            r = ch.analyze_project(tmp)
            self.assertEqual([c["cycle"] for c in r["circular_imports"]], [["pkg.x", "pkg.y", "pkg.x"]])
        graph = {"a": ["b", "c"], "b": ["a", "c"], "c": ["a"], "s": ["s"]}
        cycles = ch.find_circular_imports(graph)
        self.assertEqual(cycles, [
            ["a", "b", "a"], ["a", "b", "c", "a"], ["a", "c", "a"], ["s", "s"],
        ])

    def test_syntax_error_is_blocking_debt_and_summary_is_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make(tmp, {"bad.py": "def (:\n", "ok.py": "def f():\n    return 1\n"})
            r = ch.analyze_project(tmp)
            self.assertEqual(r["summary"]["files_failed"], 1)
            self.assertEqual(r["debt_items"][0]["severity"], "blocking")
            self.assertEqual(r["debt_items"][0]["category"], "syntax_error")
            self.assertFalse(any("score" in k for k in r["summary"]))

    def test_explicit_files_and_determinism(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make(tmp, {"a.py": "def f():\n    return 1\n", "b.py": "def g():\n    return 2\n"})
            r = ch.analyze_project(tmp, files=["b.py"])
            self.assertEqual([f["path"] for f in r["files"]], ["b.py"])
            self.assertEqual(ch.analyze_project(tmp), ch.analyze_project(tmp))

    def test_real_codebase_self_check(self):
        r = ch.analyze_project(HERE)
        s = r["summary"]
        print(
            f"\n[code_health self-check] files={s['files_parsed']}/{s['files_scanned']} "
            f"functions={s['total_functions']} max_cx={s['max_complexity']} "
            f"avg_cx={s['avg_complexity']} dup_groups={s['duplicate_group_count']} "
            f"cycles={s['circular_import_count']} debt={s['debt_total']} "
            f"(blocking={s['debt_blocking']})"
        )
        self.assertGreater(s["files_parsed"], 10)
        self.assertEqual(s["files_failed"], 0)
        self.assertIn("synapse_core/verification/code_health.py", [f["path"] for f in r["files"]])
        self.assertGreater(s["total_functions"], 50)


if __name__ == "__main__":
    unittest.main()
