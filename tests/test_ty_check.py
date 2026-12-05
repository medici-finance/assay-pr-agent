"""ci/ty_check.py: the advisory type check names what a change added and fails only when ty could not check."""
import contextlib
import importlib.util
import io
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest
import unittest.mock as mock
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "ci" / "ty_check.py"
WORKFLOW = ROOT / ".github" / "workflows" / "ty.yml"
BASELINE = ROOT / "ci" / "ty-baseline.txt"
PUBLISH = ROOT / "ci" / "publish-image.sh"
ONE = "src/a.py:1:5: error[invalid-assignment] Cannot assign to a method"
TWO = "src/a.py:2:9: warning[redundant-condition] `None` is always falsy"
KNOWN_ONE = "src/a.py: error[invalid-assignment] Cannot assign to a method"
KNOWN_TWO = "src/a.py: warning[redundant-condition] `None` is always falsy"
PATHS = ("src/**", "pyproject.toml", "uv.lock", "ci/ty_check.py", "ci/ty-baseline.txt", ".github/workflows/ty.yml")


def load():
    """ci/ty_check.py as a module, for the paths that need its constants or a patched interpreter."""
    spec = importlib.util.spec_from_file_location("ty_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def quoted(text):
    return shlex.quote(text.replace("%", "%%"))


def check(report, code, *, baseline=None, version="ty 9.9.9 (abc 2026-01-01)", version_code=0,
          cause="", env_extra=None, arguments=(), missing=False, before=""):
    """`before` is shell the stub runs before it prints the report."""
    """Runs the script against a ty stub that prints `report` and exits `code` from a check.

    baseline is the known diagnostics the script reads; None writes no baseline file. Returns the
    CompletedProcess and what the baseline file holds afterwards (None when there is none).
    """
    report = "".join(line + "\n" for line in report)
    with tempfile.TemporaryDirectory() as tmp:
        ty = Path(tmp, "ty")
        ty.write_text("#!/bin/sh\ncase \"$1\" in\n  --version) printf %s; printf %s >&2; exit %d;;\n"
                      "  *) %s printf %s; printf %s >&2; exit %d;;\nesac\n"
                      % (quoted(version), quoted(cause), version_code, before, quoted(report),
                         quoted(cause), code))
        if not missing:
            ty.chmod(0o755)
        baseline_file = Path(tmp, "baseline.txt")
        if baseline is not None:
            baseline_file.write_text("# known\n" + "".join(entry + "\n" for entry in baseline))
        env = {"PATH": os.environ["PATH"]}
        env.update(env_extra or {})
        run = subprocess.run([sys.executable, str(SCRIPT), "--ty", str(ty), "--baseline", str(baseline_file),
                              *arguments], cwd=str(ROOT), capture_output=True, text=True, env=env)
        return run, baseline_file.read_text() if baseline_file.exists() else None


def lines(report):
    return list(report) + ["Found %d diagnostics" % len(report)]


class ReportTests(unittest.TestCase):
    def test_a_reported_diagnostic_does_not_fail_and_the_new_one_is_named(self):
        run, _ = check(lines([ONE, TWO]), 1, baseline=[KNOWN_TWO])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("ty 9.9.9 (abc 2026-01-01): 2 diagnostics (1 errors, 1 warnings); "
                      "1 new, 0 resolved, 1 in ", run.stdout)
        self.assertIn("New diagnostics, not in the baseline:\n  " + ONE + "\n", run.stdout)
        self.assertNotIn("\n  " + TWO + "\n", run.stdout)
        self.assertNotIn("::warning", run.stdout)

    def test_outside_actions_the_new_diagnostic_is_only_listed(self):
        run, _ = check(lines([ONE]), 1, baseline=())
        self.assertNotIn("::", run.stdout)
        run, _ = check(lines([ONE]), 1, baseline=(), env_extra={"GITHUB_ACTIONS": "true"})
        self.assertIn("  " + ONE + "\n::warning file=src/a.py,line=1,col=5,"
                      "title=ty error[invalid-assignment]::Cannot assign to a method\n", run.stdout)

    def test_an_annotation_escapes_the_percent_a_workflow_command_reads(self):
        line = "src/a.py:3:1: error[invalid-argument-type] 100% of `x` is not `int`"
        run, _ = check(lines([line]), 1, baseline=(), env_extra={"GITHUB_ACTIONS": "true"})
        self.assertEqual(run.stdout.count("::warning"), 1)
        self.assertIn("::warning file=src/a.py,line=3,col=1,title=ty error[invalid-argument-type]::"
                      "100%25 of `x` is not `int`\n", run.stdout)

    def test_what_the_baseline_holds_is_not_new_and_nothing_is_listed(self):
        run, _ = check(lines([ONE, TWO]), 1, baseline=[KNOWN_ONE, KNOWN_TWO])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("0 new, 0 resolved, 2 in ", run.stdout)
        self.assertNotIn("New diagnostics", run.stdout)
        self.assertNotIn("No longer reported", run.stdout)

    def test_a_second_occurrence_of_a_known_diagnostic_is_new(self):
        run, _ = check(lines([ONE, ONE]), 1, baseline=[KNOWN_ONE])
        self.assertIn("1 new, 0 resolved, 1 in ", run.stdout)

    def test_a_diagnostic_the_baseline_holds_and_ty_no_longer_reports_is_resolved(self):
        run, _ = check(lines([ONE]), 1, baseline=[KNOWN_ONE, KNOWN_TWO])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("0 new, 1 resolved, 1 in ", run.stdout)
        self.assertIn("No longer reported; drop them from the baseline with `--update-baseline`:\n  "
                      + KNOWN_TWO + "\n", run.stdout)

    def test_a_clean_report_is_zero_of_everything(self):
        run, _ = check(["All checks passed!"], 0, baseline=[KNOWN_ONE])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("0 diagnostics (0 errors, 0 warnings); 0 new, 1 resolved, 0 in ", run.stdout)

    def test_update_baseline_writes_what_ty_reports_sorted_and_without_positions(self):
        run, written = check(lines([TWO, ONE, ONE]), 1, arguments=["--update-baseline"])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(written.splitlines()[0][:1], "#")
        self.assertEqual(written.splitlines()[1:], sorted([KNOWN_ONE, KNOWN_ONE, KNOWN_TWO]))
        self.assertIn("Baseline written: 3 entries.", run.stdout)

    def test_a_missing_baseline_reads_as_everything_new(self):
        run, written = check(lines([ONE]), 1)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("1 new, 0 resolved, 0 in ", run.stdout)
        self.assertIsNone(written)


class FailedRunTests(unittest.TestCase):
    def test_a_run_that_could_not_check_fails_and_shows_why(self):
        for code in (2, 101, 3):
            with self.subTest(code):
                run, _ = check([], code, cause="ty failed\n  Cause: Error loading configuration file")
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stdout, "")
                self.assertIn("did not complete a check (version exit 0, check exit %d)" % code, run.stderr)
                self.assertIn("This is not a type diagnostic.", run.stderr)
                self.assertIn("\n  ty failed\n    Cause: Error loading configuration file", run.stderr)

    def test_a_version_ty_does_not_answer_fails(self):
        run, _ = check(lines([ONE]), 1, baseline=(), version="", version_code=1)
        self.assertEqual(run.returncode, 2)
        self.assertIn("version exit 1, check exit 1", run.stderr)

    def test_a_report_without_tys_summary_is_unusable(self):
        for report in ([ONE], ["", ONE]):
            with self.subTest(report):
                run, _ = check(report, 1, baseline=())
                self.assertEqual(run.returncode, 2)
                self.assertIn("is unusable", run.stderr)
                self.assertIn(ONE, run.stderr)

    def test_a_report_whose_count_disagrees_with_its_listing_is_unusable(self):
        run, _ = check([ONE, "Found 2 diagnostics"], 1, baseline=())
        self.assertEqual(run.returncode, 2)
        self.assertIn("reported 2 diagnostics but its listing has 1", run.stderr)

    def test_a_report_that_claims_success_with_an_empty_listing_is_unusable(self):
        run, _ = check(["Found 1 diagnostic"], 0, baseline=())
        self.assertEqual(run.returncode, 2)
        self.assertIn("reported 1 diagnostics but its listing has 0", run.stderr)

    def test_a_line_that_is_not_a_diagnostic_is_unusable(self):
        run, _ = check(["warning: something else", "Found 0 diagnostics"], 0, baseline=())
        self.assertEqual(run.returncode, 2)
        self.assertIn("something else", run.stderr)

    def test_what_a_failed_run_shows_is_indented_so_no_line_becomes_a_workflow_command(self):
        run, _ = check([], 2, cause="ty failed\n::stop-commands::\n::error file=x::forged")
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("\n  ::stop-commands::\n  ::error file=x::forged\n", run.stderr)
        self.assertFalse([line for line in run.stderr.splitlines() if line.startswith("::")], run.stderr)

    def test_output_that_is_not_text_is_unusable_not_a_traceback(self):
        run, _ = check([], 1, baseline=(), before="printf '\\377\\n' >&2;")
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("Traceback", run.stderr)

    def test_a_baseline_that_cannot_be_written_fails_instead_of_raising(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = Path(tmp, "ty")
            ty.write_text("#!/bin/sh\ncase \"$1\" in --version) echo 'ty 9.9.9 (x)';; *) echo '%s'; "
                          "echo 'Found 1 diagnostic';; esac\n" % ONE)
            ty.chmod(0o755)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                # A directory is not a file to read, so the run goes on; writing it then cannot work.
                code = module.main(["--ty", str(ty), "--baseline", tmp, "--update-baseline"])
            self.assertEqual(code, 2)
            self.assertIn("the baseline could not be written:", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
            self.assertNotIn("Baseline written", out.getvalue())

    def test_a_ty_that_cannot_be_run_fails_instead_of_raising(self):
        run, _ = check([], 0, missing=True)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("ty could not be run:", run.stderr)
        self.assertIn("This is not a type diagnostic.", run.stderr)
        self.assertNotIn("Traceback", run.stderr)


class ConfigurationTests(unittest.TestCase):
    def test_ty_is_pinned_for_the_check_and_not_shipped_with_the_package(self):
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
        [pin] = pyproject["dependency-groups"]["dev"]
        self.assertRegex(pin, r"^ty==\d+\.\d+\.\d+$")
        self.assertEqual(pyproject["tool"]["ty"]["src"]["include"], ["src"])
        self.assertEqual(pyproject["tool"]["ty"]["environment"]["python-version"], "3.12")
        self.assertFalse(any(name.startswith("ty") for name in pyproject["project"]["dependencies"]))

    def test_the_check_runs_in_ci_only_when_its_inputs_change_and_fails_only_when_ty_cannot_check(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        # Nothing is published, so a superseded run is cancelled rather than queued.
        self.assertEqual(workflow["concurrency"], {"group": "ty-${{ github.ref }}", "cancel-in-progress": True})
        self.assertEqual(set(workflow[True]), {"pull_request", "push"})
        self.assertEqual(tuple(workflow[True]["pull_request"]["paths"]), PATHS)
        self.assertEqual(workflow[True]["push"], {"branches": ["main"], "paths": list(PATHS)})
        [job] = workflow["jobs"].values()
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertNotIn("permissions", job)
        self.assertNotIn("secrets.", yaml.safe_dump(job))
        self.assertNotIn("continue-on-error", yaml.safe_dump(job))
        self.assertLessEqual(job["timeout-minutes"], 15)
        uses = [step["uses"] for step in job["steps"] if "uses" in step]
        for reference in uses:
            self.assertRegex(reference, r"^[a-z-]+/[a-z-]+@[0-9a-f]{40}$")
        self.assertEqual(len(re.findall(r"@[0-9a-f]{40} # v\d", WORKFLOW.read_text())), len(uses))
        [checkout] = [step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        self.assertIs(checkout["with"]["persist-credentials"], False)
        [run] = [step for step in job["steps"] if "run" in step]
        self.assertEqual(run["run"], "uv run --frozen --python 3.12 python ci/ty_check.py")

    def test_ty_comes_from_beside_the_interpreter_or_is_named_never_from_the_path(self):
        module = load()
        # A ty on PATH is not taken: only the pinned one beside the interpreter, or the one named.
        with tempfile.TemporaryDirectory() as tmp:
            decoy = Path(tmp, "ty")
            decoy.write_text("#!/bin/sh\nexit 0\n")
            decoy.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": tmp}), \
                    mock.patch.object(sys, "executable", tmp + "/none/bin/python"), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertIsNone(module.ty_command(None))
                self.assertEqual(module.main(["--baseline", tmp + "/baseline"]), 2)
            self.assertIn("ty is not installed beside this interpreter", err.getvalue())
            self.assertIn("This is not a type diagnostic.", err.getvalue())
        self.assertEqual(module.ty_command("/named/ty"), "/named/ty")

    def test_a_ty_that_does_not_finish_fails_within_the_timeout(self):
        module = load()
        module.TIMEOUT = 1
        with tempfile.TemporaryDirectory() as tmp:
            ty = Path(tmp, "ty")
            ty.write_text("#!/bin/sh\nsleep 30\n")
            ty.chmod(0o755)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", str(ty), "--baseline", tmp + "/b"]), 2)
            self.assertIn("ty did not finish within 1 seconds. This is not a type diagnostic.",
                          err.getvalue())

    def test_the_baseline_is_what_the_script_writes(self):
        entries = [line for line in BASELINE.read_text().splitlines() if line.strip() and not line.startswith("#")]
        self.assertTrue(entries)
        self.assertEqual(entries, sorted(entries))
        for entry in entries:
            self.assertRegex(entry, r"^src/cursor_pr/[\w./]+: (error|warning)\[[a-z-]+\] \S")
            self.assertNotRegex(entry, r":\d+:\d+: ")

    def test_ci_streams_the_check_into_the_image_for_these_tests(self):
        script = PUBLISH.read_text()
        archive = script[script.index("tar "):script.index("docker run -i")]
        for path in ("ci/ty_check.py", "ci/ty-baseline.txt", "pyproject.toml"):
            self.assertRegex(archive, r"\s%s\s" % path.replace(".", r"\."))


if __name__ == "__main__":
    unittest.main()
