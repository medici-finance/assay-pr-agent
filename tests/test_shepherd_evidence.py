"""The deterministic checker reads exact Git blobs without executing their contents."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import warnings
from unittest.mock import patch

from cursor_pr import cli, engine
from cursor_pr.checks import PYTHON_GRAMMAR, python_syntax_checks
from cursor_pr.poll import private_result
from cursor_pr.shepherd_evidence import corroborated
from cursor_pr.source import ReviewError, local_change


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

    def test_only_private_poller_reviews_collect_shepherd_evidence(self):
        base = self.commit("value = True\n")
        head = self.commit("if value\n    pass\n")
        url = "https://github.com/example/repo/pull/7"
        change = replace(local_change(self.root, base, head), identity=url)
        options = ["--repo", str(self.root), "--change", "example/repo#7", "--expected-change-url", url,
                   "--expected-head", head, "--go-analysis-producer", "check.yml", "--max-input-tokens", "6000"]

        def run(*extra):
            args = cli.parser().parse_args([*options, *extra])
            return cli.run_request(args)[0]

        def go_check(*args):
            return {"tool": "go-analysis", "state": "could-not-check", "findings": []}

        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli.guidance_target, "forge_default_branch", return_value="main"), \
             patch.object(cli, "forge_go_report", side_effect=go_check), \
             patch.object(cli.forge_status, "outcome", return_value="skipped") as status:
            with patch.dict(os.environ, {"CURSOR_REVIEW_POLLER_CHILD": "0"}):
                ordinary = run("--estimate")
                self.assertEqual([entry["tool"] for entry in ordinary["checks"]], ["go-analysis"])
                self.assertNotIn("evidence_producer", ordinary["checks"][0])
                with self.assertRaisesRegex(ReviewError, "private poller review"):
                    run("--estimate", "--shepherd-evidence")
            status.reset_mock()
            with patch.dict(os.environ, {"CURSOR_REVIEW_POLLER_CHILD": "1"}):
                private = run("--estimate", "--shepherd-evidence")
                self.assertEqual([entry["tool"] for entry in private["checks"]], ["python-syntax", "go-analysis"])
                self.assertEqual(private["checks"][-1]["evidence_producer"], "check.yml")
                self.assertEqual(private["forge_status"], "skipped")
                # An estimate runs no pass, so it records no applied guidance.
                self.assertNotIn("guidance", private["review_revisions"])
                with patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}):
                    reviewed = run("--shepherd-evidence", "--cache-dir", str(self.root / "cache"))
                self.assertRegex(reviewed["review_revisions"]["guidance"], "^[0-9a-f]{64}$")
                self.assertEqual(reviewed["review_revisions"]["default_branch"], "main")
                status.assert_not_called()
                with self.assertRaisesRegex(ReviewError, "unpublished"):
                    run("--post", "--shepherd-evidence")

    def test_private_review_seals_the_default_branch_that_decided_its_guidance(self):
        (self.root / ".assay-review.md").write_text("Flag unchecked retries.\n")
        base = self.commit("value = True\n")
        head = self.commit("if value\n    pass\n")
        url = "https://github.com/example/repo/pull/7"
        change = replace(local_change(self.root, base, head), identity=url, base_ref="main")
        args = cli.parser().parse_args([
            "--repo", str(self.root), "--change", "example/repo#7", "--expected-change-url", url,
            "--expected-head", head, "--max-input-tokens", "6000", "--shepherd-evidence",
            "--cache-dir", str(self.root / "cache")])
        # The branch is renamed while the review runs: only the value read for guidance may be sealed.
        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli.guidance_target, "forge_default_branch", side_effect=["main", "trunk"]) as default, \
             patch.object(cli.forge_status, "outcome", return_value="skipped"), \
             patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}), \
             patch.dict(os.environ, {"CURSOR_REVIEW_POLLER_CHILD": "1"}):
            report = cli.run_request(args)[0]
        self.assertEqual(report["review_rules"]["files"], [".assay-review.md"])
        self.assertEqual(report["review_revisions"]["default_branch"], "main")
        self.assertEqual(default.call_count, 1)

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

        # A nested pin that matches the root and the reviewer leaves the chain unambiguous.
        nested_pin.write_text(PYTHON_GRAMMAR + "\n")
        valid = self.commit("value = True\n")
        broken = self.commit("if value\n    pass\n")
        self.assertTrue(corroborated(self.finding(valid, broken), broken, valid))

    def test_nested_pin_matching_the_reviewer_under_another_root_pin_leaves_advice(self):
        # The review's example: a 3.11 reviewer, a 3.12 root pin and a nested 3.11 pin. CI started
        # at the root runs the nested module under 3.12. Here the reviewer's version is nested.
        major, minor = PYTHON_GRAMMAR.split(".")
        root_pin = f"{major}.{int(minor) + 1}\n"
        nested = self.root / "service"
        nested.mkdir()
        self.source = nested / "service.py"
        (nested / ".python-version").write_text(PYTHON_GRAMMAR + "\n")
        valid = self.commit("value = True\n", root_pin)
        broken = self.commit("if value\n    pass\n", root_pin)
        finding = self.finding(valid, broken)
        self.assertEqual(finding["provenance"]["source"], "scanner")
        self.assertFalse(corroborated(finding, broken, valid))

    def test_nested_pin_without_a_root_pin_leaves_advice(self):
        nested = self.root / "service"
        nested.mkdir()
        self.source = nested / "service.py"
        (nested / ".python-version").write_text(PYTHON_GRAMMAR + "\n")
        valid = self.commit("value = True\n", None)
        broken = self.commit("if value\n    pass\n", None)
        self.assertFalse(corroborated(self.finding(valid, broken), broken, valid))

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

    def test_warning_filters_do_not_turn_valid_source_into_a_parse_error(self):
        valid = self.commit("value = True\n")
        warned = self.commit('pattern = "\\d"\n')
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertEqual(self.checks(valid, warned), [])

    def test_source_too_complex_to_parse_gives_no_evidence_and_no_crash(self):
        valid = self.commit("value = True\n")
        nested = self.commit("value = " + "-" * 20000 + "1\n")
        self.assertEqual(self.checks(valid, nested), [])
        broken = self.commit("if value\n    pass\n")
        self.assertEqual(self.checks(nested, broken), [])

    def test_preimage_python_rejects_at_compile_time_gives_no_evidence(self):
        invalid = self.commit("return 1\n")
        broken = self.commit("if value\n    pass\n")
        self.assertEqual(self.checks(invalid, broken), [])

    def test_new_compile_time_error_is_corroborated(self):
        valid = self.commit("value = True\n")
        broken = self.commit("value = True\nreturn value\n")
        finding = self.finding(valid, broken)
        self.assertEqual((finding["path"], finding["line"]), ("service.py", 2))
        self.assertTrue(corroborated(finding, broken, valid))

    def test_integer_digit_limit_of_the_reviewer_process_gives_no_evidence(self):
        valid = self.commit("value = 1\n")
        huge = self.commit("value = " + "9" * 5000 + "\n")
        self.assertEqual(self.checks(valid, huge), [])
