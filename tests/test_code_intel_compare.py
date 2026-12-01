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
                                         "def g():", "    use(helper)"]

    def test_only_calls_inside_a_function_count(self):
        inside = {"enclosing": {"symbol": "f()."}}
        self.assertTrue(compare.is_call(None, "h", {"path": "a.py", "line": 3, **inside}, "helper"))
        self.assertFalse(compare.is_call(None, "h", {"path": "a.py", "line": 1}, "helper"))  # the import
        self.assertFalse(compare.is_call(None, "h", {"path": "a.py", "line": 5, **inside}, "helper"))  # passed as a value
        self.assertFalse(compare.is_call(None, "h", {"path": "a.py", "line": 9, **inside}, "helper"))


if __name__ == "__main__":
    unittest.main()
