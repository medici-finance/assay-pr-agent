"""The deterministic checker reads exact Git blobs without executing their contents."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from cursor_pr.checks import PYTHON_GRAMMAR, python_syntax_checks
from cursor_pr.poll import private_result
from cursor_pr.shepherd_evidence import corroborated
from cursor_pr.source import local_change


class PythonSyntaxEvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.pin = self.root / ".python-version"
        self.source = self.root / "service.py"
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.filemode", "true")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
                                        *args], cwd=self.root, text=True).strip()

    def commit(self, content, pin=PYTHON_GRAMMAR + ".1\n", *, executable=False):
        self.source.write_text(content)
        self.source.chmod(0o755 if executable else 0o644)
        if pin is None:
            self.pin.unlink(missing_ok=True)
        else:
            self.pin.write_text(pin)
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def checks(self, before, after):
        files = local_change(self.root, before, after).files
        return python_syntax_checks(self.root, after, files, base_root=self.root, base=before)

    def finding(self, before, after):
        report = dict(head=after, state="reviewed", findings=[], checks=self.checks(before, after))
        finding, = private_result(json.dumps(report), after)["findings"]
        return finding

    def test_new_error_requires_the_exact_preimage_to_parse(self):
        valid = self.commit("raise RuntimeError('source must not execute')\n", executable=True)
        broken = self.commit("if value\n    pass\n", executable=True)
        still_broken = self.commit("# Existing parse error\nif value\n    pass\n", executable=True)
        self.assertTrue(self.git("ls-tree", broken, "service.py").startswith("100755 "))
        self.assertEqual(self.checks(broken, still_broken), [])
        finding = self.finding(valid, broken)
        self.assertEqual((finding["path"], finding["line"]), ("service.py", 1))
        self.assertTrue(corroborated(finding, broken, valid))
        self.assertFalse(corroborated(finding, broken, still_broken))
        self.assertFalse(corroborated(finding, still_broken, valid))

    def test_absent_changed_mismatched_and_added_grammar_pins_leave_advice(self):
        for old, new in ((None, None), ("2.7\n", "2.7\n"), (PYTHON_GRAMMAR + ".1\n", PYTHON_GRAMMAR + ".2\n"),
                         (None, PYTHON_GRAMMAR + "\n")):
            with self.subTest(old=old, new=new):
                valid = self.commit("valid = True\n", old)
                broken = self.commit("if value\n    pass\n", new)
                finding = self.finding(valid, broken)
                self.assertEqual(finding["provenance"]["source"], "scanner")
                self.assertFalse(corroborated(finding, broken, valid))

    def test_nested_pin_governs_each_file(self):
        nested = self.root / "service"
        nested.mkdir()
        self.source = nested / "service.py"
        nested_pin = nested / ".python-version"
        nested_pin.write_text("2.7\n")
        valid = self.commit("value = True\n")
        broken = self.commit("print 'valid in Python 2'\n")
        finding = self.finding(valid, broken)
        self.assertEqual(finding["path"], "service/service.py")
        self.assertFalse(corroborated(finding, broken, valid))

        nested_pin.write_text(PYTHON_GRAMMAR + ".1\n")
        valid = self.commit("value = True\n", "2.7\n")
        broken = self.commit("if value\n    pass\n", "2.7\n")
        self.assertTrue(corroborated(self.finding(valid, broken), broken, valid))

    def test_new_or_invalid_nested_pin_leaves_advice(self):
        nested = self.root / "service"
        nested.mkdir()
        self.source = nested / "service.py"
        valid = self.commit("value = True\n")
        nested_pin = nested / ".python-version"
        nested_pin.write_text(PYTHON_GRAMMAR + ".1\n")
        broken = self.commit("if value\n    pass\n")
        self.assertFalse(corroborated(self.finding(valid, broken), broken, valid))

        nested_pin.unlink()
        nested_pin.symlink_to("../.python-version")
        valid = self.commit("value = True\n")
        broken = self.commit("if value\n    pass\n")
        self.assertFalse(corroborated(self.finding(valid, broken), broken, valid))

    def test_script_shebang_overrides_repository_pin_for_repair_admission(self):
        plain = "valid = True\n"
        python2 = "#!/usr/bin/env python2\n"
        for before, after in ((plain, python2 + "print 'valid in python2'\n"),
                              (python2 + plain, "if value\n    pass\n")):
            with self.subTest(before=before, after=after):
                valid = self.commit(before, executable=True)
                broken = self.commit(after, executable=True)
                finding = self.finding(valid, broken)
                self.assertEqual(finding["provenance"]["source"], "scanner")
                self.assertFalse(corroborated(finding, broken, valid))
