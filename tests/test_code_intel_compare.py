"""code-intel/compare.py (spike tooling): columns sent to the service use each indexer's encoding."""
import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SPEC = spec_from_file_location("code_intel_compare", Path(__file__).resolve().parent.parent / "code-intel" / "compare.py")
compare = module_from_spec(SPEC)
SPEC.loader.exec_module(compare)


class ColumnTests(unittest.TestCase):
    def test_ascii_is_the_same_everywhere(self):
        for path in ("a.py", "a.ts", "a.go", "a.rs", "A.java"):
            self.assertEqual(compare.column(path, "x = helper(1)", "helper"), 5)

    def test_utf8_languages_count_bytes(self):
        text = 's := "café" + helper()'  # é is 2 bytes in UTF-8, 1 UTF-16 unit
        self.assertEqual(compare.column("a.go", text, "helper"), text.index("helper") + 2)
        self.assertEqual(compare.column("a.rs", text, "helper"), text.index("helper") + 2)

    def test_utf16_languages_count_code_units(self):
        text = 'x = "😀" + helper()'  # one code point, two UTF-16 units, four UTF-8 bytes
        self.assertEqual(compare.column("a.py", text, "helper"), text.index("helper") + 2)
        self.assertEqual(compare.column("a.ts", text, "helper"), text.index("helper") + 2)
        self.assertEqual(compare.column("a.go", text, "helper"), text.index("helper") + 4)

    def test_missing_name(self):
        self.assertIsNone(compare.column("a.py", "x = 1", "helper"))


class ReferenceRowTests(unittest.TestCase):
    def test_module_level_and_enclosed_references_sort_together(self):
        result = {"results": [
            {"path": "a.py", "line": 3, "enclosing": {"symbol": "m().f()."}},
            {"path": "a.py", "line": 3},  # module level: no enclosing symbol
            {"path": "a.py", "line": 1, "enclosing": None},
        ]}
        self.assertEqual(compare.reference_rows(result),
                         [("a.py", 1, None), ("a.py", 3, None), ("a.py", 3, "m().f().")])


class CallTests(unittest.TestCase):
    def setUp(self):
        compare._lines.clear()
        compare._lines[("h", "a.py")] = ["from m import helper", "def f():", "    return helper(1)",
                                         "def g():", "    use(helper)", "    x = use(helper) or helper()",
                                         "def k():", "    return h(1)"]
        compare._lines[("h", "b.go")] = ['func f() { s := "é"; helper() }']

    def ref(self, path, line, column, inside=True):
        return {"path": path, "line": line, "column": column, **({"enclosing": {"symbol": "f()."}} if inside else {})}

    def test_only_calls_at_the_occurrence_count(self):
        self.assertTrue(compare.is_call(None, "h", self.ref("a.py", 3, 12)))
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 1, 15, inside=False)))  # the import
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 5, 9)))  # passed as a value
        # Passed as a value, with a call of the same name elsewhere on the line: not a call here.
        line = compare._lines[("h", "a.py")][5]
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 6, line.index("helper") + 1)))
        self.assertTrue(compare.is_call(None, "h", self.ref("a.py", 6, line.rindex("helper") + 1)))
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 9, 1)))

    def test_a_call_through_an_alias_counts(self):
        # `from m import helper as h`: SCIP reports h(1) as a reference to helper itself.
        self.assertTrue(compare.is_call(None, "h", self.ref("a.py", 8, 12)))

    def test_a_name_with_a_combining_mark_or_joiner(self):
        compare._lines[("h", "m.js")] = ["function k() {", "  return cafe\u0301(1) + a\u200db(2);", "}"]
        line = compare._lines[("h", "m.js")][1]
        for name in ("cafe\u0301", "a\u200db"):
            self.assertTrue(compare.is_call(None, "h", self.ref("m.js", 2, line.index(name) + 1)), name)

    def test_a_name_that_starts_with_a_non_ascii_letter(self):
        compare._lines[("h", "u.py")] = ["def k():", "    return \u00e9tat(1)"]
        self.assertTrue(compare.is_call(None, "h", self.ref("u.py", 2, 12)))

    def test_column_in_the_indexers_encoding(self):
        line = compare._lines[("h", "b.go")][0]
        column = len(line[:line.index("helper")].encode("utf-8")) + 1  # é is two bytes
        self.assertTrue(compare.is_call(None, "h", self.ref("b.go", 1, column)))
        self.assertFalse(compare.is_call(None, "h", self.ref("b.go", 1, line.index("helper") + 1)))


class QueryOutputTests(unittest.TestCase):
    def test_records_split_on_newlines_only_and_bad_ones_are_marked(self):
        from unittest import mock
        ci = compare.CodeIntel("bin", "data", "r", "scratch", "")
        path = "odd\u0085name\u2028.py"
        out = "\n".join([json.dumps({"load_ms": 1}), json.dumps({"ms": 1, "result": {"status": "ok", "results": [
            {"path": path, "line": 1}]}}), "{broken", ""])
        with mock.patch.object(compare.subprocess, "run", return_value=mock.Mock(stdout=out)):
            load, answers = ci.query("sha", [{}, {}])
        self.assertEqual(load, {"load_ms": 1})
        self.assertEqual(answers[0]["result"]["results"][0]["path"], path)
        self.assertEqual(answers[1]["result"]["status"], "unparsable")


class CharIndexTests(unittest.TestCase):
    def test_round_trip(self):
        for path in ("a.go", "a.py"):
            text = 'x = "é😀" + helper()'
            column = compare.encoded_column(path, text, text.index("helper"))
            self.assertEqual(compare.char_index(path, text, column), text.index("helper"))

    def test_invalid_bytes_count_once_in_utf8(self):
        text = b'f(); /* caf\xe9 */ helper()'.decode("utf-8", errors="surrogateescape")
        byte_column = b'f(); /* caf\xe9 */ helper()'.index(b"helper") + 1
        self.assertEqual(compare.char_index("a.go", text, byte_column), text.index("helper"))


class FunctionAroundTests(unittest.TestCase):
    def test_python_and_go(self):
        py = ["import os", "", "def outer(a):", "    if a:", "        return a", "", "x = 1"]
        self.assertEqual(compare.function_around(py, 5), "outer")
        self.assertIsNone(compare.function_around(py, 7))
        go = ["package m", "", "func (r *Reg) handle(id string) *Handle {", "\treturn nil", "}"]
        self.assertEqual(compare.function_around(go, 4), "handle")

    def test_classes_and_statements_are_not_functions(self):
        py = ["class Test(unittest.TestCase):", "    x = run(1)"]
        self.assertIsNone(compare.function_around(py, 2, "t.py"))
        java = ["class A {", "  public static int helper(int a) {", "    return compute(a);", "  }", "}"]
        self.assertEqual(compare.function_around(java, 3, "A.java"), "helper")
        self.assertIsNone(compare.function_around(["    return compute(a);"], 1, "A.java"))

class GuardLineTests(unittest.TestCase):
    def test_the_module_level_function_is_found(self):
        # edit_evidence names a guard's function only when it is module level: a method or a
        # nested function of the same name earlier in the file is not it.
        lines = ["class A:", "    def check(self):", "        return 1", "", "def check(x):", "    return x",
                 "async def f(y):", "    return y"]
        self.assertEqual(compare.module_function_line("m.py", lines, "check"), 5)
        self.assertEqual(compare.module_function_line("m.py", lines, "f"), 7)  # a one-letter name too
        self.assertIsNone(compare.module_function_line("m.py", lines, "missing"))

    def test_the_implementation_after_overload_stubs(self):
        # edit_evidence does not count typing.overload stubs, which come before the implementation.
        lines = ["@overload", "def g(x: int) -> int: ...", "@overload", "def g(x: str) -> str: ...",
                 "def g(x):", "    return x"]
        self.assertEqual(compare.module_function_line("m.py", lines, "g"), 5)

    def test_a_def_inside_a_later_string_is_not_the_function(self):
        lines = ["def helper(x):", "    return x", "", 'EXAMPLE = """', "def helper(x):", "    pass", '"""']
        self.assertEqual(compare.module_function_line("m.py", lines, "helper"), 1)

    def test_a_file_with_a_byte_order_mark(self):
        self.assertEqual(compare.module_function_line("m.py", ["\ufeffimport os", "def helper(x):", "    return x"],
                                                      "helper"), 2)

    def test_a_file_that_does_not_parse_is_not_asked(self):
        self.assertIsNone(compare.module_function_line("m.py", ["def helper(x:", "    return x"], "helper"))


class MergeTests(unittest.TestCase):
    """compare_merge and compare_calls on a real repository, with the index and code-intel stubbed."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = self.root = Path(self.dir.name)

        def git(*args):
            return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@e",
                                   "-c", "commit.gpgsign=false", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        (root / "a.py").write_text("def helper(x):\n    if x is None:\n        return 0\n    return x\n")
        git("add", "-A")
        git("commit", "-qm", "base")
        git("checkout", "-qb", "topic")
        (root / "a.py").write_text("def helper(x):\n    return x\n\n\ndef user():\n    return helper(1)\n")
        git("commit", "-qam", "head")
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", "-m", "merge", "topic")
        self.merge = git("rev-parse", "HEAD")
        self.args = SimpleNamespace(checkout=str(root), cache_dir=str(root / "cache"))
        for name, value in (("build", None), ("lookup", [("a.py", 1, "def helper(x):")])):
            patcher = mock.patch.object(compare.repo_index, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def code_intel(self, state):
        ci = mock.Mock()
        ci.index.return_value = {"state": state, "wall_seconds": 0, "indexers": []}
        ci.query.side_effect = lambda sha, queries: ({"load_ms": 1}, [
            {"ms": 1, "result": {"status": "ok", "symbol": "`a`/helper().", "results": [{"path": "a.py", "line": 1}]}}
            for _ in queries])
        return ci

    def test_a_ready_head_is_compared(self):
        rows, timing = compare.compare_merge(self.args, self.code_intel("ready"), self.merge)
        definitions = [r for r in rows if r["type"] == "definition" and r["term"] == "helper"]
        self.assertEqual(definitions[0]["scip"]["status"], "ok")
        self.assertEqual(timing["scip"]["state"], "ready")
        # The removed guard's signal names its function; SCIP is asked at its declaration.
        guards = [r for r in rows if r.get("kind") == "guard"]
        self.assertEqual([(g["term"], g["line"], g["scip_enclosing"]["status"]) for g in guards], [("helper", 1, "ok")])

    def test_a_head_scip_could_not_index_keeps_its_rows(self):
        # The current answer may be the only one: the rows stay, with SCIP's answer not_indexed.
        for run, sha in ((compare.compare_merge, self.merge), (lambda *a: compare.compare_calls(*a, 5), self.merge)):
            ci = self.code_intel("failed")
            rows, timing = run(self.args, ci, sha)
            definitions = [r for r in rows if r["type"] == "definition" and r["term"] == "helper"]
            self.assertTrue(definitions, rows)
            self.assertEqual(definitions[0]["scip"]["status"], "not_indexed")
            self.assertEqual(definitions[0]["current"]["locations"], [("a.py", 1)])
            self.assertEqual(timing["scip"]["state"], "failed")
            ci.query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
