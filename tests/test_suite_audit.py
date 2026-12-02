"""ci/suite-audit.py: the per-test times, and with coverage the per-test subsets, on a small suite."""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
    def audit(self, *flags, tests=TESTS, expect=0):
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
                                 env={"PYTHONPATH": str(root / "src"), "PATH": "/usr/bin:/bin"})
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


if __name__ == "__main__":
    unittest.main()
