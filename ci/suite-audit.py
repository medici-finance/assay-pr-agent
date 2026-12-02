"""Measure the test suite: each test's run time and, with coverage installed, what each test covers.

Run from the repository root:

    out="$(mktemp -d)"
    uv run --frozen --python 3.12 python ci/suite-audit.py --out "$out/times.json"
    uv run --frozen --python 3.12 --with coverage==7.6.10 python ci/suite-audit.py --coverage --out "$out/coverage.json"

It runs the suite in this process as `python -m unittest discover -s tests` does and writes a JSON
report. Without --coverage: the time of every test and the slowest 5%. With --coverage: the line and
branch coverage of src/ and the tests whose covered lines and branches of src/ are a strict subset of
another test's, the groups of tests that cover exactly the same, and no per-test times, which the
tracer would skew; run it twice for both. Tests that fail or error are named, and left out of the
coverage comparison.

A strict subset is a candidate to look at, not a test to remove: a test can cover fewer lines than
another and still assert something the other does not. The list is also only approximate. Coverage
is per test function, so what a test covers through a subprocess, another thread, another asyncio
task, setUp or tearDown is not counted for it, and a test method inherited by several classes is counted once, under the
class that defines it. A test's time likewise leaves out setUpClass and setUpModule. Coverage is not
a dependency of the project; --coverage needs it supplied, as above.
"""
import argparse
import json
import os
import re
import sys
import time
import unittest
from collections import defaultdict


class _Timed(unittest.TextTestResult):
    times = []

    def startTest(self, test):
        self._began = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        self.times.append((test.id(), time.perf_counter() - self._began))


def _run(start):
    _Timed.times = []
    # As `python -m unittest` from the repository root: the working directory first on the path, not ci/.
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [os.getcwd()] + [entry for entry in sys.path if os.path.abspath(entry or ".") != here]
    suite = unittest.defaultTestLoader.discover(start)
    with open(os.devnull, "w") as quiet:
        result = unittest.TextTestRunner(resultclass=_Timed, verbosity=0, stream=quiet).run(suite)
    return result, list(_Timed.times)


def _context(test):
    """The coverage context of a test: its method under the class that defines it, which is how coverage's
    test_function contexts are named, also for a method a subclass inherits. A test that is no method
    (an import that failed in discovery) keeps its id. A failed subtest counts as its test method, whose
    context it ran in."""
    if isinstance(test, unittest.case._SubTest):  # It wraps the test it ran in, as test_case.
        test = test.test_case
    name = getattr(test, "_testMethodName", None)
    for cls in type(test).__mro__ if name else ():
        if name in vars(cls):
            return f"{cls.__module__}.{cls.__qualname__}.{name}"
    return test.id()


def _subsets(data, failed=frozenset()):
    """Each context (test) whose covered lines and arcs are a strict subset of another context's, and the
    groups of contexts that cover exactly the same. The contexts in failed are left out."""
    cover = defaultdict(set)
    files = data.measured_files()
    for name in files:
        for line, contexts in data.contexts_by_lineno(name).items():
            for context in contexts:
                if context and context not in failed:
                    cover[context].add((name, line))
    if data.has_arcs():
        for context in list(cover):
            data.set_query_contexts(["^" + re.escape(context) + "$"])
            for name in files:
                for arc in data.arcs(name) or ():
                    cover[context].add((name,) + arc)
        data.set_query_contexts(None)
    holders = defaultdict(set)
    for context, items in cover.items():
        for item in items:
            holders[item].add(context)
    found = {}
    for context, items in cover.items():
        rarest = min(items, key=lambda item: len(holders[item]))
        larger = [other for other in holders[rarest]
                  if other != context and len(cover[other]) > len(items) and items <= cover[other]]
        if larger:
            # By size, then by name: which of several equal ones are shown must not depend on set order.
            found[context] = sorted(larger, key=lambda other: (len(cover[other]), other))[:3]
    same = defaultdict(list)
    for context, items in cover.items():
        same[frozenset(items)].append(context)
    equal = sorted(sorted(group) for group in same.values() if len(group) > 1)
    return len(cover), found, equal


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tests", default="tests", help="the directory to discover tests in")
    parser.add_argument("--source", default="src", help="the code whose coverage is measured")
    parser.add_argument("--coverage", action="store_true", help="also measure per-test coverage (needs coverage)")
    parser.add_argument("--out", required=True, help="where to write the JSON report")
    args = parser.parse_args(argv)
    out_path = os.path.abspath(args.out)  # Before the suite runs: a test may change directory.

    measure = None
    if args.coverage:
        import coverage
        measure = coverage.Coverage(branch=True, source=[args.source], data_file=None)
        measure.set_option("run:dynamic_context", "test_function")
        measure.start()
    began = time.perf_counter()
    try:
        result, times = _run(args.tests)
    finally:
        if measure is not None:
            measure.stop()
    wall = time.perf_counter() - began

    failed = sorted(test.id() for test, _ in result.failures + result.errors)
    report = {
        "tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
        "skipped": len(result.skipped), "failed": failed,
        # Under the tracer the suite runs slower: that wall time is labelled so, not compared with a plain run.
        ("traced_wall_seconds" if measure is not None else "wall_seconds"): round(wall, 1),
    }
    if measure is None:
        times.sort(key=lambda row: -row[1])
        slowest = times[:max(1, -(-len(times) // 20))] if times else []
        report.update({
            "slowest_5_percent": [{"test": test, "seconds": round(seconds, 3)} for test, seconds in slowest],
            "slowest_5_percent_seconds": round(sum(seconds for _, seconds in slowest), 1),
            "times": {test: round(seconds, 4) for test, seconds in times},
        })
    else:
        import tempfile
        from coverage.exceptions import NoDataError
        try:
            with tempfile.TemporaryDirectory() as scratch:
                summary = os.path.join(scratch, "coverage.json")
                measure.json_report(outfile=summary)
                with open(summary) as read:
                    totals = json.load(read)["totals"]
        except NoDataError:
            # Nothing of --source ran in this process (a wrong path, or only subprocesses): still a report.
            totals = {"num_statements": 0, "num_branches": 0, "covered_lines": 0, "covered_branches": 0,
                      "percent_covered": 0.0}
        # Expected failures stop partway too: their coverage is as partial as a failure's.
        failing = frozenset(_context(test) for test, _ in result.failures + result.errors + result.expectedFailures)
        contexts, found, equal = _subsets(measure.get_data(), failing)
        statements, branches = totals["num_statements"], totals["num_branches"]
        report["coverage"] = {
            "combined_percent": round(totals["percent_covered"], 2),
            "line_percent": round(100 * totals["covered_lines"] / statements, 2) if statements else None,
            "branch_percent": round(100 * totals["covered_branches"] / branches, 2) if branches else None,
            "tests_with_coverage": contexts,
            "strict_subsets": [{"test": test, "within": larger} for test, larger in sorted(found.items())],
            "equal_coverage": equal,
        }
    with open(out_path, "w") as out:
        json.dump(report, out, indent=1)
    if measure is None:
        detail = f"slowest 5%: {report['slowest_5_percent_seconds']}s"
    else:
        cover = report["coverage"]
        detail = (f"lines {cover['line_percent']}%, branches {cover['branch_percent']}%, "
                  f"{len(cover['strict_subsets'])} strict subsets, {len(cover['equal_coverage'])} groups of equal coverage")
    seconds = report.get("wall_seconds", report.get("traced_wall_seconds"))
    print(f"Ran {report['tests']} tests in {seconds}s{' (traced)' if measure is not None else ''}; {detail}")
    for test in failed:
        print(f"FAILED {test}")
    return 0 if result.wasSuccessful() else 1


# Guarded: multiprocessing's spawn start method re-imports this module in every child it starts.
if __name__ == "__main__":
    sys.exit(main())
