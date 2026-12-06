import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from markdown_it import MarkdownIt

from cursor_pr import history

COUPLED = "historically coupled to beta.py, gamma.py, not in this screened set — check that partner too"


def takes_json():
    try:
        return "--json" in subprocess.run(["qualgen", "check", "--help"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return False


JSON_CHECK = takes_json()


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = self.root / "tracking"
        self.git("init", "-q")

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.org", *args],
                       cwd=self.repo, check=True, capture_output=True)

    def advance(self, n):
        for name in ("-source[1].py", "partner.py", "source1.py"):
            (self.repo / name).write_text(f"value={n}\n")
        self.git("add", "--all")
        self.git("commit", "-qm", str(n))
        return history.tip(self.repo)

    def snapshot(self):
        # A mined-looking store. screen reads only its header before it calls qualgen.
        head = self.advance(1)
        header = self.store / "current" / history.HEADER
        header.parent.mkdir(parents=True)
        header.write_text(json.dumps({"tip_sha": head}))
        return head

    def test_incremental_refresh_and_failure_leave_readable_snapshot(self):
        head = self.advance(1)
        history.refresh(self.repo, self.store)
        previous = (self.store / "current").resolve()
        with patch.object(history, "qualgen") as tool:
            history.refresh(self.repo, self.store)
            tool.assert_not_called()
        new_head = self.advance(2)
        with patch.object(history, "qualgen", side_effect=OSError("mine interrupted")):
            with self.assertRaises(OSError):
                history.refresh(self.repo, self.store)
        self.assertEqual(history.mined_tip(previous), head)
        self.assertEqual((self.store / "current").resolve(), previous)
        history.refresh(self.repo, self.store)
        self.assertEqual(history.mined_tip(self.store / "current"), new_head)

    @unittest.skipUnless(JSON_CHECK, "needs a qualgen whose check takes --json, as the image's does")
    def test_real_check_takes_a_filename_that_starts_with_a_dash_and_has_glob_characters(self):
        self.advance(1)
        head = self.advance(2)
        history.refresh(self.repo, self.store)
        result = history.screen(self.repo, self.store, {"-source[1].py", "new.py"}, head)
        self.assertEqual(result["unscreened"], ["new.py"])
        self.assertEqual({a["path"] for a in result["advisories"]}, {"-source[1].py"})
        self.assertIn("partner.py", str(result["advisories"]))

    def test_pending_and_disabled(self):
        self.assertEqual(history.screen(self.repo, self.store, {"x"}, "a"*40)["state"], "unavailable")
        with patch.dict(os.environ, {"REVIEW_QUALGEN_INTERVAL_SECONDS": "0"}):
            self.assertEqual(history.interval(), 0)

    def test_interval_longer_than_a_year_is_refused(self):
        # Accepted, a huge interval would end the miner thread at its first sleep.
        with patch.dict(os.environ, {"REVIEW_QUALGEN_INTERVAL_SECONDS": "31536000"}):
            self.assertEqual(history.interval(), 31536000)
        for value in ("31536001", str(10**10), "-1", "daily", "9" * 5000):
            with self.subTest(value=value), patch.dict(os.environ, {"REVIEW_QUALGEN_INTERVAL_SECONDS": value}), \
                 self.assertRaisesRegex(ValueError, "^REVIEW_QUALGEN_INTERVAL_SECONDS must be an integer from 0 to 31536000$"):
                history.interval()

    def answer(self, head, *files, **more):
        return json.dumps({"schema_version": "qualgen-check-v1", "repo_head": head, "files": list(files), "extensions": {}} | more)

    def test_check_is_asked_for_json_with_literal_paths_and_its_entries_are_read(self):
        head = self.snapshot()
        coupled = {"kind": "coupling-partner", "detail": COUPLED}
        rot = {"kind": "reference-rot", "detail": "names gone.md, which the checkout does not have"}
        files = [dict(path="-source[1].py", could_not_screen=False, advisories=[coupled, rot], later_key=1),
                 dict(path="gone[1].py", could_not_screen=True, reason="no measurable mined history for this path", advisories=[rot]),
                 dict(path="partner.py", could_not_screen=False, advisories=[{"kind": "kind-of-a-later-release", "detail": "shown as it is"}])]
        paths = {"-source[1].py", "gone[1].py", "partner.py"}
        # An extension this reviewer does not know, and keys added later, are left alone.
        output = self.answer(head, *files, extensions={"extra-analysis": {"version": 7, "data": {"x": 1}}}, later="key")
        with patch.object(history, "qualgen", return_value=output) as check, self.assertNoLogs(history.log, level="WARNING"):
            result = history.screen(self.repo, self.store, paths, head)
        # Glob characters and a path the checkout does not have go to Qualgen as they are written.
        self.assertEqual(check.call_args.args, ("check", self.repo, self.store / "current", "--json", "--literal-paths", "--",
                                                "-source[1].py", "gone[1].py", "partner.py"))
        self.assertEqual((result["state"], result["unscreened"], result["history_head"]), ("partial", ["gone[1].py"], head))
        # A path without mined history keeps what was read from the checkout.
        self.assertEqual(result["advisories"], [
            dict(coupled, path="-source[1].py"), dict(rot, path="-source[1].py"), dict(rot, path="gone[1].py"),
            {"path": "partner.py", "kind": "kind-of-a-later-release", "detail": "shown as it is"}])
        lines = history.summary(result)
        self.assertEqual(lines[1], "History screening was partial. Qualgen could not screen 1 selected file.")
        self.assertTrue(lines[2].startswith("- **Check related files.**"))
        self.assertIn(COUPLED, lines[2])
        self.assertIn("**Check broken references.**", lines[3])
        self.assertIn("**Review this history notice.**", lines[5])
        self.assertIn("` kind-of-a-later-release — shown as it is `", lines[5])
        self.assertEqual(len(lines), 6)
        # reference-rot was read from the checkout, which is at another commit than the one reviewed.
        with patch.object(history, "qualgen", return_value=self.answer("b" * 40, *files)):
            elsewhere = history.screen(self.repo, self.store, paths, head)
        self.assertEqual([a["kind"] for a in elsewhere["advisories"]], ["coupling-partner", "kind-of-a-later-release"])
        # Nor is it this review's when the checkout moved while Qualgen ran, whatever head it reported.
        def moving(*args, **kwargs):
            self.advance(2)
            return self.answer(head, *files)
        with patch.object(history, "qualgen", side_effect=moving):
            moved = history.screen(self.repo, self.store, paths, head)
        self.assertEqual([a["kind"] for a in moved["advisories"]], ["coupling-partner", "kind-of-a-later-release"])
        self.git("reset", "-q", "--hard", head)
        with patch.object(history, "qualgen", return_value=self.answer(head, dict(path="partner.py", could_not_screen=False, advisories=[]))):
            quiet = history.screen(self.repo, self.store, {"partner.py"}, head)
        self.assertEqual((quiet["state"], quiet["unscreened"]), ("complete", []))
        self.assertEqual(history.summary(quiet)[-1], "History screening completed with no advisories for the selected files.")

    def test_summary_limits_rows_and_evidence_and_explains_the_hotspot(self):
        detail = "hotspot percentile 0.70 (above the median) — use a stronger execution tier on this change"
        hotspot = {"kind": "stronger-tier", "path": "hot.py", "detail": detail}
        coverage = {"kind": "add-coverage", "path": "src.py", "detail": "x" * 600}
        result = {"state": "complete", "unscreened": [], "advisories": [hotspot, *[coverage] * 23]}
        lines = history.summary(result)
        self.assertEqual(lines[1], "History screening completed for the selected files.")
        self.assertIn("ranked above the median for this screen. Choose the review tier based on the change itself.", lines[2])
        self.assertIn(f"Qualgen reported ` {detail} `", lines[2])
        self.assertIn("Check regression coverage", lines[3])
        self.assertLess(len(lines[3]), 510)
        self.assertEqual(len(lines), 23)
        self.assertEqual(lines[-1], "4 additional Qualgen entries omitted from this comment.")
        self.assertEqual(result["advisories"][1]["detail"], "x" * 600)

    def test_coupling_summary_keeps_the_last_partner_when_the_action_would_clip_it(self):
        partners = [f"tests/integration/test_partner_{index}_flows.py" for index in range(8)]
        partners.append("tests/test_last_partner.py")
        detail = f"historically coupled to {', '.join(partners)}, not in this screened set — check that partner too"
        advisory = {"kind": "coupling-partner", "path": "history.py", "detail": detail}
        result = {"state": "complete", "unscreened": [], "advisories": [advisory]}

        row = history.summary(result)[2]
        self.assertEqual(row, f"- Check related files: ` history.py ` — ` {detail} `")
        self.assertLessEqual(len(row), 500)
        self.assertEqual(result["advisories"][0]["detail"], detail)

        advisory["detail"] += " " + "`" * 500
        row = history.summary(result)[2]
        spans = [child.content for token in MarkdownIt("commonmark").parse(row)
                 for child in (token.children or ()) if child.type == "code_inline"]
        self.assertEqual(len(spans), 2)
        self.assertIn(partners[-1], spans[1])
        self.assertLessEqual(len(row), 500)

    def test_summary_distinguishes_long_paths(self):
        for depth in (9, 40):
            common = "a-deep-directory/" * depth
            paths = [common + name for name in ("first.py", "second.py")]
            advices = [{"kind": "reference-rot", "path": path, "detail": "names gone.md"} for path in paths]
            result = {"state": "complete", "unscreened": [], "advisories": advices}

            for path, row in zip(paths, history.summary(result)[2:]):
                with self.subTest(path=path):
                    if depth == 9:
                        self.assertIn(f"` {path} `", row)
                    else:
                        self.assertIn(f"/{Path(path).name} `", row)
                        self.assertIn("` a-deep-directory/", row)
                        self.assertIn("…", row)
                    self.assertIn("names gone.md", row)
                    self.assertLessEqual(len(row), 500)

    def test_summary_distinguishes_long_paths_with_a_shared_tail(self):
        for kind, detail in (("reference-rot", "names gone.md"), ("coupling-partner", COUPLED * 5)):
            for marks in ("", "`" * 90):
                tail = "a-deep-directory/" * 40 + (marks + "/" if marks else "") + "same.py"
                roots = ("first/", "second/")
                advisories = [{"kind": kind, "path": root + tail, "detail": detail} for root in roots]
                result = {"state": "complete", "unscreened": [], "advisories": advisories}

                for root, row in zip(roots, history.summary(result)[2:]):
                    with self.subTest(kind=kind, root=root, backticks=bool(marks)):
                        spans = [child.content for token in MarkdownIt("commonmark").parse(row)
                                 for child in (token.children or ()) if child.type == "code_inline"]
                        self.assertTrue(spans[0].startswith(root), spans[0])
                        self.assertTrue(spans[0].endswith("/same.py"), spans[0])
                        self.assertIn("…", spans[0])
                        self.assertLessEqual(len(row), 500)

    def test_summary_distinguishes_paths_that_differ_only_in_the_middle(self):
        detail = "names " + "removed-target.md, " * 16
        for depth in (5, 40):
            prefix = "shared-start/" * depth
            suffix = "/shared-end" * depth + "/source.py"
            paths = [prefix + directory + suffix for directory in ("first", "second")]
            advisories = [{"kind": "reference-rot", "path": path, "detail": detail} for path in paths]
            result = {"state": "complete", "unscreened": [], "advisories": advisories}

            rows = history.summary(result)[2:]
            self.assertNotEqual(rows[0], rows[1])
            for path, row in zip(paths, rows):
                self.assertIn(detail.strip(), row)
                self.assertLessEqual(len(row), 500)
                if depth == 5:
                    self.assertIn(f"` {path} `", row)
                else:
                    self.assertIn("…", row)
                    self.assertIn("/source.py", row)
                    self.assertRegex(row, r"\(path [0-9a-f]{10}\)")

    def test_reference_rot_summary_reserves_space_for_a_short_stale_target(self):
        path = "nested-directory/" * 26 + "source.md"
        detail = "names removed-reference-target.md"
        advisory = {"kind": "reference-rot", "path": path, "detail": detail}
        result = {"state": "complete", "unscreened": [], "advisories": [advisory]}

        row = history.summary(result)[2]
        self.assertIn(f"` {detail} `", row)
        self.assertIn("/source.md", row)
        self.assertRegex(row, r"[(]path [0-9a-f]{10}[)]")
        self.assertLessEqual(len(row), 500)
        self.assertEqual(result["advisories"][0]["detail"], detail)

    def test_reference_rot_summary_keeps_late_targets_in_long_evidence(self):
        first = "docs/[stale-guide](missing.md)"
        last = "docs/removed-`last-reference.md"
        detail = f"names {first}, " + "docs/another-removed-reference.md, " * 20 + last
        advisory = {"kind": "reference-rot", "path": "guide.md", "detail": detail}
        result = {"state": "complete", "unscreened": [], "advisories": [advisory]}

        row = history.summary(result)[2]
        tokens = [child for token in MarkdownIt("commonmark").parse(row) for child in (token.children or ())]
        spans = [child.content for child in tokens if child.type == "code_inline"]
        self.assertEqual(len(spans), 2)
        self.assertIn(first, spans[1])
        self.assertTrue(spans[1].endswith(last), spans[1])
        self.assertIn("…", spans[1])
        self.assertFalse(any(child.type == "link_open" for child in tokens))
        self.assertLessEqual(len(row), 500)
        self.assertEqual(result["advisories"][0]["detail"], detail)

    def test_coupling_summary_keeps_partner_evidence_when_the_source_path_is_long(self):
        path = "a-deep-directory/" * 40 + "distinct_source.py"
        for count, last_partner in ((8, "tests/test_last_partner.py"), (9, "tests/test_last`_partner.py")):
            partners = [f"tests/integration/test_partner_{index}_flows.py" for index in range(count)]
            detail = f"historically coupled to {', '.join([*partners, last_partner])}, not in this screened set"
            result = {"state": "complete", "unscreened": [], "advisories": [
                {"kind": "coupling-partner", "path": path, "detail": detail}
            ]}

            with self.subTest(last_partner=last_partner):
                row = history.summary(result)[2]
                self.assertIn("distinct_source.py", row)
                self.assertIn(partners[0], row)
                self.assertIn(last_partner, row)
                self.assertLessEqual(len(row), 500)

    def test_coupling_summary_keeps_a_readable_source_path_with_long_evidence(self):
        path = "packages/review_agent/scanners/qualgen_signals/fixtures/open_request/metadata.py"
        first = "tests/test_first_partner.py"
        last = "tests/test_last_partner.py"
        detail = f"historically coupled to {first}, " + "tests/test_other_partner.py, " * 24 + last
        result = {"state": "complete", "unscreened": [], "advisories": [
            {"kind": "coupling-partner", "path": path, "detail": detail}
        ]}

        row = history.summary(result)[2]
        self.assertIn(f"` {path} `", row)
        self.assertIn(first, row)
        self.assertIn(last, row)
        self.assertIn("…", row)
        self.assertLessEqual(len(row), 500)

    def test_an_answer_in_another_format_leaves_the_screen_unavailable(self):
        head = self.snapshot()
        entry = dict(path="partner.py", could_not_screen=False, advisories=[{"kind": "coupling-partner", "detail": "PRIVATE-MARKER"}])
        good = json.loads(self.answer(head, entry))
        outputs = ["partner.py: NOTICE coupling-partner — PRIVATE-MARKER\n",  # The prose of a release before the option.
                   "", "[]", json.dumps(good | {"schema_version": "qualgen-check-v2"}),
                   json.dumps({k: v for k, v in good.items() if k != "schema_version"}),
                   json.dumps(good | {"repo_head": "PRIVATE-MARKER"}), json.dumps(good | {"files": {"partner.py": entry}}),
                   self.answer(head, entry | {"could_not_screen": "no"}), self.answer(head, entry | {"advisories": None}),
                   self.answer(head, entry | {"path": 7}), self.answer(head, entry | {"advisories": [{"kind": "", "detail": "x"}]}),
                   self.answer(head, entry | {"advisories": [{"kind": "coupling-partner"}]}), self.answer(head, "PRIVATE-MARKER"),
                   json.dumps({k: v for k, v in good.items() if k != "extensions"}), self.answer(head, entry, extensions=[]),
                   self.answer(head, entry, entry | {"advisories": []}),
                   # A member said twice, here could_not_screen true then false, is not resolved either way.
                   self.answer(head, entry | {"could_not_screen": True, "reason": "r"}).replace(
                       '"could_not_screen": true', '"could_not_screen": true, "could_not_screen": false'),
                   self.answer(head, entry).replace('"schema_version"', '"schema_version": "qualgen-check-v2", "schema_version"'),
                   # An extension nested deeper than the decoder can follow, which would otherwise end the review.
                   self.answer(head, entry, extensions={"deep": {"version": 1, "data": {"x": "PRIVATE-MARKER"}}}).replace(
                       '"x": "PRIVATE-MARKER"', '"x": ' + "[" * 100000 + "]" * 100000)]
        for output in outputs:
            with self.subTest(output=output[:60]):
                with patch.object(history, "qualgen", return_value=output), self.assertLogs(history.log, level="WARNING") as logs:
                    result = history.screen(self.repo, self.store, {"partner.py"}, head)
                # None of it is used: not the entries that would have been readable either.
                self.assertEqual(result, {"state": "unavailable", "advisories": [], "unscreened": [], "history_head": head,
                                          "reason": "unsupported-format"})
                self.assertEqual(history.summary(result), [f"Qualgen history advisories (mined commit {head[:12]})",
                    "Qualgen history unavailable for this review. The installed Qualgen does not answer in the format this reviewer reads."])
                # One warning, and neither it nor the summary repeats what Qualgen printed.
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn("PRIVATE-MARKER", logs.output[0])

    def test_a_qualgen_from_before_the_option_or_one_that_fails_leaves_the_screen_unavailable(self):
        head = self.snapshot()
        for flag in ("--json", "--literal-paths"):
            refusal = subprocess.CalledProcessError(1, "qualgen", stderr=f"qualgen: unknown flag: {flag}\nRun 'qualgen --help' for usage.\n")
            with self.subTest(flag=flag), patch.object(history, "qualgen", side_effect=refusal), \
                    self.assertLogs(history.log, level="WARNING") as logs:
                result = history.screen(self.repo, self.store, {"partner.py"}, head)
            self.assertEqual((result["state"], result["reason"], len(logs.output)), ("unavailable", "unsupported-format", 1))
        # A screen that could not be made for another reason is not put down to the format, even
        # when its message carries repository text that reads like the refusal.
        for failure in (subprocess.CalledProcessError(1, "qualgen", stderr="qualgen check: PRIVATE-MARKER"), FileNotFoundError("qualgen"),
                        subprocess.CalledProcessError(1, "qualgen", stderr='qualgen check: read "docs/unknown flag: --json.md": denied'),
                        subprocess.TimeoutExpired("qualgen", 60)):
            with self.subTest(failure=type(failure).__name__), patch.object(history, "qualgen", side_effect=failure), \
                    self.assertNoLogs(history.log, level="WARNING"):
                result = history.screen(self.repo, self.store, {"partner.py"}, head)
            self.assertEqual(result, {"state": "unavailable", "advisories": [], "unscreened": [], "history_head": head})
        self.assertEqual(history.summary(result), [f"Qualgen history advisories (mined commit {head[:12]})",
                                                   "Qualgen history unavailable for this review."])

    def test_only_an_entry_for_exactly_the_path_asked_about_counts(self):
        head = self.snapshot()
        planted = {"kind": "coupling-partner", "detail": "planted"}
        # No entry for mate.py, one for a path nobody asked about, and one for a path Qualgen had to rewrite.
        output = self.answer(head, dict(path="partner.py", could_not_screen=False, advisories=[]),
                             dict(path="other.py", could_not_screen=False, advisories=[planted]),
                             dict(path="caf\ufffd.py", could_not_screen=False, advisories=[planted]))
        with patch.object(history, "qualgen", return_value=output):
            result = history.screen(self.repo, self.store, {"partner.py", "mate.py", "caf\udce9.py"}, head)
        self.assertEqual((result["state"], result["advisories"], result["unscreened"]),
                         ("partial", [], ["caf\udce9.py", "mate.py"]))

    def test_what_cannot_be_a_path_in_a_diff_is_not_sent(self):
        head = self.snapshot()
        output = self.answer(head, dict(path="partner.py", could_not_screen=False, advisories=[]))
        with patch.object(history, "qualgen", return_value=output) as check:
            result = history.screen(self.repo, self.store, {"partner.py", "/etc/passwd", "../outside.py", "bell\x07.py"}, head)
        self.assertEqual(check.call_args.args[5:], ("--", "partner.py"))
        self.assertEqual((result["state"], result["unscreened"]), ("partial", ["../outside.py", "/etc/passwd", "bell\x07.py"]))
        with patch.object(history, "qualgen") as check:
            result = history.screen(self.repo, self.store, {"/etc/passwd"}, head)
        check.assert_not_called()
        self.assertEqual((result["state"], result["unscreened"]), ("partial", ["/etc/passwd"]))

    @unittest.skipUnless(JSON_CHECK, "needs a qualgen whose check takes --json, as the image's does")
    def test_real_check_answers_in_the_format_this_reviewer_reads(self):
        # Ties the reader to what the Qualgen in the image prints. ci/publish-image.sh runs this suite
        # in the built image, whose build refuses a Qualgen without --json, so there it cannot skip: a
        # Qualgen whose core changed fails the publish, not reviews. Elsewhere it skips without one.
        for n in (1, 2, 3):
            for name in ("alpha.py", "beta.py", "gamma.py", "opt[1].py"):
                (self.repo / name).write_text(f"value = {n}\n")
            self.git("add", "--all")
            self.git("commit", "-qm", str(n))
        (self.repo / "opt[1].py").unlink()  # --literal-paths screens a path the checkout no longer has.
        self.git("add", "--all")
        self.git("commit", "-qm", "4")
        history.refresh(self.repo, self.store)
        tracking, head = self.store / "current", history.tip(self.repo)
        raw = json.loads(history.qualgen("check", self.repo, tracking, "--json", "--literal-paths", "--", "alpha.py", "never/mined.py",
                                         timeout=60))
        self.assertEqual((raw["schema_version"], raw["repo_head"], [f["path"] for f in raw["files"]]),
                         (history.SCHEMA, head, ["alpha.py", "never/mined.py"]))
        with self.assertNoLogs(history.log, level="WARNING"):
            quiet = history.screen(self.repo, self.store, {"alpha.py", "beta.py", "gamma.py", "opt[1].py", "never/mined.py"}, head)
            advised = history.screen(self.repo, self.store, {"alpha.py", "never/mined.py"}, head)
        self.assertEqual((quiet["state"], quiet["advisories"], quiet["unscreened"]), ("partial", [], ["never/mined.py"]))
        self.assertEqual((advised["state"], advised["unscreened"]), ("partial", ["never/mined.py"]))
        self.assertEqual([(a["path"], a["kind"]) for a in advised["advisories"]], [("alpha.py", "coupling-partner")])
        self.assertIn("beta.py", advised["advisories"][0]["detail"])
