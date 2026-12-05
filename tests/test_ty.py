"""The opt-in ty type check: whole project, head against patch base, isolated, incomplete when it cannot run."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cursor_pr import scanners, scan_cache, source
BASE_API = "def f(x: int) -> str:\n    return x\n"
HEAD_API = "def f(x: int) -> int:\n    return x\n"
CALLER = "from pkg.api import f\n\n\ndef use():\n    return f(1).upper()\n"
LEGACY = "def g(x: int) -> str:\n    return x\n"
# What the stub prints for each revision: concise rows, relative to the working directory.
BASE_OUT = ("pkg/api.py:1:14: error[invalid-explicit-return] Return type does not match returned value\n"
           "pkg/legacy.py:1:14: error[invalid-explicit-return] Return type does not match returned value\nFound 2 diagnostics\n")
HEAD_OUT = ("pkg/api.py:1:14: error[invalid-explicit-return] Return type does not match returned value\n"
            "pkg/caller.py:4:18: error[invalid-argument-type] Argument to function `upper` is incorrect\n"
            "pkg/legacy.py:1:14: error[invalid-explicit-return] Return type does not match returned value\n"
            "Found 3 diagnostics\n")
SETTINGS = {"python": "/opt/reviewer/ty-env", "python_version": "3.12"}


def commit(root, message):
    # -f: the tree's ignore file must not keep a tracked fixture file out of the commits.
    subprocess.run(["git", "-C", str(root), "add", "-A", "-f"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=t@example.org",
                    "commit", "-qm", message], check=True)
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()


def write(root, path, body):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body)


class TyFixture:
    """A repository whose head changes a return type, with an unchanged caller: what a stub or a real ty
    is run against, and where the stub records how it was called."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.logs = self.home / "logs"
        self.logs.mkdir()
        self.program = self.home / "ty"
        self.base_out, self.head_out, self.sleep, self.sleep_base, self.status = BASE_OUT, HEAD_OUT, 0, 0, 1
        self.write_stub()
        self.environment = self.home / "env"
        self.environment.mkdir()
        self.settings = dict(SETTINGS, python=str(self.environment))
        self.start(patch.object(scan_cache, "executable", side_effect=lambda tool: str(self.program) if tool == "ty" else None))
        self.start(patch.dict(os.environ, {"REVIEW_TY_CONFIG": "", "REVIEW_FORGE_TOKEN": "forge-secret",
                                           "REVIEW_HADOLINT_CONFIG": "/etc/hadolint.yaml"}))
        write(self.root, "pkg/api.py", BASE_API)
        write(self.root, "pkg/caller.py", CALLER)
        write(self.root, "pkg/legacy.py", LEGACY)
        write(self.root, "pkg/ignored.py", LEGACY)
        # What the change supplies must not configure the check: a [tool.ty] table and a ty.toml.
        write(self.root, "pyproject.toml", '[tool.ty.src]\nexclude = ["pkg/caller.py"]\n')
        write(self.root, ".ty.toml", '[src]\nexclude = ["pkg"]\n')
        write(self.root, ".gitignore", "pkg/ignored.py\n")
        (self.root / "pkg" / "link.py").symlink_to("api.py")
        (self.root / "outside.py").symlink_to("../outside.py")
        self.base = commit(self.root, "base")
        write(self.root, "pkg/api.py", HEAD_API)
        self.head = commit(self.root, "head")

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def write_stub(self):
        # A ty that reports what the test chose, chosen by the tree it is given, and records how it was called.
        self.program.write_text(f"""#!/bin/sh
pwd > {self.logs}/cwd
printf '%s\\n' "$@" > {self.logs}/argv
env | cut -d= -f1 | sort > {self.logs}/env
[ -L pkg/link.py ] && echo link > {self.logs}/link
[ -L outside.py ] && echo outside > {self.logs}/link
echo $$ > {self.logs}/pid
set -- $(cat {self.logs}/argv)
while [ "$1" != --config-file ]; do shift; done
cp "$2" {self.logs}/config.toml
sleep {self.sleep}
if grep -q -- '-> int' pkg/api.py; then cat {self.logs}/../head.out; else sleep {self.sleep_base}; cat {self.logs}/../base.out; fi
exit {self.status}
""")
        self.program.chmod(0o755)

    def outputs(self, base=BASE_OUT, head=HEAD_OUT):
        (self.home / "base.out").write_text(base)
        (self.home / "head.out").write_text(head)

    def scan(self, revision="head", timeout=30):
        return scanners.ty_scan(self.root, getattr(self, revision), self.settings, timeout=timeout)

    def argv(self):
        return (self.logs / "argv").read_text().split("\n")



class TyScanTests(TyFixture, unittest.TestCase):
    def test_an_unchanged_caller_of_a_changed_return_type_is_introduced_and_an_old_diagnostic_is_not(self):
        self.outputs()
        (self.root / "pkg" / "api.py").write_text("working tree differs from the head")
        patch_text = "@@ -1,2 +1,2 @@\n def f(x: int) -> str:\n-    return x\n+    return x\n"
        files = [source.File("pkg/api.py", patch_text, "modified"), source.File("pkg/caller.py", "", "modified")]
        deadline = time.monotonic() + 30
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, deadline)
        caller = checks["ty", "pkg/caller.py"]["findings"]
        self.assertEqual([(r["rule"], r["change"]) for r in caller], [("invalid-argument-type", "introduced")])
        self.assertEqual(caller[0]["line"], 4)
        self.assertEqual(caller[0]["message"], "error: Argument to function `upper` is incorrect")
        self.assertEqual(checks["ty", "pkg/caller.py"]["comparison"], "complete")
        # A diagnostic both revisions report is the base's: not new, so not reported.
        self.assertEqual(sorted(checks), [("ty", "pkg/caller.py")])
        lines = scanners.summary([checks[key] for key in sorted(checks)])
        self.assertIn("- ty: 0 CI, 1 local, 1 finding, 0 incomplete.", lines)
        self.assertTrue(any("[introduced] pkg/caller.py:4" in line for line in lines), lines)

    def test_a_clean_head_is_one_check_with_its_comparison(self):
        self.outputs(head="All checks passed!\n")
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, [], time.monotonic() + 30)
        self.assertEqual(checks, {("ty", "."): {"tool": "ty", "path": ".", "source": "local", "state": "complete",
                                                 "findings": [], "comparison": "complete"}})

    def test_the_scan_reads_the_commit_not_the_working_tree_and_is_isolated(self):
        self.outputs()
        (self.root / "pkg" / "api.py").write_text("working tree differs from the head")
        result = self.scan()
        self.assertEqual(result["state"], "complete", result)
        self.assertIn("pkg/caller.py", result["findings"])
        cwd = Path((self.logs / "cwd").read_text().strip())
        self.assertNotEqual(cwd, self.root)
        self.assertFalse((cwd / "pkg" / "link.py").is_symlink())
        self.assertFalse((self.logs / "link").exists(), "links are removed from the materialized tree")
        self.assertFalse((cwd / ".git").exists())
        names = (self.logs / "env").read_text().split()
        # What sh adds for itself aside (PWD, SHLVL, _), only what the tool needs: no credential or setting.
        self.assertEqual(set(names) - {"PWD", "SHLVL", "_"}, {"PATH", "HOME", "TMPDIR"})
        argv = self.argv()
        self.assertEqual(argv[:2], ["check", "--project"])
        self.assertEqual(argv[argv.index("--project") + 1], str(cwd))
        self.assertEqual(argv[argv.index("--python") + 1], self.settings["python"])
        self.assertEqual(argv[argv.index("--python-version") + 1], "3.12")
        self.assertIn("--no-respect-ignore-files", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "concise")
        # The configuration is the reviewer's own file outside the tree, never one the change supplies.
        config = Path(argv[argv.index("--config-file") + 1])
        self.assertFalse(config.is_relative_to(cwd))
        self.assertEqual((self.logs / "config.toml").read_text(), '[environment]\npython-version = "3.12"\n')

    def test_the_operators_configuration_reaches_the_scan(self):
        self.outputs()
        configured = self.home / "ty.toml"
        configured.write_text('[environment]\npython-platform = "linux"\n')
        self.settings.update(root="pkg", python_version="3.11", exclude=["tests/", "vendor/"])
        with patch.dict(os.environ, {"REVIEW_TY_CONFIG": str(configured)}):
            result = self.scan()
        self.assertEqual(result["state"], "complete", result)
        argv = self.argv()
        config = Path(argv[argv.index("--config-file") + 1])
        self.assertEqual((self.logs / "config.toml").read_bytes(), configured.read_bytes())
        self.assertEqual(argv[argv.index("--python-version") + 1], "3.11")
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--exclude"], ["tests/", "vendor/"])
        self.assertEqual(argv[argv.index("--project") + 1], (self.logs / "cwd").read_text().strip() + "/pkg")
        # Paths stay repository-relative, and one outside the project root is not mapped.
        self.assertEqual(sorted(self.scan()["findings"]), ["pkg/api.py", "pkg/caller.py", "pkg/legacy.py"])
        self.outputs(head="top.py:1:1: error[invalid-argument-type] Argument is incorrect\nFound 1 diagnostic\n")
        self.assertEqual(self.scan()["reason"], "unusable scan")

    def test_an_unreadable_operator_configuration_is_reported_as_configuration(self):
        self.outputs()
        with patch.dict(os.environ, {"REVIEW_TY_CONFIG": str(self.home / "missing.toml")}):
            result = self.scan()
        self.assertEqual((result["state"], result["reason"]), ("could-not-check", "REVIEW_TY_CONFIG is unreadable or over 64 KiB"))
        self.assertFalse((self.logs / "argv").exists(), "nothing ran")

    def test_a_missing_environment_is_incomplete(self):
        self.outputs()
        self.settings["python"] = str(self.home / "absent")
        result = self.scan()
        self.assertEqual((result["state"], result["reason"]), ("could-not-check", "Python environment unavailable"))
        self.assertFalse((self.logs / "argv").exists(), "nothing ran")

    def test_a_timeout_is_incomplete_and_ends_the_scanner(self):
        self.sleep = 30
        self.write_stub()
        started = time.monotonic()
        result = self.scan(timeout=1)
        self.assertEqual((result["state"], result["reason"]), ("could-not-check", "timed out"))
        self.assertLess(time.monotonic() - started, 10)
        pid = int((self.logs / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_a_failed_or_unusable_scan_is_incomplete(self):
        self.status = 2
        self.write_stub()
        self.assertEqual(self.scan()["reason"], "scanner exited with status 2")
        self.status = 0
        self.write_stub()
        self.outputs(head="pkg/caller.py:4:18: error[invalid-argument-type] Argument is incorrect\nFound 2 diagnostics\n")
        self.assertEqual(self.scan()["reason"], "unusable scan")
        self.outputs(head="All checks passed!\nWARN No python files found under the given path(s)\n")
        self.assertEqual(self.scan(), {"state": "complete", "findings": {}})
        self.outputs(head="/etc/passwd:1:1: error[invalid-argument-type] Argument is incorrect\nFound 1 diagnostic\n")
        self.assertEqual(self.scan()["reason"], "unusable scan", "a path outside the project is not mapped")
        with patch.object(scanners, "TY_TREE_LIMIT", 10):
            self.assertEqual(self.scan()["reason"], "source tree exceeds size limit")

    def test_a_missing_scanner_is_incomplete(self):
        with patch.object(scan_cache, "executable", return_value=None):
            self.assertEqual(self.scan()["reason"], "scanner unavailable")

    def test_an_unavailable_base_leaves_the_baseline_unavailable_and_says_why(self):
        self.outputs()
        files = [source.File("pkg/api.py", "@@ -1,2 +1,2 @@\n def f(x: int) -> str:\n-    return x\n+    return x\n", "modified")]
        deadline = time.monotonic() + 30
        files.append(source.File("pkg/caller.py", "", "modified"))
        checks = scanners.ty_checks(self.root, self.head, self.root, "", self.settings, files, deadline)
        self.assertEqual(checks["ty", "pkg/caller.py"]["comparison"], "unavailable")
        # Only the changed files' diagnostics: without a base none can be told from the project's old ones.
        self.assertEqual(sorted(checks), [("ty", "base of ."), ("ty", "pkg/api.py"), ("ty", "pkg/caller.py")])
        self.assertEqual(checks["ty", "base of ."]["state"], "could-not-check")
        self.assertEqual(checks["ty", "base of ."]["reason"], "base unavailable")
        self.sleep_base = 30
        self.write_stub()
        started = time.monotonic()
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 2)
        self.assertEqual(checks["ty", "base of ."]["reason"], "base revision: timed out")
        self.assertEqual(checks["ty", "pkg/caller.py"]["findings"][0].get("change"), None)
        self.assertEqual(checks["ty", "pkg/caller.py"]["comparison"], "unavailable")
        self.assertLess(time.monotonic() - started, 70)
        lines = scanners.summary([checks[key] for key in sorted(checks)])
        self.assertTrue(any("could not check: base revision: timed out" in line for line in lines), lines)
        self.assertTrue(any("[baseline unavailable] pkg/caller.py:4" in line for line in lines), lines)

    def test_a_renamed_file_keeps_its_diagnostics_against_its_former_path(self):
        self.outputs()
        self.outputs(head="pkg/moved.py:1:14: error[invalid-explicit-return] Return type does not match returned value\nFound 1 diagnostic\n")
        files = [source.File("pkg/moved.py", "", "renamed", previous="pkg/legacy.py")]
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 30)
        # The diagnostic moved with the file: it is the base's, not a new one, so none is reported.
        self.assertEqual(checks, {("ty", "."): {"tool": "ty", "path": ".", "source": "local", "state": "complete",
                                                 "findings": [], "comparison": "complete"}})
        self.outputs(head="pkg/moved.py:1:14: error[invalid-argument-type] Something else\nFound 1 diagnostic\n")
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 30)
        self.assertEqual([r["change"] for r in checks["ty", "pkg/moved.py"]["findings"]], ["introduced"])

    def test_the_settings_are_validated(self):
        self.assertEqual(scanners.ty_settings({"python": "/opt/env"}), {"root": ".", "python_version": "3.12", "exclude": [], "python": "/opt/env"})
        for value in ({"python": "env"}, {"python": "/x", "python_version": "3.6"}, {"python": "/x", "python_version": 312},
                      {"python": "/x", "root": "/abs"}, {"python": "/x", "root": "../up"}, {"python": "/x", "exclude": "tests"},
                      {"python": "/x", "exclude": ["../up"]}, {"python": "/x", "extra": 1}, [], "x"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ty "):
                scanners.ty_settings(value)




class RealTyTests(TyFixture, unittest.TestCase):
    """The same fixture with a real ty on PATH: skips where none is installed."""

    def setUp(self):
        real = shutil.which("ty")
        if not real:
            self.skipTest("ty is not installed")
        super().setUp()
        self.program.unlink()
        self.start(patch.object(scan_cache, "executable", side_effect=lambda tool: real if tool == "ty" else None))
        # The test's own interpreter is the prebuilt environment: its sys.prefix is a venv directory.
        self.settings["python"] = sys.prefix
        (self.root / "pkg" / "link.py").unlink()
        (self.root / "outside.py").unlink()
        write(self.root, "pkg/api.py", BASE_API)
        self.base = commit(self.root, "base without links")
        write(self.root, "pkg/api.py", HEAD_API)
        self.head = commit(self.root, "head without links")

    def test_an_unchanged_caller_of_a_changed_return_type_is_introduced_and_an_old_diagnostic_is_not(self):
        files = [source.File("pkg/api.py", "@@ -1,2 +1,2 @@\n def f(x: int) -> str:\n-    return x\n+    return x\n", "modified")]
        started = time.monotonic()
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 60)
        caller = checks["ty", "pkg/caller.py"]
        self.assertEqual([r["change"] for r in caller["findings"]], ["introduced"], caller)
        self.assertEqual((caller["findings"][0]["line"], caller["findings"][0]["rule"]), (5, "missing-attribute"))
        self.assertIn("`upper`", caller["findings"][0]["message"])
        # Diagnostics both revisions report, in files the change does not touch, are the base's: the
        # tree's own ignore file hides nothing from the check, and nothing old is reported as new.
        self.assertEqual(sorted(checks), [("ty", "pkg/caller.py")])
        print(f"\nreal ty: two scans of the fixture in {time.monotonic() - started:.2f}s")

    def test_a_missing_environment_is_incomplete(self):
        self.settings["python"] = str(self.home / "absent")
        self.assertEqual(self.scan(), {"state": "could-not-check", "findings": {}, "reason": "Python environment unavailable"})

    def test_a_directory_that_is_no_environment_is_refused_by_ty(self):
        self.settings["python"] = str(self.home / "env")
        self.assertEqual(self.scan()["reason"], "scanner exited with status 2")
