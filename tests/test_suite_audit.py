"""ci/suite-audit.py: the per-test times, and with coverage the per-test subsets, on a small suite."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "ci" / "suite-audit.py"

SOURCE = '''
def double(value):
    if value < 0:
        return 0
    return value * 2
'''

TESTS = '''
import time, unittest
from sample import double

class SampleTests(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(double(2), 4)

    def test_positive_again(self):
        self.assertEqual(double(3), 6)

    def test_both_branches(self):
        self.assertEqual(double(2), 4)
        self.assertEqual(double(-1), 0)

    def test_slow(self):
        time.sleep(0.05)
'''


class SuiteAuditTests(unittest.TestCase):
    def audit(self, *flags, tests=TESTS, expect=0, hashseed=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "sample.py").write_text(SOURCE)
            (root / "tests").mkdir()
            (root / "tests" / "test_sample.py").write_text(tests)
            (root / "beside.py").write_text("NAME = 'beside the tests'\n")  # Found from the working directory.
            out = root / "audit.json"
            run = subprocess.run([sys.executable, str(SCRIPT), "--out", str(out), *flags], cwd=root,
                                 capture_output=True, text=True, timeout=120,
                                 # The sample's source first, in front of whatever path this run has, which may be
                                 # how coverage was supplied.
                                 env={"PATH": "/usr/bin:/bin", "PYTHONPATH": os.pathsep.join(
                                     [str(root / "src")] + [p for p in [os.environ.get("PYTHONPATH")] if p]),
                                      **({"PYTHONHASHSEED": str(hashseed)} if hashseed is not None else {})})
            self.assertEqual(run.returncode, expect, run.stdout + run.stderr)
            return json.loads(out.read_text()), run.stdout

    def test_every_test_is_timed_and_the_slowest_listed(self):
        report, printed = self.audit()
        self.assertEqual((report["tests"], report["failures"], report["errors"], report["failed"]), (4, 0, 0, []))
        self.assertEqual(len(report["times"]), 4)
        self.assertEqual(report["slowest_5_percent"][0]["test"], "test_sample.SampleTests.test_slow")
        self.assertGreaterEqual(report["slowest_5_percent"][0]["seconds"], 0.05)
        self.assertNotIn("coverage", report)
        self.assertIn("Ran 4 tests", printed)

    def test_the_working_directory_is_on_the_path_as_for_unittest(self):
        # `python -m unittest` puts the working directory first on the path; a script run would put ci/.
        importing = TESTS + "\n    def test_beside(self):\n        import beside\n        self.assertTrue(beside.NAME)\n"
        report, _ = self.audit(tests=importing)
        self.assertEqual((report["tests"], report["failed"]), (5, []))

    def test_the_runs_own_import_path_is_kept(self):
        # Fails when the child's PYTHONPATH replaces this run's: a package supplied through it (coverage,
        # for one) would be missing from the audit.
        with tempfile.TemporaryDirectory() as extra:
            Path(extra, "supplied.py").write_text("VALUE = 1\n")
            importing = TESTS + "\n    def test_supplied(self):\n        import supplied\n        self.assertEqual(supplied.VALUE, 1)\n"
            with patch.dict(os.environ, {"PYTHONPATH": extra}):
                report, _ = self.audit(tests=importing)
        self.assertEqual(report["failed"], [])

    def test_a_failing_test_is_named(self):
        failing = TESTS + "\n    def test_broken(self):\n        self.assertEqual(double(1), 3)\n"
        report, printed = self.audit(tests=failing, expect=1)
        self.assertEqual(report["failed"], ["test_sample.SampleTests.test_broken"])
        self.assertIn("FAILED test_sample.SampleTests.test_broken", printed)

    @unittest.skipUnless(importlib.util.find_spec("coverage"), "coverage is not a dependency; supply it with --with")
    def test_a_test_covering_less_of_the_same_code_is_listed_as_a_subset(self):
        report, _ = self.audit("--coverage")
        self.assertNotIn("times", report)  # Timed under the tracer they would mislead.
        coverage = report["coverage"]
        self.assertEqual(coverage["line_percent"], 100.0)
        self.assertEqual(coverage["branch_percent"], 100.0)
        # test_slow covers nothing of src/ and so is not a candidate; the two positive tests are within
        # test_both_branches, and cover exactly the same as each other.
        self.assertEqual(coverage["strict_subsets"],
                         [{"test": "test_sample.SampleTests.test_positive",
                           "within": ["test_sample.SampleTests.test_both_branches"]},
                          {"test": "test_sample.SampleTests.test_positive_again",
                           "within": ["test_sample.SampleTests.test_both_branches"]}])
        self.assertEqual(coverage["equal_coverage"],
                         [["test_sample.SampleTests.test_positive", "test_sample.SampleTests.test_positive_again"]])

    @unittest.skipUnless(importlib.util.find_spec("coverage"), "coverage is not a dependency; supply it with --with")
    def test_a_test_with_a_failing_subtest_is_left_out(self):
        # Fails when a failed subtest is matched by its own id, which carries the subtest's parameters: the
        # method's context, which covered the code, would stay in the comparison.
        subtests = TESTS + (
            "\n    def test_cases(self):\n        for value, expected in ((2, 4), (3, 7)):\n"
            "            with self.subTest(value=value):\n                self.assertEqual(double(value), expected)\n")
        report, _ = self.audit("--coverage", tests=subtests, expect=1)
        self.assertEqual([test.split(" ")[0] for test in report["failed"]], ["test_sample.SampleTests.test_cases"])
        compared = [row["test"] for row in report["coverage"]["strict_subsets"]]
        compared += [test for row in report["coverage"]["strict_subsets"] for test in row["within"]]
        compared += [test for group in report["coverage"]["equal_coverage"] for test in group]
        self.assertNotIn("test_sample.SampleTests.test_cases", compared)

    @unittest.skipUnless(importlib.util.find_spec("coverage"), "coverage is not a dependency; supply it with --with")
    def test_a_failing_test_named_test_case_is_not_taken_for_a_subtest(self):
        # Fails when a subtest is recognised by a `test_case` attribute alone: a failing test of that name
        # would be unwrapped to its own bound method and the audit would end without a report.
        named = TESTS + "\n    def test_case(self):\n        self.assertEqual(double(1), 3)\n"
        report, _ = self.audit("--coverage", tests=named, expect=1)
        self.assertEqual(report["failed"], ["test_sample.SampleTests.test_case"])
        compared = [row["test"] for row in report["coverage"]["strict_subsets"]]
        self.assertNotIn("test_sample.SampleTests.test_case", compared)

    @unittest.skipUnless(importlib.util.find_spec("coverage"), "coverage is not a dependency; supply it with --with")
    def test_which_equal_supersets_are_shown_does_not_depend_on_set_order(self):
        # Fails when ties are left in set order, which changes with the hash seed: four tests cover the same,
        # more than test_positive, and only three are shown.
        wider = TESTS + "".join(
            f"\n    def test_wide_{name}(self):\n        self.assertEqual((double(2), double(-1)), (4, 0))\n"
            for name in ("d", "a", "c", "b"))
        shown = set()
        for seed in range(6):
            report, _ = self.audit("--coverage", tests=wider, hashseed=seed)
            row = next(row for row in report["coverage"]["strict_subsets"]
                       if row["test"] == "test_sample.SampleTests.test_positive")
            shown.add(tuple(row["within"]))
        self.assertEqual(shown, {("test_sample.SampleTests.test_both_branches", "test_sample.SampleTests.test_wide_a",
                                  "test_sample.SampleTests.test_wide_b")})

    @unittest.skipUnless(importlib.util.find_spec("coverage"), "coverage is not a dependency; supply it with --with")
    def test_an_inherited_test_that_fails_in_a_subclass_is_left_out(self):
        # Fails when a failed test is matched by its id alone: the id names the subclass, while coverage
        # names the context after the class that defines the method, so the failed run would stay compared.
        inherited = TESTS + (
            "\n\nclass Shared:\n    expected = 4\n\n    def test_inherited(self):\n"
            "        self.assertEqual(double(2), self.expected)\n\n"
            "class Broken(Shared, unittest.TestCase):\n    expected = 5\n")
        report, _ = self.audit("--coverage", tests=inherited, expect=1)
        self.assertEqual(report["failed"], ["test_sample.Broken.test_inherited"])
        compared = [row["test"] for row in report["coverage"]["strict_subsets"]]
        compared += [test for row in report["coverage"]["strict_subsets"] for test in row["within"]]
        compared += [test for group in report["coverage"]["equal_coverage"] for test in group]
        self.assertNotIn("test_sample.Shared.test_inherited", compared)


if __name__ == "__main__":
    unittest.main()
