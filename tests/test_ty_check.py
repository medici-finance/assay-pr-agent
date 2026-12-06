"""ci/ty_check.py: the advisory type check names what a change added and fails only when ty could not check."""
import contextlib
import importlib.util
import io
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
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
# The stub ty answers --version with the version pyproject.toml pins: the script refuses any other.
PINNED = re.search(r'"ty==(\d+\.\d+\.\d+)"', (ROOT / "pyproject.toml").read_text())[1]
VERSION = "ty %s (abc 2026-01-01)" % PINNED
PATHS = ("src/**", "pyproject.toml", "ty.toml", "uv.lock", "ci/ty_check.py", "ci/ty-baseline.txt", ".github/workflows/ty.yml")


def load():
    """ci/ty_check.py as a module, for the paths that need its constants or a patched interpreter."""
    spec = importlib.util.spec_from_file_location("ty_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(report, code, *, baseline=None, version=VERSION, version_code=0,
          cause="", env_extra=None, arguments=(), missing=False, before="", timeout=30):
    """Runs the script against a ty stub that answers `--version` with `version` (exiting `version_code`)
    and a check with `report` (the lines) and exit `code`, after running the shell `before`.

    `cause` is what the stub also writes to standard error. baseline is the known diagnostics the
    script reads; None writes no baseline file. Returns the CompletedProcess and what the baseline
    file holds afterwards (None when there is none).
    """
    report = "".join(line + "\n" for line in report)

    def prints(text):
        # One quoted word for printf's `%s`, so nothing in the text is read as a format.
        return "printf %s " + shlex.quote(text)

    with tempfile.TemporaryDirectory() as tmp:
        ty = Path(tmp, "ty")
        ty.write_text("#!/bin/sh\n"
                      'case "$1" in\n'
                      "  --version) " + prints(version) + "; " + prints(cause) + " >&2; exit " + str(version_code) + ";;\n"
                      "  *) " + before + " " + prints(report) + "; " + prints(cause) + " >&2; exit " + str(code) + ";;\n"
                      "esac\n")
        if not missing:
            ty.chmod(0o755)
        baseline_file = Path(tmp, "baseline.txt")
        if baseline is not None:
            baseline_file.write_text("# known\n" + "".join(entry + "\n" for entry in baseline))
        env = {"PATH": os.environ["PATH"]}
        env.update(env_extra or {})
        run = subprocess.run([sys.executable, str(SCRIPT), "--ty", str(ty), "--baseline", str(baseline_file),
                              *arguments], cwd=str(ROOT), capture_output=True, timeout=timeout, env=env)
        # The script's output is not translated either, so a raw carriage return in it would be seen.
        run.stdout, run.stderr = run.stdout.decode(), run.stderr.decode()
        return run, baseline_file.read_bytes().decode() if baseline_file.exists() else None


def write_ty(directory, report, code=1):
    """A ty stub in `directory`: a fixed version, then `report` and exit `code` from a check, as it is."""
    ty = Path(directory, "ty")
    ty.write_text("#!/bin/sh\ncase \"$1\" in\n  --version) echo %s;;\n  *) printf %%s %s; exit %d;;\nesac\n"
                  % (shlex.quote(VERSION), shlex.quote("".join(line + "\n" for line in report)), code))
    ty.chmod(0o755)
    return str(ty)


def lines(report):
    return list(report) + ["Found %d diagnostics" % len(report)]


class ReportTests(unittest.TestCase):
    def test_a_reported_diagnostic_does_not_fail_and_the_new_one_is_named(self):
        run, _ = check(lines([ONE, TWO]), 1, baseline=[KNOWN_TWO])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(VERSION + ": 2 diagnostics (1 errors, 1 warnings); "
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
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("1 new, 0 resolved, 1 in ", run.stdout)

    def test_when_some_occurrences_are_known_no_occurrence_is_given_a_place(self):
        # The baseline keeps no positions, so which of several occurrences is new is not known: the
        # unchanged one must not be annotated as if it were.
        later = "src/a.py:9:3: error[invalid-assignment] Cannot assign to a method"
        run, _ = check(lines([ONE, later]), 1, baseline=[KNOWN_ONE], env_extra={"GITHUB_ACTIONS": "true"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("1 new, 0 resolved, 1 in ", run.stdout)
        self.assertIn("\n  " + KNOWN_ONE + "  (1 of the 2 occurrences below are new; which is not known)\n"
                      "  " + ONE + "\n  " + later + "\n", run.stdout)
        self.assertNotIn("::warning file=", run.stdout)
        self.assertIn("\n::warning title=ty error[invalid-assignment]::src/a.py: Cannot assign to a method. "
                      "1 of the 2 occurrences in this file are new, and which is not known. The complete list "
                      "is in the log.\n", run.stdout)
        run, _ = check(lines([later, "src/a.py:2:1: error[invalid-assignment] Cannot assign to a method"]), 1,
                       baseline=(), env_extra={"GITHUB_ACTIONS": "true"})
        # Two new ones and nothing known: both are new, and both get their place.
        self.assertEqual(run.stdout.count("::warning file="), 2)

    def test_a_version_line_that_ends_after_the_version_is_the_pinned_one(self):
        # A build without a hash and a date in its version line is still that version.
        bare = "ty " + VERSION.split()[1]
        run, _ = check(lines([ONE]), 1, baseline=[KNOWN_ONE], version=bare)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(bare + ": 1 diagnostics (1 errors, 0 warnings); 0 new, 0 resolved, 1 in ", run.stdout)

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
        # The header and the count are comments; what follows is the report, sorted.
        self.assertEqual([entry for entry in written.splitlines() if not entry.startswith("#")],
                         sorted([KNOWN_ONE, KNOWN_ONE, KNOWN_TWO]))
        self.assertIn("Baseline written: 3 entries.", run.stdout)
        # One line ending, on every system the baseline is written from.
        self.assertNotIn("\r", written)

    def test_update_baseline_keeps_a_non_empty_baseline_when_ty_reports_nothing(self):
        # A ty that quietly stopped reading src/ must not empty the baseline.
        run, written = check(["All checks passed!"], 0, baseline=[KNOWN_ONE], arguments=["--update-baseline"])
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("The baseline was not written: ty reports nothing while the baseline holds 1.", run.stderr)
        self.assertIn("This is not a type diagnostic.", run.stderr)
        self.assertNotIn("Baseline written", run.stdout)
        self.assertEqual(written.splitlines()[1:], [KNOWN_ONE])

    def test_a_ty_that_is_not_the_pinned_version_does_not_check(self):
        # A baseline is only comparable with the ty that wrote it.
        run, written = check(lines([ONE]), 1, baseline=[KNOWN_ONE], version="ty 9.9.9 (x)", arguments=["--update-baseline"])
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("ty 9.9.9 (x) is not the ty pyproject.toml pins (ty %s)." % VERSION.split()[1], run.stderr)
        self.assertIn("This is not a type diagnostic.", run.stderr)
        self.assertNotIn("diagnostics (", run.stdout)
        self.assertEqual(written.splitlines()[1:], [KNOWN_ONE])

    def test_a_version_that_is_only_line_breaks_fails_instead_of_raising(self):
        run, _ = check(lines([ONE]), 1, version="\n")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("is not the ty pyproject.toml pins (ty %s)." % VERSION.split()[1], run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    def test_a_pin_that_cannot_be_read_fails_and_no_ty_passes_for_it(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            with mock.patch.object(module, "ROOT", Path(tmp)), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", ty, "--baseline", tmp + "/b"]), 2)
            self.assertIn("does not pin exactly one ty version", err.getvalue())
            self.assertIn("This is not a type diagnostic.", err.getvalue())

    def test_the_pin_is_read_from_strings_only_and_must_be_the_only_one(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for dev, expected in (('["ty==1.2.0", { include-group = "lint" }]', "1.2.0"),
                                  ('[{ include-group = "lint" }]', None),
                                  ('["ty==1.2.0", "ty==1.1.0"]', None), ('["ty>=1.2.0"]', None)):
                (root / "pyproject.toml").write_text('[dependency-groups]\ndev = %s\n' % dev)
                with mock.patch.object(module, "ROOT", root):
                    self.assertEqual(module.pinned_version(), expected, dev)

    def test_a_baseline_write_that_fails_part_way_keeps_the_old_baseline(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            baseline = Path(tmp, "baseline.txt")
            before = "# known\n" + KNOWN_TWO + "\n"
            baseline.write_text(before)
            with mock.patch.object(module.os, "replace", side_effect=OSError(28, "No space left on device")), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(baseline), "--update-baseline"]), 2)
            self.assertEqual(baseline.read_text(), before)
            # The file that was being written is gone: only the stub and the old baseline are left.
            self.assertEqual(sorted(entry.name for entry in Path(tmp).iterdir()), ["baseline.txt", "ty"])
            self.assertIn("the baseline could not be written:", err.getvalue())
            self.assertIn("This is not a type diagnostic.", err.getvalue())

    def test_a_warning_whose_message_quotes_an_error_is_counted_as_a_warning(self):
        quoted = 'src/a.py:2:9: warning[redundant-condition] `x` is `: error[y]`'
        run, _ = check(lines([quoted, ONE]), 1)
        self.assertIn("2 diagnostics (1 errors, 1 warnings); 2 new", run.stdout)

    def test_a_message_holding_another_kind_of_line_break_stays_one_diagnostic(self):
        whole = "src/a.py:1:5: error[invalid-assignment] Cannot assign to a method \u2028 of `a`"
        run, _ = check(lines([whole]), 1, env_extra={"GITHUB_ACTIONS": "true"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("1 diagnostics (1 errors, 0 warnings); 1 new", run.stdout)
        self.assertIn("::warning file=src/a.py,line=1,col=5,", run.stdout)

    def test_a_path_with_a_comma_or_a_colon_pair_is_annotated_at_its_place(self):
        # The runner separates properties with commas and ends them at `::`; it reads %2C and %3A back.
        for path, escaped in (("src/a,b.py", "src/a%2Cb.py"), ("src/a::b.py", "src/a%3A%3Ab.py")):
            with self.subTest(path=path):
                [line] = [ONE.replace("src/a.py", path)]
                run, _ = check(lines([line]), 1, env_extra={"GITHUB_ACTIONS": "true"})
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn("\n  " + line + "\n", run.stdout)
                self.assertIn("\n::warning file=%s,line=1,col=5,title=ty error[invalid-assignment]::"
                              "Cannot assign to a method\n" % escaped, run.stdout)
                self.assertEqual(run.stdout.count("::warning"), 1)
                # With some occurrences known, the one warning keeps the path out of its properties.
                later = line.replace(":1:5:", ":9:3:")
                known = KNOWN_ONE.replace("src/a.py", path)
                run, _ = check(lines([line, later]), 1, baseline=[known], env_extra={"GITHUB_ACTIONS": "true"})
                self.assertEqual(run.returncode, 0, run.stderr)
                [command] = [out for out in run.stdout.split("\n") if out.startswith("::")]
                self.assertTrue(command.startswith("::warning title=ty error[invalid-assignment]::" + path + ": "), command)

    def test_actions_is_told_that_the_annotations_are_not_the_whole_list(self):
        run, _ = check(lines([ONE]), 1, env_extra={"GITHUB_ACTIONS": "true"})
        self.assertIn("GitHub shows only some of these as annotations; this list is the complete one.", run.stdout)
        run, _ = check(lines([ONE]), 1)
        self.assertNotIn("shows only some", run.stdout)

    def test_only_the_first_line_of_the_version_is_printed_at_column_0(self):
        # The rest of what `--version` wrote is not echoed unindented, where Actions reads `::` as a command.
        run, _ = check(lines([ONE]), 1, version=VERSION + "\n::error title=ty::forged\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(run.stdout.startswith(VERSION + ": 1 diagnostics (1 errors, 0 warnings); 1 new, 0 resolved, "
                                              "0 in "), run.stdout)
        self.assertNotIn("::error", run.stdout)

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
                self.assertIn("did not complete a check (exit %d)" % code, run.stderr)
                self.assertIn("This is not a type diagnostic.", run.stderr)
                self.assertIn("\n  ty failed\n    Cause: Error loading configuration file", run.stderr)

    def test_a_version_ty_does_not_answer_fails(self):
        run, _ = check(lines([ONE]), 1, baseline=(), version="", version_code=1)
        self.assertEqual(run.returncode, 2)
        self.assertIn("ty did not answer --version (exit 1)", run.stderr)
        # Nothing else of ty is run for a binary that does not say which one it is.
        self.assertNotIn("check exit", run.stderr)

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

    def test_what_a_failed_run_shows_breaks_up_workflow_commands_however_the_runner_reads_them(self):
        # The runner trims leading whitespace before it reads a `::` command, so indentation is no
        # protection, and it reads `##[` wherever a line holds it.
        run, _ = check([], 2, cause="ty failed\n  ::stop-commands::\n::error file=x::forged\n"
                                    "x ##[warning]title=forged")
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("\n  ty failed\n    \\::stop-commands::\n  \\::error file=x::forged\n"
                      "  x ##\\[warning]title=forged\n", run.stderr)
        for line in run.stderr.splitlines():
            self.assertFalse(line.lstrip().startswith("::"), line)
            self.assertNotIn("##[", line)

    def test_a_carriage_return_in_what_a_stalled_ty_wrote_is_not_a_line_break(self):
        # What a stalled ty wrote is decoded without translating line breaks, so a bare CR is still
        # one, and the runner ends a line at it.
        self.assertEqual(load().plain("x\r::error::forged ##[error]x"), "x\\r::error::forged ##\\[error]x")

    def test_a_diagnostic_that_quotes_a_workflow_command_is_listed_without_it(self):
        quoted = ONE + " ##[error]title=forged"
        run, _ = check(lines([quoted]), 1, baseline=(KNOWN_ONE,), env_extra={"GITHUB_ACTIONS": "true"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("\n  " + ONE + " ##\\[error]title=forged\n", run.stdout)
        # The annotation is the script's own command; its message is the command's data.
        [annotation] = [line for line in run.stdout.splitlines() if line.startswith("::")]
        self.assertTrue(annotation.startswith("::warning file=src/a.py,line=1,col=5,title=ty error[invalid-"
                                              "assignment]::Cannot assign to a method ##[error]title=forged"),
                        annotation)

    def test_a_version_line_that_holds_a_workflow_command_is_not_echoed_as_one(self):
        run, _ = check(lines([ONE]), 1, baseline=(KNOWN_ONE,), version=VERSION + " ##[error]title=forged")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("##[", run.stdout)
        self.assertIn("ty %s (abc 2026-01-01) ##\\[error]title=forged: 1 diagnostics" % PINNED, run.stdout)

    def test_stderr_that_is_not_text_is_shown_without_a_traceback(self):
        run, _ = check([], 1, baseline=(), before="printf '\\377\\n' >&2;")
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("Traceback", run.stderr)

    def test_a_baseline_that_cannot_be_written_fails_instead_of_raising(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                # A baseline that can be read and not written, whatever privileges the runner has.
                unwritable = Path(tmp, "baseline.txt")
                unwritable.write_text("# known\n" + KNOWN_ONE + "\n")
                with mock.patch.object(module.os, "replace",
                                       side_effect=PermissionError(13, "Permission denied")):
                    code = module.main(["--ty", ty, "--baseline", str(unwritable), "--update-baseline"])
            self.assertEqual(code, 2)
            self.assertIn("the baseline could not be written:", err.getvalue())
            self.assertIn("This is not a type diagnostic.", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
            self.assertNotIn("Baseline written", out.getvalue())

    def test_a_baseline_that_is_there_but_not_a_regular_file_fails(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", ty, "--baseline", tmp]), 2)
        self.assertIn("is not a regular file", err.getvalue())
        self.assertIn("the baseline could not be read", err.getvalue())

    def test_a_baseline_under_a_regular_file_is_not_read_as_absent(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            (Path(tmp) / "file").write_text("")
            link = Path(tmp, "file", "baseline.txt")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(link)]), 2)
            self.assertIn("cannot be read", err.getvalue())
            self.assertIn("This is not a type diagnostic.", err.getvalue())

    def test_a_baseline_whose_link_points_at_nothing_fails_and_is_not_created(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            link = Path(tmp, "baseline.txt")
            target = Path(tmp, "none.txt")
            link.symlink_to(target)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(link), "--update-baseline"]), 2)
            self.assertIn("is not a regular file", err.getvalue())
            self.assertIn("the baseline could not be read", err.getvalue())
            self.assertTrue(link.is_symlink())
            self.assertFalse(target.exists())

    def test_a_baseline_that_is_not_utf8_fails_instead_of_raising(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            baseline = Path(tmp, "baseline.txt")
            baseline.write_bytes(b"# known\nsrc/a.py: error[x] caf\xe9\n")
            ty = write_ty(tmp, lines([ONE]))
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(baseline)]), 2)
        self.assertIn("the baseline could not be read", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_a_hung_ty_reports_what_it_wrote_before_it_stalled(self):
        module = load()
        # A second, not a third of one: the stub must have printed its line before the limit.
        module.TIMEOUT = 1
        with tempfile.TemporaryDirectory() as tmp:
            ty = Path(tmp, "ty")
            ty.write_text("#!/bin/sh\necho 'ty 9.9.9 (x)'\nsleep 3\n")
            ty.chmod(0o755)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", str(ty), "--baseline", tmp + "/b"]), 2)
        self.assertIn("did not finish within 1 seconds", err.getvalue())
        self.assertIn("\n  ty 9.9.9 (x)\n", err.getvalue())

    @staticmethod
    def module_signals():
        """The numbers of the signals ci/ty_check.py holds while ty starts."""
        return {getattr(signal, name, None) for name in ("SIGINT", "SIGTERM", "SIGHUP")} - {None}

    @staticmethod
    def left_behind(pid):
        """Whether the process a stub started in its background still runs. A zombie has ended and
        only waits to be reaped, which the first process of a container does not always do. A process
        that cannot be signalled or asked about is not ours any more, and so is not running."""
        try:
            os.kill(pid, 0)
            state = Path("/proc", str(pid), "stat")  # Linux
            if state.exists():
                return state.read_text().rsplit(")", 1)[1].split()[0] != "Z"
            listed = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)  # macOS
        except OSError:
            return False
        if listed.returncode == 0:  # any other answer is no answer
            return bool(listed.stdout.strip()) and not listed.stdout.strip().startswith("Z")
        return True

    @unittest.skipIf(os.name == "nt", "POSIX process states")
    def test_a_process_that_ended_and_waits_to_be_reaped_is_not_running(self):
        ended = subprocess.Popen(["sh", "-c", "exit 0"])
        for _ in range(50):
            if not self.left_behind(ended.pid):
                break
            time.sleep(0.1)
        self.assertFalse(self.left_behind(ended.pid))
        self.addCleanup(ended.wait)
        running = subprocess.Popen(["sh", "-c", "sleep 5"])
        self.addCleanup(running.wait)  # cleanups run last first: the kill, then the wait
        self.addCleanup(running.kill)
        self.assertTrue(self.left_behind(running.pid))

    def ended(self, tmp, name="left-behind"):
        """The pid a stub wrote for a process it left in its background, and a cleanup that ends it
        should the test fail before it checks that the check did."""
        path = Path(tmp, name)
        for _ in range(50):
            try:
                [pid] = map(int, path.read_text().split())
            except (OSError, ValueError):
                time.sleep(0.1)
            else:
                self.addCleanup(lambda: os.kill(pid, signal.SIGKILL) if self.left_behind(pid) else None)
                return pid
        self.fail("%s wrote no pid" % path)

    @unittest.skipIf(os.name == "nt", "process groups are POSIX")
    def test_a_timed_out_ty_takes_the_processes_it_started_with_it(self):
        # ty runs in a session of its own, so the whole group is signalled: a process it started in
        # the background does not outlive the check, nor hold its pipes open and the check with them.
        module = load()
        module.TIMEOUT = 1
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            ty = Path(tmp, "ty")
            ty.write_text(f"#!/bin/sh\nsleep 61 &\necho $! > '{tmp}/left-behind'\necho started\nsleep 61\n")
            ty.chmod(0o755)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", str(ty), "--baseline", tmp + "/b"]), 2)
            pid = self.ended(tmp)
        self.assertIn("did not finish within 1 seconds", err.getvalue())
        self.assertIn("\n  started\n", err.getvalue())
        self.assertLess(time.monotonic() - started, 30)  # not the lifetime of the background process
        for _ in range(50):  # signalled, and gone a moment later
            if not self.left_behind(pid):
                break
            time.sleep(0.1)
        self.assertFalse(self.left_behind(pid), f"process {pid} outlived the check")

    @unittest.skipIf(os.name == "nt", "process groups are POSIX")
    def test_a_stopped_ty_is_not_waited_for_behind_a_process_that_left_its_session(self):
        # A process that left ty's session is not signalled with ty, and keeps the pipes: what ty
        # wrote is still reported, after the drain's limit and not after that process's lifetime.
        module = load()
        module.TIMEOUT = 1
        module.DRAIN = 0.5
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            ty = Path(tmp, "ty")
            # Through a shell: a shebang with an interpreter path that holds a space does not run.
            ty.write_text(f"""#!/bin/sh
exec "{sys.executable}" - <<'PY'
import os, subprocess, sys, time
print("ty 9.9.9 (x)")
subprocess.Popen([sys.executable, "-c", "import os, time; open({str(Path(tmp, 'escaped'))!r}, 'w').write(str(os.getpid())); time.sleep(30)"],
                 preexec_fn=os.setsid)
sys.stdout.flush()
time.sleep(30)
PY
""")
            ty.chmod(0o755)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", str(ty), "--baseline", tmp + "/b"]), 2)
            pid = self.ended(tmp, "escaped")
        self.assertLess(time.monotonic() - started, module.TIMEOUT + module.DRAIN + 5)
        self.assertIn("did not finish within 1 seconds", err.getvalue())
        self.assertIn("\n  ty 9.9.9 (x)\n", err.getvalue())
        # It was not reached, so the run above says the check did not wait for it.
        self.assertTrue(self.left_behind(pid), "the process did not leave ty's session")

    @unittest.skipIf(os.name == "nt", "process groups are POSIX")
    def test_a_run_ended_by_a_signal_stops_ty_too(self):
        # An interrupt or a termination signal reaches this script alone: the run it started is
        # stopped before the script leaves. Once the run exists, its background process is gone
        # afterwards. While ty starts, when the start has returned but nothing holds the run yet,
        # the signal is held until it can be acted on, and ty is found dead by the script itself.
        for name, code, moment in (("SIGINT", 3, "running"), ("SIGTERM", 143, "running"),
                                   ("SIGINT", 3, "starting"), ("SIGTERM", 143, "starting")):
            with self.subTest(signal=name, moment=moment), tempfile.TemporaryDirectory() as tmp:
                ty = Path(tmp, "ty")
                ty.write_text(f"#!/bin/sh\nsleep 61 &\necho $! > '{tmp}/left-behind'\nsleep 61\n")
                ty.chmod(0o755)
                script = Path(tmp, "ended.py")
                script.write_text(f"""
import os, signal, subprocess, sys, threading, time
sys.path.insert(0, {str(SCRIPT.parent)!r})
import ty_check
ty_check.TIMEOUT = 60
ty_check.stop_on_termination()
number = getattr(signal, {name!r})
started, runs, held = subprocess.Popen, [], []
def fire():
    os.kill(os.getpid(), number)
def armed(*arguments, **options):
    held.append(signal.pthread_sigmask(signal.SIG_BLOCK, []))
    if {moment!r} == "starting":
        fire()
    process = started(*arguments, **options)
    runs.append(process)
    if {moment!r} == "running":
        threading.Timer(0.5, fire).start()
    return process
subprocess.Popen = armed
ended = 3
try:
    ty_check.run({str(ty)!r})
except KeyboardInterrupt:
    pass
except SystemExit as leaving:
    ended = leaving.code
for _ in range(50):
    if all(run.poll() is not None for run in runs):
        break
    time.sleep(0.1)
print("held", sorted(int(one) for one in held[0]), "dead", all(run.poll() is not None for run in runs))
sys.exit(ended)
""")
                run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
                self.assertEqual(run.returncode, code, run.stderr)
                self.assertIn("dead True", run.stdout)
                if moment == "running":
                    pid = self.ended(tmp)
                    for _ in range(50):
                        if not self.left_behind(pid):
                            break
                        time.sleep(0.1)
                    self.assertFalse(self.left_behind(pid), f"process {pid} outlived the run ended by {name}")
                else:
                    listed = run.stdout.split("held", 1)[1].split("]", 1)[0]
                    self.assertGreaterEqual({int(one) for one in listed.strip(" []").split(",") if one.strip()},
                                            self.module_signals())

    def test_a_ty_that_cannot_be_run_fails_instead_of_raising(self):
        run, _ = check([], 0, missing=True)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("ty could not be run:", run.stderr)
        self.assertIn("This is not a type diagnostic.", run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    MAIN_THREAD_MASK = (not hasattr(signal, "pthread_sigmask") or threading.current_thread() is not threading.main_thread())

    @staticmethod
    def blocked():
        return set(signal.pthread_sigmask(signal.SIG_BLOCK, []))

    @unittest.skipIf(MAIN_THREAD_MASK, "the signal mask is the main thread's")
    def test_ty_starts_with_the_mask_of_the_caller_and_the_caller_keeps_it(self):
        # The signals held while ty starts are not ty's to keep: one sent to ty alone ends it. And
        # a caller that holds a signal itself gets its mask back, after a run and after a failed start.
        module = load()
        show = [sys.executable, "-c", "import signal; print(*sorted(int(one) for one in "
                                               "signal.pthread_sigmask(signal.SIG_BLOCK, [])))"]

        def started_with():
            return {int(one) for one in module.run(*show).stdout.split()}

        before = self.blocked()
        try:
            self.assertEqual(started_with(), before)
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            try:
                self.assertEqual(started_with(), before | {signal.SIGTERM})
                self.assertIn(signal.SIGTERM, self.blocked())
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(FileNotFoundError):
                        module.run(tmp + "/not-there")
                self.assertIn(signal.SIGTERM, self.blocked())
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, before)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, before)

    @unittest.skipIf(threading.current_thread() is not threading.main_thread(), "handlers are the main thread's")
    def test_the_handlers_the_check_puts_are_taken_back_when_it_returns(self):
        # The runner's own handlers are what the test leaves behind, whatever they were.
        module = load()
        names = [name for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]
        saved = {name: signal.getsignal(getattr(signal, name)) for name in names}
        ours = lambda number, frame: None
        try:
            for name in names:
                signal.signal(getattr(signal, name), ours)
            with tempfile.TemporaryDirectory() as tmp:
                ty = Path(tmp, "ty")
                ty.write_text("#!/bin/sh\ncase \"$1\" in --version) echo %s;; *) exit 0;; esac\n" % shlex.quote(VERSION))
                ty.chmod(0o755)
                for arguments in (["--ty", str(ty), "--baseline", tmp + "/none"], ["--ty", tmp + "/not-there"]):
                    with self.subTest(arguments=arguments):
                        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                            module.main(arguments)
                        for name in names:
                            self.assertIs(signal.getsignal(getattr(signal, name)), ours)
        finally:
            for name, handler in saved.items():
                signal.signal(getattr(signal, name), handler)

    def test_where_there_is_no_signal_mask_nothing_is_held_and_ty_still_runs(self):
        # Windows has neither SIG_BLOCK nor pthread_sigmask: nothing is looked for there.
        module = load()
        with mock.patch.object(module, "signal", mock.Mock(spec=["SIGTERM", "SIGHUP"])):
            self.assertEqual(module.run(sys.executable, "-c", "print('ran')").stdout, "ran\n")

    @unittest.skipIf(not hasattr(signal, "SIGHUP") or threading.current_thread() is not threading.main_thread(),
                     "SIGHUP and handlers are POSIX's and the main thread's")
    def test_a_hangup_left_ignored_stays_ignored(self):
        # As nohup leaves it: the check does not take a signal the caller chose not to hear.
        module = load()
        saved = signal.getsignal(signal.SIGHUP)
        try:
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            module.stop_on_termination()
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, saved)


class ConfigurationTests(unittest.TestCase):
    def test_ty_is_pinned_for_the_check_and_not_shipped_with_the_package(self):
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
        [pin] = pyproject["dependency-groups"]["dev"]
        self.assertRegex(pin, r"^ty==\d+\.\d+\.\d+$")
        self.assertEqual(pyproject["tool"]["ty"]["src"]["include"], ["src"])
        self.assertEqual(pyproject["tool"]["ty"]["environment"]["python-version"], "3.12")
        self.assertEqual(pyproject["tool"]["ty"]["environment"]["python-platform"], "linux")
        # The image does not install that group, so ty is not shipped with the package.
        self.assertRegex((ROOT / "Dockerfile").read_text(), r"uv sync --frozen --no-dev")
        self.assertNotIn("ty", [name.split("==")[0].strip().split("[")[0]
                                for name in pyproject["project"]["dependencies"]])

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
        # Two bounded ty runs must fit inside the job, so a hang is the script's report, not the runner's.
        self.assertGreater(job["timeout-minutes"] * 60, 2 * load().TIMEOUT)
        uses = [step["uses"] for step in job["steps"] if "uses" in step]
        for reference in uses:
            self.assertRegex(reference, r"^[a-z-]+/[a-z-]+@[0-9a-f]{40}$")
        self.assertEqual(len(re.findall(r"@[0-9a-f]{40} # v\d", WORKFLOW.read_text())), len(uses))
        [setup] = [step for step in job["steps"] if step.get("uses", "").startswith("astral-sh/setup-uv@")]
        self.assertIs(setup["with"]["enable-cache"], True)
        self.assertEqual(setup["with"]["version"], "0.9.26")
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
            # The one beside the interpreter is the pinned one, whatever is on PATH.
            beside = Path(tmp, "none", "bin", "ty.exe" if os.name == "nt" else "ty")
            beside.parent.mkdir(parents=True)
            beside.write_text("#!/bin/sh\nexit 0\n")
            with mock.patch.object(sys, "executable", tmp + "/none/bin/python"):
                self.assertEqual(module.ty_command(None), str(beside))
        self.assertEqual(module.ty_command("/named/ty"), "/named/ty")

    def test_a_ty_that_does_not_finish_fails_within_the_timeout(self):
        module = load()
        module.TIMEOUT = 0.3
        with tempfile.TemporaryDirectory() as tmp:
            ty = Path(tmp, "ty")
            ty.write_text("#!/bin/sh\nsleep 3\n")
            ty.chmod(0o755)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", str(ty), "--baseline", tmp + "/b"]), 2)
            self.assertIn("ty did not finish within 0.3 seconds. This is not a type diagnostic.",
                          err.getvalue())

    def test_the_version_query_has_its_own_short_timeout(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = Path(tmp, "ty")
            ty.write_text("#!/bin/sh\ncase \"$1\" in --version) sleep 3;; esac\nexit 0\n")
            ty.chmod(0o755)
            # The query gets the check's limit when that is shorter, and never more than its own.
            for limit, own, expected in ((0.3, 10, "0.3"), (60, 0.3, "0.3")):
                module.TIMEOUT, module.VERSION_TIMEOUT = limit, own
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(module.main(["--ty", str(ty), "--baseline", tmp + "/b"]), 2)
                self.assertIn("ty did not finish within %s seconds" % expected, err.getvalue())

    def test_a_relative_ty_is_read_from_where_the_user_is(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp, "bin")).mkdir()
            ty = Path(tmp, "bin", "ty")
            ty.write_text("#!/bin/sh\ncase \"$1\" in --version) echo %s;; *) echo 'All checks passed!';; esac\n"
                          % shlex.quote(VERSION))
            ty.chmod(0o755)
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(module.main(["--ty", "bin/ty", "--baseline", tmp + "/b"]), 0, err.getvalue())
            finally:
                os.chdir(cwd)
            self.assertIn("0 diagnostics", out.getvalue())

    def test_an_updated_baseline_stays_readable_by_others(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            baseline = Path(tmp, "baseline.txt")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(baseline), "--update-baseline"]), 0)
            # Readable as the umask allows, not only by the one who ran the update.
            mask = os.umask(0)
            os.umask(mask)
            self.assertEqual(stat.S_IMODE(baseline.stat().st_mode) & 0o777, 0o666 & ~mask)

    @staticmethod
    def counted_root(tmp):
        """A root with the repository's ty configuration and two Python files under `src/`: the
        image the tests run in holds no `src/` of its own."""
        root = Path(tmp, "root")
        root.mkdir()
        (root / "pyproject.toml").write_bytes((ROOT / "pyproject.toml").read_bytes())
        for name in ("src/a.py", "src/pkg/b.pyi", "src/c.txt", "src/.hidden/d.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("")
        return root

    def check_in(self, root, *entries):
        """The check run in `root` against a baseline of `entries`: its stdout and the exit code."""
        module = load()
        ty = write_ty(str(root), lines([ONE]))
        baseline = root / "baseline.txt"
        baseline.write_text("# known\n" + "".join(entry + "\n" for entry in entries))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(module, "ROOT", root), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(["--ty", ty, "--baseline", str(baseline)])
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue()

    def test_an_updated_baseline_records_how_many_python_files_the_configuration_names(self):
        # By path, where the configuration says to look, and without walking into a hidden directory.
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            root = self.counted_root(tmp)
            ty = write_ty(str(root), lines([ONE]))
            baseline = root / "baseline.txt"
            with mock.patch.object(module, "ROOT", root), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(baseline), "--update-baseline"]), 0)
            written = baseline.read_text()
        self.assertEqual(written.split("\n")[1], "# python files: 2")
        self.assertEqual(written.split("\n")[2], KNOWN_ONE)

    def test_a_baseline_written_for_another_number_of_python_files_says_so(self):
        # A narrower include takes files out of the report, and their diagnostics are listed as
        # resolved: the count is what tells that apart from progress. It is said, and does not fail.
        with tempfile.TemporaryDirectory() as tmp:
            root = self.counted_root(tmp)
            code, out = self.check_in(root, KNOWN_ONE, "# python files: 3")
            self.assertEqual(code, 0)
            self.assertIn("The configuration now names 2 Python files; the baseline was written for 3. If the "
                          "`include` under `[tool.ty.src]` got narrower, the resolved list holds what it left out "
                          "beside any fix", out)
            code, out = self.check_in(root, KNOWN_ONE, "# python files: 2")
            self.assertEqual(code, 0)
            self.assertNotIn("Python files", out)
            # More files than the baseline knew is said too, and is not a narrowing.
            code, out = self.check_in(root, KNOWN_ONE, "# python files: 1")
            self.assertIn("The configuration names 2 Python files; the baseline was written for 1. That is a "
                          "net change: read the resolved list", out)
            self.assertNotIn("got narrower", out)
            # A baseline from before the count says nothing about it.
            code, out = self.check_in(root, KNOWN_ONE)
            self.assertNotIn("Python files", out)
        # A count line read from a checkout with CRLF endings is the same count.
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            baseline = Path(tmp, "baseline.txt")
            baseline.write_bytes(("# h\r\n# python files: 7\r\nsrc/a.py: error[x] y\r\n").encode())
            self.assertEqual(module.recorded_files(baseline), 7)

    def test_the_count_is_taken_only_from_an_include_written_as_paths(self):
        module = load()
        self.assertEqual(module.included({"src": {"include": ["src"]}}), ["src"])
        configuration = {"src": {"include": ["src", "lib/x.py"]}, "environment": {"python-version": "3.12"}}
        self.assertEqual(module.included(configuration), ["src", "lib/x.py"])
        # An exclude narrows the check as an include does, so a configuration with one records no count.
        for configuration in (None, {}, {"src": {}}, {"src": "src"}, {"src": {"include": "src"}},
                              {"src": {"include": []}}, {"src": {"include": ["src/**/*.py"]}},
                              {"src": {"include": ["src"]}, "tests": {}}, {"src": {"include": [None]}},
                              {"src": {"include": ["src"], "exclude": ["src/vendored.py"]}}):
            self.assertIsNone(module.included(configuration), configuration)
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.py", "b.pyi", "c.txt", ".hidden/d.py", "sub/e.py", "sub/.venv/f.py"):
                Path(tmp, name).parent.mkdir(parents=True, exist_ok=True)
                Path(tmp, name).write_text("")
            self.assertEqual(module.python_files([tmp]), 3)
            self.assertEqual(module.python_files([tmp + "/a.py"]), 1)
            self.assertEqual(module.python_files([tmp, tmp + "/sub", tmp + "/a.py"]), 3)  # each once
            self.assertEqual(module.python_files([tmp, tmp + "/sub/../a.py"]), 3)
            self.assertEqual(module.python_files([tmp + "/c.txt"]), 0)
            self.assertEqual(module.python_files([tmp + "/gone.py"]), 0)  # named, but not there
            self.assertEqual(module.python_files([tmp + "/nowhere"]), 0)

    def test_a_configuration_the_count_is_not_taken_from_leaves_the_check_alone(self):
        # No count is not an error: the report is compared and the baseline written as before.
        module = load()
        module.ty_configuration = lambda: None
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            baseline = Path(tmp, "baseline.txt")
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(baseline), "--update-baseline"]), 0)
            self.assertNotIn("Traceback", err.getvalue())
            self.assertNotIn("# python files", baseline.read_text())
            self.assertIn("Baseline written: 1 entries.", out.getvalue())

    def test_a_version_line_a_runner_would_read_as_a_command_is_refused_and_not_echoed(self):
        # The pinned version in a line that does not begin with ty's name is not ty's line.
        run, _ = check(lines([ONE]), 1, version="::warning:: " + VERSION.split()[1])
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("::warning", run.stderr)
        self.assertNotIn("::warning", run.stdout)
        self.assertIn("a line that does not name ty is not the ty pyproject.toml pins", run.stderr)

    def test_what_ty_wrote_to_its_error_output_beside_a_report_fails_the_check(self):
        # A file ty could not read is not in the report, so the report is not compared with the baseline.
        run, _ = check(lines([ONE]), 1, baseline=(), cause="warn: src/a.py could not be read")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(run.stdout, "")
        self.assertIn("ty wrote to its error output beside its report, so it did not check everything. "
                      "This is not a type diagnostic.\n  warn: src/a.py could not be read", run.stderr)

    def test_a_configuration_that_leaves_ty_nothing_to_check_fails_instead_of_passing(self):
        # ty 1.2.0 writes this when its include is empty or its exclude covers everything: beside
        # `All checks passed!`, or beside a report that holds only its own `empty-include` warning
        # (exit 1), so the baseline is not reported as resolved.
        notice = "WARN No python files found under the given path(s)"
        empty = "pyproject.toml:44:11: warning[empty-include] Empty include matches no files: This `include` list is empty"
        for report, code in (["All checks passed!"], 0), ([empty, "Found 1 diagnostic"], 1):
            with self.subTest(code=code):
                run, written = check(report, code, baseline=[KNOWN_ONE], cause=notice, arguments=["--update-baseline"])
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertEqual(run.stdout, "")
                self.assertIn(notice, run.stderr)
                self.assertEqual(written, "# known\n" + KNOWN_ONE + "\n")

    def test_a_baseline_checked_out_with_crlf_endings_reads_as_the_lf_one(self):
        # A checkout with autocrlf writes CRLF; the entries are the same ones.
        entry = KNOWN_ONE + "\rwith a CR"
        with tempfile.TemporaryDirectory() as tmp:
            baseline_file = Path(tmp, "baseline.txt")
            baseline_file.write_bytes(("# known\r\n" + KNOWN_ONE + "\r\n" + entry + "\r\n").encode())
            run = subprocess.run([sys.executable, str(SCRIPT), "--ty", write_ty(tmp, lines([ONE]), 1),
                                  "--baseline", str(baseline_file)], cwd=str(ROOT), capture_output=True,
                                 timeout=30, env={"PATH": os.environ["PATH"]})
            self.assertEqual(run.returncode, 0, run.stderr.decode())
            self.assertIn("1 diagnostics (1 errors, 0 warnings); 0 new, 1 resolved, 1 in ", run.stdout.decode())

    def test_a_baseline_entry_that_holds_a_carriage_return_round_trips_as_one(self):
        # Written without translating line breaks, so it must be read the same way.
        entry = KNOWN_ONE + "\rwith a CR"
        whole = ONE + "\rwith a CR"
        run, written = check([whole, "Found 1 diagnostic"], 1, baseline=(), arguments=["--update-baseline",])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(written.endswith("\n" + entry + "\n"), written)
        # Two comment lines (the header and the count), and the entry as one line.
        self.assertEqual(len(written.rstrip("\n").split("\n")), 3, written)
        run, _ = check([whole, "Found 1 diagnostic"], 1, baseline=[entry])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("1 diagnostics (1 errors, 0 warnings); 0 new, 0 resolved, 1 in ", run.stdout)

    def test_a_carriage_return_inside_a_diagnostic_does_not_split_it(self):
        # ty quotes source text, which may hold a bare carriage return; it is not a line break here.
        whole = "src/a.py:1:5: error[invalid-assignment] Cannot assign to a method\rwith a CR"
        run, _ = check([whole, "Found 1 diagnostics"], 1, baseline=())
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("\n  src/a.py:1:5: error[invalid-assignment] Cannot assign to a method\\rwith a CR\n",
                      run.stdout)
        self.assertIn("1 diagnostics (1 errors, 0 warnings); 1 new", run.stdout)

    def test_the_baseline_is_not_written_from_a_report_ty_wrote_notices_beside(self):
        run, written = check(lines([ONE]), 1, baseline=(), arguments=("--update-baseline",),
                             cause="warn: src/b.py could not be read")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(written, "# known\n")

    def test_a_staging_file_that_cannot_be_created_fails_instead_of_raising(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            baseline = Path(tmp, "baseline.txt")
            err = io.StringIO()
            with mock.patch.object(module.tempfile, "NamedTemporaryFile",
                                   side_effect=PermissionError(13, "Permission denied")), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(err):
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(baseline), "--update-baseline"]), 2)
            self.assertIn("the baseline could not be written: [Errno 13] Permission denied", err.getvalue())
            self.assertIn("This is not a type diagnostic.", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
            self.assertFalse(baseline.exists())
            self.assertNotIn("Baseline written", out.getvalue())

    def test_a_staging_file_committed_as_a_link_is_not_written_through(self):
        module = load()
        with tempfile.TemporaryDirectory() as tmp:
            ty = write_ty(tmp, lines([ONE]))
            baseline = Path(tmp, "baseline.txt")
            other = Path(tmp, "other.txt")
            other.write_text("untouched\n")
            baseline.write_text("# known\n" + KNOWN_ONE + "\n")
            # The name an earlier version of the script wrote to, committed as a link to another file.
            os.symlink(other, tmp + "/baseline.txt.new")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(["--ty", ty, "--baseline", str(baseline), "--update-baseline"]), 0)
            self.assertEqual(other.read_text(), "untouched\n")
            # The new baseline holds what ty reports, and the link is left as it was committed.
            self.assertEqual([line for line in baseline.read_text().splitlines() if not line.startswith("#")],
                             [KNOWN_ONE])
            self.assertEqual(os.readlink(tmp + "/baseline.txt.new"), str(other))
            self.assertEqual(sorted(entry.name for entry in Path(tmp).iterdir()),
                             ["baseline.txt", "baseline.txt.new", "other.txt", "ty"])

    def test_the_baseline_is_what_the_script_writes(self):
        # One entry per line: only LF ends one, as in the script, so a message with another kind of
        # line break stays one entry. A clean check is a baseline of the header alone.
        entries = [line for line in BASELINE.read_text().split("\n") if line.strip() and not line.startswith("#")]
        self.assertEqual(entries, sorted(entries))
        for entry in entries:
            # The prefix up to the rule carries no position; a message may quote anything, such as `:12:34: `.
            self.assertRegex(entry, r"^src/cursor_pr/[\w./-]+: (error|warning)\[[a-z-]+\] \S")
            self.assertNotRegex(entry[:entry.index("] ") + 2], r":\d+:\d+: ")

    def test_ci_streams_the_check_into_the_image_for_these_tests(self):
        script = PUBLISH.read_text()
        archive = script[script.index("tar "):script.index("docker run -i")]
        for path in ("ci/ty_check.py", "ci/ty-baseline.txt", "pyproject.toml"):
            self.assertRegex(archive, r"\s%s\s" % path.replace(".", r"\."))


if __name__ == "__main__":
    unittest.main()
