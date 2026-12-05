"""The opt-in ty type check: whole project, head against patch base, isolated, incomplete when it cannot run."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cursor_pr import cli, config, engine, scanners, scan_cache, settings, source
from cursor_pr import poll, shepherd_recheck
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
        self.allocate, self.signal = 0, 0
        self.write_stub()
        self.environment = self.home / "env"
        self.environment.mkdir()
        self.settings: dict[str, object] = dict(SETTINGS, python=str(self.environment))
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
        # What `git archive` would honour: a file left out of the tree and one rewritten in it.
        write(self.root, ".gitattributes", "pkg/caller.py export-ignore\npkg/subst.txt export-subst\n")
        write(self.root, "pkg/subst.txt", "$Format:%H$\n")
        (self.root / "pkg" / "link.py").symlink_to("api.py")
        (self.root / "outside.py").symlink_to("../outside.py")
        self.base = commit(self.root, "base")
        write(self.root, "pkg/api.py", HEAD_API)
        self.head = commit(self.root, "head")

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def write_stub(self):
        self.program.write_text(self.stub_source())
        self.program.chmod(0o755)

    def stub_source(self):
        """A ty that reports what the test chose, chosen by the tree it is given, and records how it was
        called, as the fixture's attributes stand when the stub is written: a test that changes one writes
        the stub again."""
        return f"""#!/bin/sh
pwd > {self.logs}/cwd
printf '%s\\n' "$@" > {self.logs}/argv
env | cut -d= -f1 | sort > {self.logs}/env
printf '%s' "$RAYON_NUM_THREADS" > {self.logs}/threads
[ -L pkg/link.py ] && echo link > {self.logs}/link
cat pkg/caller.py pkg/subst.txt > {self.logs}/kept
[ -L outside.py ] && echo outside > {self.logs}/link
echo $$ > {self.logs}/pid
set -- $(cat {self.logs}/argv)
while [ "$1" != --config-file ]; do shift; done
cp "$2" {self.logs}/config.toml
[ -f {self.home}/stderr.out ] && cat {self.home}/stderr.out >&2
if [ "{self.allocate}" -gt 0 ]; then {sys.executable} -c "b'a' * ({self.allocate} * 1024 * 1024)" || exit 134; fi
sleep {self.sleep}
if grep -q -- '-> int' pkg/api.py; then cat {self.logs}/../head.out; else sleep {self.sleep_base}; cat {self.logs}/../base.out; fi
[ "{self.signal}" -gt 0 ] && kill -{self.signal} $$
exit {self.status}
"""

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

    def test_a_clean_head_is_one_check_that_says_no_base_was_scanned(self):
        # Nothing to compare a clean head with: the base scan, here one that would not finish, is skipped.
        self.outputs(head="All checks passed!\n")
        self.sleep_base, self.sleep = 30, 0
        self.write_stub()
        started = time.monotonic()
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, [], time.monotonic() + 10)
        self.assertEqual(checks, {("ty", "."): {"tool": "ty", "path": ".", "source": "local", "state": "complete",
                                                 "findings": [], "comparison": "complete",
                                                 "note": "The head reports no diagnostic, so the base was not scanned."}})
        self.assertLess(time.monotonic() - started, 10)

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
        # What sh adds for itself aside (PWD, SHLVL, _), and what macOS adds to anything a Python process
        # execs, only what the tool needs: no credential or setting.
        added = {"PWD", "SHLVL", "_"} | ({"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set())
        self.assertEqual(set(names) - added, {"PATH", "HOME", "TMPDIR", "RAYON_NUM_THREADS"})
        # A fixed share of the reviewer's cores, whatever the machine has.
        self.assertEqual((self.logs / "threads").read_text(), str(scanners.TY_THREADS))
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

    def test_the_tree_is_the_commit_whatever_the_repositorys_attributes_say(self):
        self.outputs()
        result = self.scan()
        self.assertEqual(result["state"], "complete", result)
        # Neither export-ignore nor export-subst applied: every regular blob is there as committed.
        self.assertEqual((self.logs / "kept").read_text(), CALLER + "$Format:%H$\n")
        blobs = subprocess.check_output(["git", "-C", str(self.root), "ls-tree", "-r", "--full-tree", self.head], text=True)
        committed = {entry.split("\t")[1]: entry.split()[2] for entry in blobs.splitlines()
                     if entry.split()[0] in ("100644", "100755")}
        self.assertEqual(result["blobs"], committed)

    def test_a_tree_beyond_the_entry_limit_is_not_materialized(self):
        self.outputs()
        with patch.object(scanners, "TY_ENTRIES_LIMIT", 5):
            self.assertEqual(self.scan()["reason"], "source tree has too many entries")
        self.assertFalse((self.logs / "argv").exists(), "nothing ran")
        with patch.object(scanners, "TY_ENTRIES_LIMIT", 500):
            self.assertEqual(self.scan()["state"], "complete")
        # A tree cut off half-way, read-only files and all, leaves no scratch directory behind.
        before = set(Path(tempfile.gettempdir()).glob("review-ty-*"))
        with patch.object(scanners, "TY_TREE_LIMIT", 200):
            self.assertEqual(self.scan()["reason"], "source tree exceeds size limit")
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("review-ty-*")), before)

    def test_a_blob_that_is_not_a_regular_file_is_refused_not_left_out(self):
        # ls-tree prints a file's mode as 100644 or 100755; should another reach the listing, the file is not
        # silently missing from the check, whose evidence would then be of another tree. A submodule is.
        self.outputs()
        oid = "4" * 40
        blobs = {"pkg/api.py": "1" * 40, "pkg/caller.py": "2" * 40, "pkg/subst.txt": "3" * 40}
        content = {"1" * 40: BASE_API.encode(), "2" * 40: CALLER.encode(), "3" * 40: b"$Format:%H$\n"}
        listing = [f"100644 blob {blobs[path]}".encode() + f"{len(content[blobs[path]]):>7}\t{path}".encode()
                   for path in blobs]
        listing.insert(1, f"100664 blob {oid}      2\tdeep.py".encode())
        listing.append(f"160000 commit {oid}      -\tsub".encode())

        class Records:
            """What _git yields: the listing the test chose, then each blob asked for."""

            def __init__(self, records):
                self.records = iter(records)

            def until(self, delimiter, limit):
                return next(self.records, None)

            def take(self, size, sink):
                sink.write(next(self.records)[:size])

            def rest(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *exception):
                return None

        def git(root, arguments, deadline, feed=None):
            if arguments[0] == "ls-tree":
                return Records(listing)
            asked = [line.strip().decode() for line in feed or ()]
            return Records([part for oid in asked for part in (f"{oid} blob {len(content[oid])}\n".encode(), content[oid], b"")])

        with patch.object(scanners, "_git", git):
            self.assertEqual(self.scan()["reason"], "source tree has an unusable path")
            self.assertFalse((self.logs / "argv").exists(), "nothing ran")
            del listing[1]
            # The submodule is left out, as ever, and the rest of the tree is checked.
            result = self.scan()
            self.assertEqual((result["state"], result.get("reason"), result.get("blobs")), ("complete", None, blobs))
            self.assertEqual((self.logs / "kept").read_text(), CALLER + "$Format:%H$\n")
            # An object a partial clone lacks has no size in the listing: it is not fetched, and named.
            listing[0] = f"100644 blob {blobs['pkg/api.py']}      -\tpkg/api.py".encode()
            self.assertEqual(self.scan()["reason"], "source unavailable")

    def test_a_git_command_that_does_not_finish_is_timed_out_within_the_budget(self):
        hanging = self.home / "git"
        hanging.write_text("#!/bin/sh\necho $$ > {self.logs}/git-pid\nsleep 30\n".replace("{self.logs}", str(self.logs)))
        hanging.chmod(0o755)
        self.outputs()
        with patch.object(scanners, "GIT_PROGRAM", str(hanging)):
            started = time.monotonic()
            result = self.scan(timeout=1)
            self.assertEqual((result["state"], result["reason"]), ("could-not-check", "timed out"))
            self.assertLess(time.monotonic() - started, 10)
            with self.assertRaises(ProcessLookupError):
                os.kill(int((self.logs / "git-pid").read_text()), 0)
            # One Git command is bounded by its own allowance as well as by the review's remaining budget,
            # which the materialization counts against: nothing is left for a scanner afterwards.
            with patch.object(scanners, "TY_GIT_SECONDS", 1):
                started = time.monotonic()
                self.assertEqual(self.scan(timeout=30)["reason"], "timed out")
                self.assertLess(time.monotonic() - started, 10)
            started = time.monotonic()
            checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, [], time.monotonic() + 1)
            self.assertEqual(checks, {("ty", "."): {"tool": "ty", "path": ".", "source": "local", "state": "could-not-check",
                                                     "findings": [], "reason": "timed out"}})
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(self.scan(timeout=0)["reason"], "static check time budget exhausted")
        self.assertFalse((self.logs / "argv").exists(), "no scanner ran")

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
        # A report without ty's last line is not ty's: a binary or wrapper that prints nothing and exits 0
        # is not a clean head.
        self.outputs(head="")
        self.assertEqual(self.scan()["reason"], "unusable scan")
        self.outputs(head="\n \n")
        self.assertEqual(self.scan()["reason"], "unusable scan")
        self.outputs(head="pkg/caller.py:4:18: error[invalid-argument-type] Argument is incorrect\n")
        self.assertEqual(self.scan()["reason"], "unusable scan")
        # ty's own word that it found nothing to check is not a pass, on either stream: the real ty prints
        # its notices on stderr.
        self.outputs(head="WARN No python files found under the given path(s)\nAll checks passed!\n")
        self.assertEqual(self.scan(), {"state": "could-not-check", "findings": {},
                                       "reason": "scanner notice: No python files found under the given path(s)"})
        self.outputs(head="All checks passed!\n")
        (self.home / "stderr.out").write_text("WARN No python files found under the given path(s)\n")
        self.assertEqual(self.scan()["reason"], "scanner notice: No python files found under the given path(s)")
        (self.home / "stderr.out").write_text("panicked at src/main.rs\n")
        self.assertEqual(self.scan()["reason"], "unusable scan")
        (self.home / "stderr.out").unlink()
        self.outputs(head="WARN Something else\nWARN Another notice\nFound 0 diagnostics\n")
        self.assertEqual(self.scan()["reason"], "scanner notice: Something else")
        self.outputs(head="/etc/passwd:1:1: error[invalid-argument-type] Argument is incorrect\nFound 1 diagnostic\n")
        self.assertEqual(self.scan()["reason"], "unusable scan", "a path outside the project is not mapped")
        with patch.object(scanners, "TY_TREE_LIMIT", 10):
            self.assertEqual(self.scan()["reason"], "source tree exceeds size limit")
        # The report is read through a pipe and cut off at its bound, never spooled without end.
        self.outputs(head="x" * (scanners.LIMIT + 1) + "\n")
        self.assertEqual(self.scan()["reason"], "report exceeds size limit")

    def test_the_scanner_memory_is_bounded(self):
        if sys.platform != "linux":
            self.skipTest("only Linux enforces an address-space limit")
        self.outputs()
        self.allocate = 200
        self.write_stub()
        self.assertEqual(self.scan()["state"], "complete", "unbounded, the allocation succeeds")
        with patch.object(scanners, "TY_MEMORY", 64 * 1024 * 1024):
            result = self.scan()
        # The allocation fails and ends the scanner by its own status, as a program that cannot allocate
        # ends by an abort: named, not a report of nothing read as one that could not be parsed.
        self.assertEqual(result["state"], "could-not-check")
        self.assertEqual(result["reason"], "scanner exited with status 134")

    def test_the_stub_ends_when_its_allocation_fails(self):
        # What the Linux test depends on, where it can run: an allocation that fails ends the stub with
        # its own status before it reports anything, whichever interpreter does the allocating.
        self.outputs()
        self.allocate = 200
        failing = self.home / "failing-python"
        failing.write_text("#!/bin/sh\nexit 1\n")
        failing.chmod(0o755)
        with patch.object(sys, "executable", str(failing)):
            self.write_stub()
        self.assertEqual(self.scan()["reason"], "scanner exited with status 134")

    def test_the_stub_allocates_what_the_fixture_says_when_written(self):
        # The stub is written from the fixture's attributes at that moment: one written while the
        # allocation is zero allocates nothing, and a test that raises it must write the stub again.
        self.outputs()

        # The stub's own peak resident set, by a parent whose only child it is (ru_maxrss of the children
        # is the largest so far, so a parent with other children would not tell this one's): bytes on
        # macOS, KiB on Linux. The pages are written, not only reserved, as a limit on address space
        # counts reserved ones and this measures the resident ones.
        def footprint():
            probe = subprocess.run([sys.executable, "-c",
                                    "import resource, subprocess, sys; subprocess.run(sys.argv[1:], stdout=subprocess.DEVNULL, "
                                    "stderr=subprocess.DEVNULL); "
                                    "print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)",
                                    str(self.program), "check", "--config-file", "/dev/null"], cwd=self.home,
                                   capture_output=True, text=True, check=True)
            return int(probe.stdout.strip())

        unit = 1 if sys.platform == "darwin" else 1024
        self.assertLess(footprint(), 150 * 1024 * 1024 // unit)
        self.allocate = 200
        self.assertIn("b'a' * (200 * 1024 * 1024)", self.stub_source())
        self.write_stub()
        self.assertGreaterEqual(footprint(), 150 * 1024 * 1024 // unit)

    def test_the_wrapper_bounds_the_scanners_processor_time_and_memory(self):
        # The kernel's own clocks behind the reviewer's: a scanner that spins is ended by its processor-time
        # limit, and the scan is launched through the wrapper with both limits. The soft limit sends SIGXCPU
        # a second before the hard one sends SIGKILL; a scanner that ends on the first is the usual case.
        started = time.monotonic()
        proc = subprocess.Popen([sys.executable, "-I", "-c", scanners.TY_LIMIT, str(scanners.TY_MEMORY), "1", sys.executable,
                                 "-c", "while True: pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            self.assertIn(proc.wait(timeout=30), (-signal.SIGKILL, -signal.SIGXCPU))
        finally:
            proc.kill()
        self.assertLess(time.monotonic() - started, 30)
        marker = self.home / "limits"
        wrapper = ("import os, sys; open(sys.argv[1], 'w').write(sys.argv[2]); "
                   "os.execvp(sys.argv[3], sys.argv[3:])")
        self.outputs()
        with patch.object(scanners, "TY_LIMIT", wrapper), patch.object(scanners, "TY_MEMORY", str(marker)), \
                patch.object(scanners, "TY_CPU_SECONDS", 7):
            self.assertEqual(self.scan()["state"], "complete")
        self.assertEqual(marker.read_text(), "7")
        self.assertEqual(scanners.TY_CPU_SECONDS, scanners.TY_THREADS * scanners.TY_SECONDS)
        # A reviewer under a hard processor-time limit of its own keeps that stricter one: the wrapper
        # clamps its bound to it instead of failing to raise the limit, and the scanner still runs, with
        # the clock (SIGXCPU, the soft limit) still a second before the hard one.
        marker.unlink()
        under = ["/bin/sh", "-c", 'ulimit -t 2 && exec "$@"', "sh", sys.executable, "-I", "-c", scanners.TY_LIMIT,
                 str(scanners.TY_MEMORY), "7", sys.executable, "-c",
                 "import resource; open(%r, 'w').write(repr(resource.getrlimit(resource.RLIMIT_CPU)))" % str(marker)]
        proc = subprocess.run(under, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""), proc.stderr)
        self.assertEqual(marker.read_text(), "(1, 2)")
        # A hard limit of the reviewer's own above the bound does not widen the second above the clock:
        # a scanner that goes on past SIGXCPU ends there all the same.
        marker.unlink()
        # (30 seconds, as macOS takes no higher hard limit.)
        wide = under[:2] + ['ulimit -t 30 && exec "$@"'] + under[3:]
        proc = subprocess.run(wide, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""), proc.stderr)
        self.assertEqual(marker.read_text(), "(7, 8)")
        # A bound that cannot be set is refused by a status of its own, not a scanner that runs without it.
        refused = subprocess.run([sys.executable, "-I", "-c", scanners.TY_LIMIT, "1", "x", sys.executable, "-c", "print('ran')"],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual((refused.returncode, refused.stderr), (125, "ty: could not bound its processor time\n"))
        marker.unlink()
        self.status = 125
        self.write_stub()
        self.assertEqual(self.scan()["reason"], "could not bound the scanner")
        # The kernel's processor-time clock is named, not "status -24"; a kill from elsewhere is not
        # blamed on the clock.
        self.status, self.signal = 0, signal.SIGXCPU
        self.write_stub()
        self.assertEqual(self.scan()["reason"], "scanner exceeded its processor time")
        self.signal = signal.SIGKILL
        self.write_stub()
        self.assertEqual(self.scan()["reason"], "scanner was killed")
        self.signal = 0
        self.write_stub()

    def test_names_one_file_system_would_write_as_one_file_are_refused(self):
        # Two paths of the commit that differ only by case or Unicode form: one file on such a file system.
        self.outputs()
        def stage(path):
            # As typed: macOS would otherwise store the name in NFC and undo the test's second spelling.
            blob = subprocess.check_output(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"], input=b"x = 1\n").decode().strip()
            subprocess.run(["git", "-C", str(self.root), "-c", "core.precomposeunicode=false", "update-index", "--add",
                            "--cacheinfo", f"100644,{blob},{path}"], check=True)
        for path in ("tools", "Tools/run.py", "caf\u00e9.py", "cafe\u0301.py"):
            stage(path)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test", "-c", "user.email=t@example.org",
                        "commit", "-qm", "colliding names"], check=True)
        self.head = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(self.scan()["reason"], "source tree has an unusable path")
        subprocess.run(["git", "-C", str(self.root), "reset", "-q", "--hard", "HEAD~1"], check=True)

        def commit_paths(paths):
            for path in paths:
                stage(path)
            subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test", "-c", "user.email=t@example.org",
                            "commit", "-qm", "directory spellings"], check=True)
            self.head = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()

        def uncommit():
            subprocess.run(["git", "-C", str(self.root), "reset", "-q", "--hard", "HEAD~1"], check=True)
            self.head = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()

        # Two spellings of one directory, by case or Unicode form, are one directory on such a file system
        # and two on the reviewer's: refused, whatever the files in them are named. Each pair alone, on the
        # fixture's tree; one spelling of each is a tree.
        for paths in (("Lib/one.py", "lib/two.py"), ("caf\u00e9/one.py", "cafe\u0301/two.py"),
                     # Nested under a parent both spellings share, with a file between them in the listing.
                     ("Lib/Sub/one.py", "Lib/api.py", "Lib/sub/two.py")):
            with self.subTest(paths=paths):
                commit_paths(paths)
                self.assertEqual(self.scan()["reason"], "source tree has an unusable path")
                uncommit()
        commit_paths(("Lib/one.py", "Lib/two.py", "cafe\u0301/one.py"))
        self.assertEqual(self.scan()["state"], "complete", self.scan())
        uncommit()
        # Nesting is bounded too: what the reviewer keeps of the tree grows with every directory.
        self.head = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD~1"], text=True).strip()
        self.assertEqual(self.scan()["state"], "complete")
        with patch.object(scanners, "TY_PATH_DEPTH", 1):
            self.assertEqual(self.scan()["reason"], "source tree has an unusable path")
        # So is the path text the reviewer keeps of the tree, folded for this very check, and so is the
        # number of directories, each of which costs its entries whatever its name's length.
        with patch.object(scanners, "TY_PATHS_LIMIT", 40):
            self.assertEqual(self.scan()["reason"], "source tree has too many directories")
        listed = subprocess.check_output(["git", "-C", str(self.root), "ls-tree", "-r", "--name-only", "-z", self.head])
        directories = {str(parent) for name in listed.split(b"\0") if name
                       for parent in Path(name.decode()).parents if str(parent) != "."}
        with patch.object(scanners, "TY_DIRECTORIES", len(directories)):
            self.assertEqual(self.scan()["state"], "complete", self.scan())
        with patch.object(scanners, "TY_DIRECTORIES", len(directories) - 1):
            self.assertEqual(self.scan()["reason"], "source tree has too many directories")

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

    def test_a_diagnostic_moved_within_an_unchanged_file_is_introduced(self):
        # Same rule and message on both revisions and as many on the head as on the base: only the line tells
        # the one the change added from the one it fixed.
        row = "pkg/legacy.py:{}:14: error[invalid-explicit-return] Return type does not match returned value\n"
        self.outputs(base=row.format(1) + "Found 1 diagnostics\n", head=row.format(3) + "Found 1 diagnostics\n")
        files = [source.File("pkg/api.py", "@@ -1,2 +1,2 @@\n def f(x: int) -> str:\n-    return x\n+    return x\n", "modified")]
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 30)
        self.assertEqual([(r["line"], r["change"]) for r in checks["ty", "pkg/legacy.py"]["findings"]], [(3, "introduced")])
        self.assertEqual(checks["ty", "pkg/legacy.py"]["comparison"], "complete")
        # A file the change touches (so not of the same blob) is compared as before: by count, where lines shift.
        self.outputs(base=row.format(1) + "Found 1 diagnostics\n", head=row.format(1) + "Found 1 diagnostics\n")
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings,
                                    [*files, source.File("pkg/legacy.py", "", "modified")], time.monotonic() + 30)
        self.assertEqual(sorted(checks), [("ty", ".")])

    def test_two_diagnostics_on_one_line_of_an_unchanged_file_are_told_apart_by_column(self):
        # Same rule, message and line on both revisions: one fixed on the line and another added beside it.
        row = "pkg/legacy.py:5:{}: error[invalid-argument] Argument is incompatible\n"
        self.outputs(base=row.format(5) + "Found 1 diagnostics\n", head=row.format(20) + "Found 1 diagnostics\n")
        files = [source.File("pkg/api.py", "@@ -1,2 +1,2 @@\n def f(x: int) -> str:\n-    return x\n+    return x\n", "modified")]
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 30)
        self.assertEqual([(r["line"], r["column"], r["change"]) for r in checks["ty", "pkg/legacy.py"]["findings"]],
                         [(5, 20, "introduced")])
        self.outputs(base=row.format(20) + "Found 1 diagnostics\n", head=row.format(5) + row.format(20) + "Found 2 diagnostics\n")
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 30)
        # What the base explains is left out of the report, as ever.
        self.assertEqual([(r["column"], r["change"]) for r in checks["ty", "pkg/legacy.py"]["findings"]], [(5, "introduced")])

    def test_the_settings_are_validated(self):
        self.assertEqual(scanners.ty_settings({"python": "/opt/env"}), {"root": ".", "python_version": "3.12", "exclude": [], "python": "/opt/env"})
        # One argument to ty, so a space in the environment's path is nothing special.
        self.assertEqual(scanners.ty_settings({"python": "/opt/Python Envs/project"})["python"], "/opt/Python Envs/project")
        for value in ({"python": "env"}, {"python": "rel env"}, {"python": "/x\n"}, {"python": "/x\ty"}, {"python": ""},
                      {"python": "/x", "python_version": "3.6"}, {"python": "/x", "python_version": 312},
                      {"python": "/x", "root": "/abs"}, {"python": "/x", "root": "../up"}, {"python": "/x", "root": 5}, {"python": "/x", "exclude": "tests"},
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

    def test_a_sub_root_is_checked_as_its_own_project_and_its_paths_keep_the_prefix(self):
        # ty takes --project as the root of its import search path too: a directory that is a project of its own.
        write(self.root, "lib/api.py", BASE_API)
        write(self.root, "lib/caller.py", CALLER.replace("pkg.api", "api"))
        self.base = commit(self.root, "base with a library")
        write(self.root, "lib/api.py", HEAD_API)
        self.head = commit(self.root, "head with a library")
        self.settings.update(root="lib", exclude=["legacy.py"])
        files = [source.File("lib/api.py", "@@ -1,2 +1,2 @@\n def f(x: int) -> str:\n-    return x\n+    return x\n", "modified")]
        checks = scanners.ty_checks(self.root, self.head, self.root, self.base, self.settings, files, time.monotonic() + 60)
        caller = checks["ty", "lib/caller.py"]
        self.assertEqual([(r["line"], r["rule"], r["change"]) for r in caller["findings"]], [(5, "missing-attribute", "introduced")])
        # Only the project is checked, and its paths, relative to the working directory, keep the root's
        # prefix: the repository's own files, which have their diagnostics, are not in the report.
        self.assertEqual(sorted(self.scan()["findings"]), ["lib/caller.py"])
        self.assertEqual(sorted(self.scan("base")["findings"]), ["lib/api.py"])

    def test_a_root_without_a_python_file_is_not_a_pass(self):
        write(self.root, "docs/readme.md", "text\n")
        self.head = commit(self.root, "docs")
        self.settings["root"] = "docs"
        self.assertEqual(self.scan()["reason"], "scanner notice: No python files found under the given path(s)")

    def test_a_missing_environment_is_incomplete(self):
        self.settings["python"] = str(self.home / "absent")
        self.assertEqual(self.scan(), {"state": "could-not-check", "findings": {}, "reason": "Python environment unavailable"})

    def test_a_directory_that_is_no_environment_is_refused_by_ty(self):
        self.settings["python"] = str(self.home / "env")
        self.assertEqual(self.scan()["reason"], "scanner exited with status 2")


class TyProjectTests(unittest.TestCase):
    def test_the_settings_page_refuses_ty_settings_that_would_not_load(self):
        # Saved as typed, they would fail every later load of the project list, so every project.
        checkout = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, checkout)
        url = "https://github.com/org/repo"
        config = {"projects": [{"provider": "github", "url": url, "requester_ids": [1], "checkout": str(checkout)}]}
        with patch.dict(os.environ):
            os.environ.pop("REVIEW_PROJECTS", None)
            # Nothing is written: the error ends the save before a bundle is made.
            with self.assertRaisesRegex(ValueError, "ty python must be"):
                settings.edit_project(config, Path("/state"), Path("/old"), url, "ty", '{"python": "env"}')
            settings.edit_project(config, Path("/state"), Path("/old"), url, "ty", '{"python": "/opt/env"}')
            self.assertEqual(config["projects"][0]["ty"], {"python": "/opt/env"})
    def test_the_image_ships_the_pinned_ty_and_its_version_is_checked_by_its_first_two_words(self):
        dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text()
        self.assertIn("/ty/releases/download/1.2.0/", dockerfile)
        # The Linux build prints `ty 1.2.0` and nothing after it; another build adds a hash and a date.
        self.assertIn('test "$(ty --version | cut -d\' \' -f1,2)" = "ty 1.2.0"', dockerfile)
        self.assertEqual("ty 1.2.0 (540d14e83 2026-12-04)".split(" ")[:2], ["ty", "1.2.0"])

    def test_a_project_entry_validates_and_keeps_its_ty_settings(self):
        row = dict(provider="github", url="https://github.com/org/repo", checkout="/tmp", requester_ids=[1],
                   ty={"python": "/opt/env", "exclude": ["tests/"]})
        self.assertEqual(config.project_from(row).ty, {"root": ".", "python_version": "3.12", "exclude": ["tests/"], "python": "/opt/env"})
        self.assertEqual(config.project_from(dict(row, ty={})).ty, {})
        with self.assertRaisesRegex(ValueError, "ty python must be"):
            config.project_from(dict(row, ty={"root": "src"}))
        # Kept when a legacy project list is saved as projects.json, as the other optional fields are.
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state)
        (state / "hooks.json").write_text(json.dumps({"projects": [dict(row, checkout="/tmp")]}))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REVIEW_PROJECTS", None)
            self.assertEqual(next(iter(config.load_config(state).values())).ty, config.project_from(row).ty)
        self.assertEqual(json.loads((state / "projects.json").read_text())["projects"][0]["ty"], row["ty"])

    def test_the_poller_passes_the_settings_and_the_recheck_fingerprints_them(self):
        project = config.project_from(dict(provider="github", url="https://github.com/org/repo", checkout="/tmp",
                                           requester_ids=[1], ty=SETTINGS))
        with patch.object(poll.history, "interval", return_value=None):
            argv = poll.review_options(project, Path("/state"), "regular")
        self.assertEqual(json.loads(argv[argv.index("--ty") + 1]), scanners.ty_settings(SETTINGS))
        with patch.object(shepherd_recheck.history, "interval", return_value=None):
            with patch.object(shepherd_recheck, "review_parameters", return_value={}):
                first = shepherd_recheck.policy(project, {}, Path("/state"))
                second = shepherd_recheck.policy(config.project_from(dict(provider="github", url="https://github.com/org/repo",
                                                                         checkout="/tmp", requester_ids=[1])), {}, Path("/state"))
        self.assertNotEqual(first, second)

    def test_the_settings_page_lists_the_field(self):
        self.assertIn("ty", settings.PROJECT_FIELDS)
        self.assertEqual(set(settings.PROJECT_FIELDS), {row[0] for row in settings.PROJECT_ROW_FIELDS})


class TyReviewTests(unittest.TestCase):
    """The review itself: off by default, and a ty that cannot run never fails the review."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start(patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.root / "state"), "REVIEW_OSV_DOWNLOAD_DATABASES": "0",
                                           "GITLAB_API_BASE": "https://gitlab.test/api/v4"}))
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        write(self.root, "pkg/api.py", BASE_API)
        self.base = commit(self.root, "base")
        write(self.root, "pkg/api.py", HEAD_API)
        self.head = commit(self.root, "head")
        self.url = "https://github.com/org/repo/pull/7"

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def review(self, *extra):
        file = source.File("pkg/api.py", "@@ -1,2 +1,2 @@\n def f(x: int) -> str:\n-    return x\n+    return x\n", "modified")
        change = source.Change(self.head, [file], self.url, patch_base=self.base)
        self.start(patch.object(cli, "forge_change", return_value=change))
        self.start(patch.object(scanners, "ci_results", return_value={}))
        self.start(patch.object(cli, "scan_files", return_value=[]))
        self.start(patch.object(scanners, "local", return_value=scanners.completed("hadolint", "x", "local", [])))
        self.start(patch.object(scanners, "compare_base"))
        invoke = self.start(patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}))
        args = cli.parser().parse_args(["--change", "org/repo#7", "--expected-change-url", self.url, "--repo", str(self.root),
                                        "--cache-dir", str(self.root / "cache"), "--max-input-tokens", "6000", *extra])
        report, _ = cli.run_request(args)
        return report, invoke

    def test_nothing_runs_for_a_project_that_has_not_opted_in(self):
        ty = self.start(patch.object(scanners, "ty_scan"))
        report, invoke = self.review()
        ty.assert_not_called()
        self.assertFalse(any(c["tool"] == "ty" for c in report.get("static_checks", [])))
        self.assertEqual(invoke.call_count, 1)

    def test_an_unavailable_environment_is_reported_and_the_review_goes_on(self):
        scan = self.start(patch.object(scanners, "ty_scan", return_value={"state": "could-not-check", "findings": {},
                                                                          "reason": "Python environment unavailable"}))
        report, invoke = self.review("--ty", json.dumps({"python": str(self.root / "absent")}))
        self.assertEqual(scan.call_args.args[1:], (self.head, {"root": ".", "python_version": "3.12", "exclude": [],
                                                              "python": str(self.root / "absent")}))
        self.assertLessEqual(scan.call_args.kwargs["timeout"], scanners.TY_SECONDS)
        ty = [c for c in report["static_checks"] if c["tool"] == "ty"]
        self.assertEqual([(c["state"], c["reason"]) for c in ty], [("could-not-check", "Python environment unavailable")])
        self.assertEqual(report["state"], "partial")
        self.assertEqual(invoke.call_count, 1)

    def test_a_non_python_change_runs_nothing(self):
        ty = self.start(patch.object(scanners, "ty_scan"))
        write(self.root, "docs/readme.md", "text\n")
        head = commit(self.root, "docs")
        file = source.File("docs/readme.md", "@@ -0,0 +1 @@\n+text\n", "added")
        change = source.Change(head, [file], self.url, patch_base=self.head)
        self.start(patch.object(cli, "forge_change", return_value=change))
        self.start(patch.object(scanners, "ci_results", return_value={}))
        self.start(patch.object(cli, "scan_files", return_value=[]))
        self.start(patch.object(scanners, "local", return_value=scanners.completed("hadolint", "x", "local", [])))
        self.start(patch.object(scanners, "compare_base"))
        self.start(patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}))
        args = cli.parser().parse_args(["--change", "org/repo#7", "--expected-change-url", self.url, "--repo", str(self.root),
                                        "--cache-dir", str(self.root / "cache"), "--max-input-tokens", "6000",
                                        "--ty", json.dumps({"python": "/opt/env"})])
        report, _ = cli.run_request(args)
        ty.assert_not_called()
        # --ty by name, with nothing to check: said as a check that could not be made, not a silent pass.
        self.assertEqual([(c["tool"], c["state"], c["reason"]) for c in report.get("static_checks", []) if c["tool"] == "ty"],
                         [("ty", "could-not-check", "the change has no Python file")])

    def test_a_project_opt_in_on_a_change_without_a_python_file_adds_no_row(self):
        # A project's opt-in on a change without a Python file adds no row and no partial state: nothing was
        # asked of this change. So whether main() applied it or the poller handed it to its child on the
        # command line, as --ty. --ty on a command line of a person's is asked for by name, and says so,
        # even where its settings are the project's own.
        ty = self.start(patch.object(scanners, "ty_scan"))
        docs = source.File("docs/readme.md", "@@ -0,0 +1 @@\n+text\n", "added")
        change = source.Change(self.head, [docs], self.url, patch_base=self.base)
        self.start(patch.object(cli, "forge_change", return_value=change))
        self.start(patch.object(scanners, "ci_results", return_value={}))
        self.start(patch.object(cli, "scan_files", return_value=[]))
        self.start(patch.object(scanners, "local", return_value=scanners.completed("hadolint", "x", "local", [])))
        self.start(patch.object(scanners, "compare_base"))
        self.start(patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}))
        row = {"provider": "github", "url": "https://github.com/org/repo", "requester_ids": [1], "checkout": str(self.root),
               "ty": dict(SETTINGS, python="/opt/env")}
        project = config.project_from(row)

        def review(*extra, prepare=None):
            args = cli.parser().parse_args(["--change", "org/repo#7", "--expected-change-url", self.url, "--repo", str(self.root),
                                            "--cache-dir", str(self.root / "cache"), "--max-input-tokens", "6000", *extra])
            args.forge_project = project  # What main() sets for a change of a configured project.
            args.ty_asked = getattr(args, "ty", None) is not None  # As main() records it, before the default.
            if prepare:
                prepare(args)
            report, _ = cli.run_request(args)
            return [c["reason"] for c in report.get("static_checks", []) if c["tool"] == "ty"], report["state"]

        def applied(args):  # main()'s default, for a project that has opted in.
            args.ty = project.ty

        self.assertEqual(review(prepare=applied), ([], "reviewed"))
        with patch.dict(os.environ, {"CURSOR_REVIEW_POLLER_CHILD": "1"}):
            self.assertEqual(review("--ty", json.dumps(project.ty)), ([], "reviewed"))
        # Last: a review of this change asked for by name is partial, and the reviewer replays a reviewed
        # change's report.
        self.assertEqual(review("--ty", json.dumps(project.ty)), (["the change has no Python file"], "partial"))

    def test_a_repo_review_with_ty_is_refused_rather_than_silently_skipped(self):
        # Only a change review, or a local regular review with native evidence, runs the opt-in: anywhere else
        # --ty would be accepted and nothing would run.
        self.start(patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}))
        args = cli.parser().parse_args(["--repo", str(self.root), "--base", self.base, "--head", self.head,
                                        "--cache-dir", str(self.root / "cache"), "--max-input-tokens", "6000",
                                        "--ty", json.dumps({"python": "/opt/env"})])
        with self.assertRaisesRegex(source.ReviewError, "--ty needs --change"):
            cli.run_request(args)

    def test_an_invalid_option_is_refused_at_the_command_line(self):
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            cli.parser().parse_args(["--ty", '{"python": "relative"}'])

