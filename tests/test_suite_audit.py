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

    def test_both_branches(self):
        self.assertEqual(double(2), 4)
        self.assertEqual(double(-1), 0)

    def test_slow(self):
        time.sleep(0.2)
'''


class SuiteAuditTests(unittest.TestCase):
    def audit(self, *flags):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "sample.py").write_text(SOURCE)
            (root / "tests").mkdir()
            (root / "tests" / "test_sample.py").write_text(TESTS)
            out = root / "audit.json"
            run = subprocess.run([sys.executable, str(SCRIPT), "--out", str(out), *flags], cwd=root,
                                 capture_output=True, text=True, timeout=120,
                                 env={"PYTHONPATH": str(root / "src"), "PATH": "/usr/bin:/bin"})
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(out.read_text()), run.stdout

    def test_every_test_is_timed_and_the_slowest_listed(self):
        report, printed = self.audit()
        self.assertEqual((report["tests"], report["failures"], report["errors"]), (3, 0, 0))
        self.assertEqual(len(report["times"]), 3)
        self.assertEqual(report["slowest_5_percent"][0]["test"], "test_sample.SampleTests.test_slow")
        self.assertGreaterEqual(report["slowest_5_percent"][0]["seconds"], 0.2)
        self.assertNotIn("coverage", report)
        self.assertIn("Ran 3 tests", printed)

    @unittest.skipUnless(importlib.util.find_spec("coverage"), "coverage is not a dependency; supply it with --with")
    def test_a_test_covering_less_of_the_same_code_is_listed_as_a_subset(self):
        report, _ = self.audit("--coverage")
        self.assertNotIn("times", report)  # Timed under the tracer they would mislead.
        coverage = report["coverage"]
        self.assertEqual(coverage["line_percent"], 100.0)
        self.assertEqual(coverage["branch_percent"], 100.0)
        # test_slow covers nothing of src/ and so is not a candidate; test_positive is within test_both_branches.
        self.assertEqual(coverage["strict_subsets"],
                         [{"test": "test_sample.SampleTests.test_positive",
                           "within": ["test_sample.SampleTests.test_both_branches"]}])


if __name__ == "__main__":
    unittest.main()
