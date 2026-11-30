import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import cli, engine


def envelope(count):
    issues = [{"relevant_file": "app.py", "start_line": n, "end_line": n,
               "issue_header": f"Issue {n}", "issue_content": f"Problem on line {n}."} for n in range(1, count + 1)]
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": json.dumps({"review": {"key_issues_to_review": issues}})})


class FindingsCapTests(unittest.TestCase):
    anchors = {"app.py": set(range(1, 11))}

    def test_answer_with_seven_findings_keeps_six_and_records_the_excess(self):
        for count in (6, 7):
            with self.subTest(count=count):
                answer = engine.parse_answer(envelope(count), self.anchors)
                self.assertEqual([f["line"] for f in answer["findings"]], [1, 2, 3, 4, 5, 6])
                self.assertEqual(answer["dropped"],
                                 [{"path": "app.py", "line": 7, "reason": "over the finding limit"}] if count == 7 else [])

    def test_the_prompt_advertises_the_cap_the_parser_enforces(self):
        self.assertEqual(cli.DEFAULT_MAX_FINDINGS, engine.MAX_FINDINGS)  # The CLI's default is the engine's.
        # The default, and a configured cap: the model is asked for at most as many findings as are kept.
        for options, cap in (({}, engine.MAX_FINDINGS), ({"max_findings": 3}, 3)):
            with self.subTest(cap=cap):
                prompt = engine.pack([], [], **options)[0]
                self.assertIn(f"A concise list (0-{cap} issues)", prompt)
                other = 3 if cap == engine.MAX_FINDINGS else engine.MAX_FINDINGS
                self.assertNotIn(f"(0-{other} issues)", prompt)  # No limit left from the other row.
                self.assertEqual(prompt.count(" issues)"), 1, "the prompt states one limit")
                self.assertIn("Only include issues you are confident about.", prompt)
                answer = engine.parse_answer(envelope(cap + 1), self.anchors, **({"limit": cap} if options else {}))
                self.assertEqual(len(answer["findings"]), cap)
                self.assertEqual([row["reason"] for row in answer["dropped"]], ["over the finding limit"])


class CacheKeyTests(unittest.TestCase):
    def test_deep_cache_depends_on_the_set_of_first_pass_findings(self):
        one = ("app.py", 1, 1, "First", "First details.")
        two = ("app.py", 2, 2, "Second", "Second details.")
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "invoke", return_value={"findings": []}) as call:
            args = ("deep prompt", None, {}, Path(tmp), "same source")
            self.assertFalse(engine.review(*args, first_pass_keys=(one, two))[1])
            self.assertTrue(engine.review(*args, first_pass_keys=(two, one))[1])
            self.assertFalse(engine.review(*args, first_pass_keys=(one,))[1])
            self.assertEqual(call.call_count, 2)

    def test_a_cached_answer_from_the_previous_parser_is_reviewed_again(self):
        old_answer = {"findings": [{"path": "app.py", "line": 1, "end_line": 1,
                                    "title": "Old finding", "message": "Old details."}], "cursor_usage": None}
        invalid = {"findings": [], "dropped": [{"path": "app.py", "line": 1, "reason": "malformed finding"}],
                   "cursor_usage": None}
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "provider", return_value="cursor"), \
                patch.object(engine, "invoke", side_effect=[old_answer, invalid]) as model:
            args = ("same prompt", None, {"app.py": {1}}, Path(tmp), "same source")
            with patch.object(engine, "VERSION", "1"):
                self.assertEqual(engine.review(*args), (old_answer, False))
            self.assertEqual(engine.review(*args), (invalid, False))
            self.assertEqual(model.call_count, 2)

    def test_an_answer_cached_under_another_cap_is_not_reused(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False), \
                patch.object(engine, "provider", return_value="cursor"), \
                patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}) as call:
            os.environ.pop("REVIEW_CURSOR_TEAM_ID", None)
            cache = Path(tmp)
            old = engine.pack([], [], max_findings=3)[0]
            new = engine.pack([], [])[0]
            self.assertEqual(engine.review(old, None, {}, cache, "src", limit=3)[1], False)
            self.assertEqual(engine.review(old, None, {}, cache, "src", limit=3)[1], True)
            self.assertEqual(engine.review(new, None, {}, cache, "src")[1], False)
            self.assertEqual(engine.review(new, None, {}, cache, "src")[1], True)
            self.assertEqual(call.call_count, 2)
            self.assertEqual(len(list(cache.glob("*.json"))), 2)


class RegularCommentSizeTests(unittest.TestCase):
    def report(self, findings, scanner_rows=40):
        rows = [{"path": "scripts/deploy.sh", "line": n, "rule": "SC2086",
                 "message": "Double quote to prevent globbing and word splitting."} for n in range(1, scanner_rows + 1)]
        return {"provider": "cursor", "state": "reviewed", "tier": "regular", "findings": findings,
                "checks": [{"tool": "shellcheck", "state": "complete", "findings": rows}], "omitted": ["vendor/blob.bin"],
                "degraded": []}

    def post(self, report):
        with patch.object(cli, "post_comment") as post:
            cli.publish("org/repo#1", "a" * 40, report)
        return post.call_args.args[3]

    @staticmethod
    def finding(n, message):
        return dict(path="src/app.py", line=n, end_line=n, title=f"Finding {n}", message=message)

    def test_prepared_review_from_before_the_setting_keeps_its_original_cap(self):
        report = self.report([self.finding(n, "A finding") for n in range(1, 11)], scanner_rows=0)
        report.update(tier="max", delivered="max", context=[], passes=[], omitted_findings=2,
                      verification={"state": "not-needed"}, max_input_tokens=60000, base_input_tokens=6000,
                      estimated_input_tokens=2000)
        self.assertIn("2 findings omitted by the 10-finding tier limit.", self.post(report))

    def test_realistic_six_findings_post_unchanged(self):
        findings = [self.finding(n, "x" * 600) for n in range(1, 7)]
        comment = self.post(self.report(findings))
        self.assertLess(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
        self.assertNotIn("shortened", comment)
        self.assertEqual(comment.count("x" * 600), 6)

    def test_six_long_findings_are_shortened_and_every_other_row_kept(self):
        # Three of these posted in full under the old cap; six would exceed the 16 KiB forge limit.
        long_message = "y" * 2600
        findings = [self.finding(1, "short and whole"), *(self.finding(n, long_message) for n in range(2, 7))]
        report = self.report(findings)
        three = self.report(findings[:3])
        self.assertNotIn("shortened", self.post(three))
        comment = self.post(report)
        self.assertLessEqual(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
        self.assertIn("Some findings were shortened to fit the forge comment.", comment)
        self.assertIn("` short and whole `\n", comment)
        lines = [line for line in comment.splitlines() if line.startswith("- ` src/app.py `")]
        self.assertEqual(len(lines), 6)
        for line in lines[1:]:
            self.assertTrue(line.endswith(" (shortened)"))
            self.assertGreaterEqual(line.count("y"), 140)
        # Scanner and coverage rows stay whole and nothing is counted as omitted.
        self.assertEqual(comment.count("SC2086"), 40)
        self.assertIn("- Outside review coverage: ` vendor/blob.bin `", comment)
        self.assertNotIn("omitted from this comment", comment)
        self.assertEqual(report["findings"][1]["message"], long_message)

    def test_shortened_findings_use_the_space_they_are_given(self):
        findings = [self.finding(n, "多" * 1700) for n in range(1, 7)]
        comment = self.post(self.report(findings, scanner_rows=0))
        size = len(comment.encode("utf-8"))
        self.assertLessEqual(size, cli.FORGE_COMMENT_BYTES)
        self.assertGreater(size, cli.FORGE_COMMENT_BYTES - 6 * 8)

    def test_shortening_reserves_space_for_a_finding_with_a_long_path(self):
        long_path = "p" * 1050 + ".py"
        findings = [dict(self.finding(1, "short and whole"), path=long_path),
                    self.finding(2, "y" * 3000)]
        comment = self.post(self.report(findings, scanner_rows=141))

        self.assertLessEqual(cli.size_of(comment), cli.FORGE_COMMENT_BYTES)
        self.assertIn("Some findings were shortened to fit the forge comment.", comment)
        self.assertIn(f"` {long_path} `:1", comment)
        self.assertIn("` short and whole `\n", comment)
        self.assertEqual(comment.count("SC2086"), 141)

    def test_falls_back_to_compact_rows_when_the_other_rows_leave_too_little_room(self):
        findings = [self.finding(n, "z" * 2000) for n in range(1, 7)]
        comment = self.post(self.report(findings, scanner_rows=300))
        self.assertLessEqual(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
        self.assertIn("Some review details were shortened to fit the forge comment.", comment)
        for n in range(1, 7):
            self.assertIn(f"Finding {n} ", comment)
        self.assertIn("check and history rows omitted from this comment", comment)

    def test_verification_rows_leave_existing_evidence_and_comment_fit_intact(self):
        finding = dict(self.finding(1, "A finding"), verification_status="confirmed")
        report = self.report([finding], scanner_rows=40)
        report.update(tier="max", delivered="max", context=[], passes=[],
                      verification={"state": "filtered", "before": 1, "after": 1},
                      max_input_tokens=60000, base_input_tokens=6000, estimated_input_tokens=2000)
        summary = {"line": 1, "quote": "example()", "trigger": "X" * 80, "consequence": "Y" * 80}
        decorated = dict(report, findings=[dict(finding, verification_summary=summary)])
        complete = self.post(report)
        self.assertIn("Verification details", self.post(decorated))
        with patch.object(cli, "FORGE_COMMENT_BYTES", len(complete.encode("utf-8"))):
            self.assertEqual(self.post(decorated), complete)
        with patch.object(cli, "FORGE_COMMENT_BYTES", 1024):
            expected = self.post(report)
            actual = self.post(decorated)
        self.assertIn("check and history rows omitted from this comment", expected)
        self.assertGreater(expected.count("SC2086"), 0)
        self.assertEqual(actual.count("SC2086"), expected.count("SC2086"))

    def test_verification_rows_identify_findings_with_the_same_long_path_prefix(self):
        prefix = "src/" + "directory/" * 11
        original = dict(self.finding(1, "A finding"), verification_status="confirmed")
        findings = [dict(original, path=prefix + path, verification_summary={
            "line": 1, "quote": "example()", "trigger": trigger, "consequence": "Calls example"
        }) for path, trigger in (("first.py", "First condition"), ("second.py", "Second condition"))]
        report = self.report(findings, scanner_rows=0)
        report.update(tier="max", delivered="max", context=[], passes=[],
                      verification={"state": "filtered", "before": 2, "after": 2},
                      max_input_tokens=60000, base_input_tokens=6000, estimated_input_tokens=2000)
        comment = self.post(report)
        self.assertIn(f"` {prefix}first.py `:1", comment)
        self.assertIn(f"` {prefix}second.py `:1", comment)
        self.assertIn("Verification details for finding 1 (head line 1). Trigger ` First condition `.", comment)
        self.assertIn("Verification details for finding 2 (head line 1). Trigger ` Second condition `.", comment)


class UpperBoundCommentTests(unittest.TestCase):
    def test_comment_posts_at_the_largest_cap_with_worst_case_text_in_every_tier(self):
        wide = "\U0001F600"  # Four UTF-8 bytes per character.
        cap = cli.MAX_FINDINGS_LIMIT
        self.assertEqual(cap, 12)
        findings = [dict(path=wide * 300 + f"/{n}.py", line=99999, end_line=99999, title=wide * 2000,
                         message=wide * 2000, severity="critical") for n in range(cap)]
        summary = {"line": 99999, "quote": "example()", "trigger": wide * 80, "consequence": wide * 80}
        verified = [dict(row, verification_status="confirmed", verification_summary=summary) for row in findings]
        for tier in cli.TIERS:
            with self.subTest(tier=tier):
                tier_findings = findings if tier == "regular" else verified
                report = {"provider": "cursor", "state": "degraded", "tier": tier, "findings": tier_findings,
                          "checks": [], "omitted": [wide * 300] * 5, "degraded": [wide * 300] * 60,
                          "full_input_tokens": 999999, "max_input_tokens": 60000, "prompt_limit": 105000,
                          "base_input_tokens": 6000, "estimated_input_tokens": 59999, "max_findings": cap,
                          "delivered": None if tier == "regular" else "regular",
                          "context": [{"name": name, "state": "dropped"} for name in
                                      ("change description", "base changes", "surrounding code", "call sites",
                                       "whole changed files", "call sites in context", "existing tests",
                                       "earlier comments")],
                          "passes": [{"name": "review", "state": "failed"}, {"name": "deep", "state": "failed"}],
                          "verification": {"state": "filtered", "before": 24, "after": cap}, "omitted_findings": 12,
                          "severity_counts": dict(critical=cap, high=0, medium=0, low=0, unknown=0)}
                with patch.object(cli, "post_comment") as post:
                    cli.publish("org/repo#1", "a" * 40, report)
                comment = post.call_args.args[3]
                self.assertLessEqual(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
                self.assertEqual(comment.count(" — "), cap)
                self.assertEqual(comment.count("[Critical] "), cap)
                self.assertIn("Model severity counts: 12 critical", comment)
                report.update(explain_dropped=True, dropped=[dict(path=wide * 300, line=99999, end_line=100000,
                    reason="quoted code does not match the cited lines", diff_markers=True)] * 5)
                with patch.object(cli, "post_comment") as post:
                    cli.publish("org/repo#1", "a" * 40, report)
                comment = post.call_args.args[3]
                self.assertLessEqual(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
                self.assertIn("Removing copied diff markers", comment)


if __name__ == "__main__":
    unittest.main()
