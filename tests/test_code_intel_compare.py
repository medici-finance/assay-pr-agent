"""code-intel/compare.py (spike tooling): columns sent to the service use each indexer's encoding."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest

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
                                         "def g():", "    use(helper)", "    x = use(helper) or helper()"]
        compare._lines[("h", "b.go")] = ['func f() { s := "é"; helper() }']

    def ref(self, path, line, column, inside=True):
        return {"path": path, "line": line, "column": column, **({"enclosing": {"symbol": "f()."}} if inside else {})}

    def test_only_calls_at_the_occurrence_count(self):
        self.assertTrue(compare.is_call(None, "h", self.ref("a.py", 3, 12), "helper"))
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 1, 15, inside=False), "helper"))  # the import
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 5, 9), "helper"))  # passed as a value
        # Passed as a value, with a call of the same name elsewhere on the line: not a call here.
        line = compare._lines[("h", "a.py")][5]
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 6, line.index("helper") + 1), "helper"))
        self.assertTrue(compare.is_call(None, "h", self.ref("a.py", 6, line.rindex("helper") + 1), "helper"))
        self.assertFalse(compare.is_call(None, "h", self.ref("a.py", 9, 1), "helper"))

    def test_column_in_the_indexers_encoding(self):
        line = compare._lines[("h", "b.go")][0]
        column = len(line[:line.index("helper")].encode("utf-8")) + 1  # é is two bytes
        self.assertTrue(compare.is_call(None, "h", self.ref("b.go", 1, column), "helper"))
        self.assertFalse(compare.is_call(None, "h", self.ref("b.go", 1, line.index("helper") + 1), "helper"))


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

if __name__ == "__main__":
    unittest.main()
