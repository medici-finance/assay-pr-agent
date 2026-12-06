import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import cli, comment, engine, forge_status, inline, more_findings, publication, security, source
from cursor_pr.config import project_from
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402


def envelope(count):
    issues = [{"relevant_file": "app.py", "start_line": n, "end_line": n,
               "issue_header": f"Issue {n}", "issue_content": f"Problem on line {n}."} for n in range(1, count + 1)]
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": json.dumps({"review": {"key_issues_to_review": issues}})})


class FindingsCapTests(unittest.TestCase):
    # Every line a finding of one more than the default cap cites.
    anchors = {"app.py": set(range(1, engine.MAX_FINDINGS + 2))}

    def test_an_answer_past_the_cap_keeps_every_finding_up_to_the_safety_limit(self):
        # The default cap and one past it: with a cap of twelve, six and seven would not be past it.
        for count in (engine.MAX_FINDINGS, engine.MAX_FINDINGS + 1):
            with self.subTest(count=count):
                answer = engine.parse_answer(envelope(count), self.anchors)
                self.assertEqual([f["line"] for f in answer["findings"]], list(range(1, count + 1)))
                self.assertEqual(answer["dropped"], [])
        limit = engine.FINDINGS_SAFETY_LIMIT
        anchors = {"app.py": set(range(1, limit + 2))}
        answer = engine.parse_answer(envelope(limit + 1), anchors)
        self.assertEqual(len(answer["findings"]), limit)
        self.assertEqual(answer["dropped"], [{"path": "app.py", "line": limit + 1, "reason": "over the finding limit"}])

    def test_the_prompt_advertises_the_cap_the_parser_enforces(self):
        # The CLI's default for the default tier is the engine's; mid and max have their own (#314).
        self.assertEqual(cli.DEFAULT_MAX_FINDINGS["regular"], engine.MAX_FINDINGS)
        # The default, and a configured cap: the model is asked for at most as many findings as are kept.
        for options, cap in (({}, engine.MAX_FINDINGS), ({"max_findings": 3}, 3)):
            with self.subTest(cap=cap):
                prompt = engine.pack([], [], **options)[0]
                self.assertIn(f"A concise list (0-{cap} issues)", prompt)
                other = 3 if cap == engine.MAX_FINDINGS else engine.MAX_FINDINGS
                self.assertNotIn(f"(0-{other} issues)", prompt)  # No limit left from the other row.
                self.assertEqual(prompt.count(" issues)"), 1, "the prompt states one limit")
                self.assertIn("Only include issues you are confident about.", prompt)
                # The cap is a request: a finding past it is kept for the summary to show.
                answer = engine.parse_answer(envelope(cap + 1), self.anchors, **({"limit": cap} if options else {}))
                self.assertEqual(len(answer["findings"]), cap + 1)
                self.assertEqual(answer["dropped"], [])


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

    def test_an_answer_cached_by_the_parser_that_dropped_findings_past_the_cap_is_reviewed_again(self):
        for module, old in ((engine, "2"), (security, "security-1")):
            with self.subTest(module=module.__name__):
                self.assertNotEqual(module.VERSION, old)
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "provider", return_value="cursor"), \
                patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}) as model:
            args = ("same prompt", None, {}, Path(tmp), "same source")
            with patch.object(engine, "VERSION", "2"):
                engine.review(*args)
            engine.review(*args)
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
        with seams.seam("post_comment", publication) as post:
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
        with seams.seam("FORGE_COMMENT_BYTES", comment, publication, new=len(complete.encode("utf-8"))):
            self.assertEqual(self.post(decorated), complete)
        with seams.seam("FORGE_COMMENT_BYTES", comment, publication, new=1024):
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
    def test_overflowing_comment_keeps_model_rows_and_summarizes_policy_details(self):
        wide = "\U0001F600"  # Four UTF-8 bytes per character, including in paths.
        directory = "/".join([wide * 40] * 3)
        findings = [dict(path=f"{directory}/example.py", line=n, end_line=n, title=wide * 80,
                         message=wide * 200, severity="low") for n in range(1, 13)]
        policy = [dict(path=f"{n}/{directory}/AGENTS.md", line=1, title="Review policy file changed",
                       message="This change adds or edits lines in it.", severity="medium" if n != 7 else "high")
                  for n in range(1, 8)]
        report = dict(provider="cursor", state="reviewed", tier="regular", findings=findings,
                      max_findings=12, checks=[], omitted=[], policy_findings=policy,
                      max_input_tokens=6000, estimated_input_tokens=4200, model_invocations=1)
        report["receipt"] = cli.receipt.build(report)
        original = json.dumps(report)
        with seams.seam("post_comment", publication) as post:
            cli.publish("org/repo#1", "a" * 40, report)
        self.assertEqual(json.dumps(report), original)
        comment = post.call_args.args[3]
        self.assertLessEqual(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
        self.assertEqual(comment.count("[Low] "), 12)
        self.assertIn("Review policy findings: 7", comment)
        self.assertIn("1 high, 6 medium", comment)
        self.assertRegex(comment, r"[1-7] review policy finding details omitted from this comment\.")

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
                with seams.seam("post_comment", publication) as post:
                    cli.publish("org/repo#1", "a" * 40, report)
                comment = post.call_args.args[3]
                self.assertLessEqual(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
                self.assertEqual(comment.count(" — "), cap)
                self.assertEqual(comment.count("[Critical] "), cap)
                self.assertIn("Model severity counts: 12 critical", comment)
                report.update(explain_dropped=True, dropped=[dict(path=wide * 300, line=99999, end_line=100000,
                    reason="quoted code does not match the cited lines", diff_markers=True)] * 5)
                with seams.seam("post_comment", publication) as post:
                    cli.publish("org/repo#1", "a" * 40, report)
                comment = post.call_args.args[3]
                self.assertLessEqual(len(comment.encode("utf-8")), cli.FORGE_COMMENT_BYTES)
                self.assertIn("Removing copied diff markers", comment)


class MoreFindingsTests(unittest.TestCase):
    head = "a" * 40

    @staticmethod
    def finding(n, message="A finding.", **extra):
        return dict(path="src/app.py", line=n, end_line=n, title=f"Finding {n}", message=message, severity="medium",
                    **extra)

    def report(self, listed, more, message="A finding."):
        findings = [self.finding(n, message) for n in range(1, listed + 1)]
        findings += [self.finding(n, message, beyond_cap=True) for n in range(listed + 1, listed + more + 1)]
        return {"provider": "cursor", "state": "reviewed", "tier": "regular", "findings": findings, "checks": [],
                "omitted": [], "degraded": [], "max_findings": listed,
                "severity_counts": dict(critical=0, high=0, medium=listed + more, low=0, unknown=0)}

    def posts(self, report):
        with seams.seam("post_comment", publication) as post:
            cli.publish("org/repo#1", self.head, report)
        return [call.args[3] for call in post.call_args_list]

    def test_findings_past_the_cap_are_listed_in_the_summary(self):
        report = self.report(6, 3)
        bodies = self.posts(report)
        self.assertEqual(len(bodies), 1)
        body = bodies[0]
        self.assertIn("<details><summary>More findings: 3 past the 6-finding cap</summary>", body)
        for n in range(1, 10):
            self.assertEqual(body.count(f"` Finding {n} `"), 1)
        # The first six keep their place ahead of the section.
        self.assertLess(body.index("` Finding 6 `"), body.index("<details><summary>More findings"))
        self.assertLess(body.index("<details><summary>More findings"), body.index("` Finding 7 `"))
        self.assertNotIn("follow-up comments below", body)
        self.assertIn("Model severity counts: 0 critical, 0 high, 9 medium", body)

    def test_a_finding_past_the_cap_has_no_verification_row_in_the_summary(self):
        # The section is the one place a finding past the cap appears in the summary: a verification row
        # quoting text the forge helper refuses would otherwise stay when the section is left out.
        report = self.report(2, 2)
        summary = {"line": 1, "quote": "x", "trigger": "When called", "consequence": "It fails"}
        for row in (report["findings"][0], report["findings"][3]):
            row.update(verification_status="confirmed", verification_summary=summary)
        report["findings"][3]["verification_summary"] = dict(summary, trigger="It uses ghp_token123")
        body = self.posts(report)[0]
        self.assertIn("Verification details for finding 1 (head line 1).", body)
        self.assertNotIn("past the cap (head line", body)
        self.assertNotIn("ghp_token123", body)

    def test_findings_past_the_cap_leave_room_to_the_sections_that_have_no_follow_up(self):
        report = self.report(6, 40, message="m" * 900)
        report["pre_existing_model_advisories"] = {"state": "complete", "cap": 1, "omitted": {}, "items": [
            {"path": "src/old.py", "title": "Old defect", "message": "It predates the change.", "severity": "low",
             "base": {"line": 3}, "head": {"line": 4}}]}
        summary, *follow = self.posts(report)
        self.assertIn("` Old defect ` at base line 3 and head line 4.", summary)
        self.assertLess(summary.index("Old defect"), summary.index("<details><summary>More findings"))
        joined = "".join([summary, *follow])
        for n in range(7, 47):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_findings_that_overflow_the_comment_continue_in_follow_ups(self):
        report = self.report(6, 40, message="m" * 900)
        bodies = self.posts(report)
        self.assertGreater(len(bodies), 2)
        for body in bodies:
            self.assertLessEqual(cli.size_of(body), cli.FORGE_COMMENT_BYTES)
        # Every finding is shown exactly once, whole, across the summary and its follow-ups.
        joined = "".join(bodies)
        for n in range(1, 47):
            self.assertEqual(joined.count(f"` Finding {n} `. ` {'m' * 900} `"), 1, n)
        summary, *follow = bodies
        shown = sum(f"` Finding {n} `" in summary for n in range(7, 47))
        self.assertGreater(shown, 0)
        self.assertIn(f"{40 - shown} more findings in the follow-up comments below (at most 5; ", summary)
        self.assertTrue(follow[0].startswith(f"Cursor review of {self.head}, continued (1 of {len(follow)})\n"
                                             f"More findings {1 + shown} to "))
        self.assertIn("of the 40 past the 6-finding cap, continued from the summary.", follow[0])
        self.assertTrue(follow[-1].startswith(f"Cursor review of {self.head}, continued ({len(follow)} of {len(follow)})"))
        self.assertIn(" to 40 of the 40 past", follow[-1])

    def test_follow_ups_past_their_limit_say_how_many_findings_were_not_posted(self):
        report = self.report(6, 40, message="m" * 900)
        with patch.object(more_findings, "MAX_FOLLOW_UPS", 1):
            summary, follow = self.posts(report)
        posted = sum(f"` Finding {n} `" in summary + follow for n in range(1, 47))
        self.assertIn(f"{46 - posted} more findings not posted: past the limit of 1 follow-up comments.", follow)

    def test_a_replay_posts_the_follow_ups_an_interruption_left_out_and_nothing_twice(self):
        report = self.report(6, 40, message="m" * 900)
        sent, interrupted = [], []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                if len(sent) == 2 and not interrupted:
                    interrupted.append(publication["Body"])  # The second follow-up fails once.
                    raise source.ReviewError("interrupted")
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                        checkout=tmp))
            # The summary is public: a follow-up that fails is recorded, not a failed publication.
            cli.publish("acme/app#1", self.head, report, project=project, state=Path(tmp))
            self.assertEqual({key: report["follow_ups"][key] for key in ("state", "posted")},
                             {"state": "failed", "posted": 1})
            cli.publish("acme/app#1", self.head, report, project=project, state=Path(tmp))
            self.assertEqual(report["follow_ups"]["state"], "posted-or-already-present")
            first = len(sent)
            cli.publish("acme/app#1", self.head, report, project=project, state=Path(tmp))
        self.assertEqual(len(sent), first)
        self.assertEqual(len(set(sent)), len(sent))
        joined = "".join(sent)
        for n in range(1, 47):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_a_retry_after_an_upgrade_continues_from_the_rows_the_posted_summary_holds(self):
        report = self.report(6, 80, message="m" * 200)
        report.update(agent_version="0.1.0", models=["m"], max_input_tokens=40000, estimated_input_tokens=100,
                      model_invocations=1, coverage={})
        report["receipt"] = cli.receipt.build(report)
        attribution = cli.receipt.attribution

        def longer(value=None, lead="Review by"):
            # An earlier build whose attribution line was longer: its summary held fewer rows past the cap.
            return attribution(value, lead) + (" " + "v" * 1500 if isinstance(value, dict) else "")

        with patch.object(cli.receipt, "attribution", longer):
            earlier = self.posts(report)[0]
        held = [sum(f"` Finding {n} `" in body for n in range(7, 87)) for body in (earlier, self.posts(report)[0])]
        self.assertLess(*held)
        sent, interrupted = [], []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                if len(sent) == 1 and not interrupted:
                    interrupted.append(True)  # The first follow-up fails once: only the summary is up.
                    raise source.ReviewError("interrupted")
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                        checkout=tmp))
            with patch.object(cli.receipt, "attribution", longer):
                cli.publish("acme/app#1", self.head, report, project=project, state=Path(tmp))
            self.assertEqual(sent, [earlier])
            cli.publish("acme/app#1", self.head, report, project=project, state=Path(tmp))
        self.assertGreater(len(sent), 1)
        joined = "".join(sent)
        for n in range(7, 87):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def receipted(self, report):
        report.update(agent_version="0.1.0", models=["m"], max_input_tokens=40000, estimated_input_tokens=100,
                      model_invocations=1, coverage={})
        report["receipt"] = cli.receipt.build(report)
        return report

    def test_a_retry_that_screens_more_rows_never_posts_a_finding_twice(self):
        # Run 1 clears the first group and gets no answer on the second; run 2 clears them all and rebuilds the
        # follow-ups, whose bodies then differ from run 1's: each finding still appears once.
        report = self.receipted(self.report(6, 40, message="m" * 900))
        sent, answer = [], {"run": 1, "asks": 0}

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication":
                answer["asks"] += 1
                if answer["run"] == 1 and answer["asks"] > 1:
                    raise subprocess.TimeoutExpired("pr-agent-forge", 15)
            elif not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            first = len(sent)
            self.assertGreater(first, 1)
            answer["run"] = 2
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
        self.assertGreater(len(sent), first)
        self.assertEqual(sum(body.startswith(f"Cursor review of {self.head}\n") for body in sent), 1)
        joined = "".join(sent)
        for n in range(7, 47):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_quoted_markup_in_a_finding_past_the_cap_never_reposts_the_summary_rows(self):
        report = self.receipted(self.report(6, 3))
        report["findings"][6]["message"] = "It renders </details> from user input."
        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
        self.assertEqual(len(sent), 1, "everything fits the summary: the retry posts nothing")
        for n in range(7, 10):
            self.assertEqual(sent[0].count(f"` Finding {n} `"), 1, n)

    def test_the_publication_records_hold_finding_identities_not_bodies(self):
        report = self.receipted(self.report(6, 40, message="m" * 900))

        def forge(verb, project, *, publication, **_):
            return None

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            publications = Path(tmp) / "publications"
            publications.mkdir()
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp))
            self.assertEqual(list(publications.glob("*.body")), [])
            recorded = list(publications.glob("*.shown"))
            self.assertEqual(len(recorded), 1)
            self.assertLess(recorded[0].stat().st_size, 4096)

    def test_a_retry_never_takes_a_summary_past_its_limit_of_follow_ups(self):
        report = self.receipted(self.report(6, 80, message="m" * 900))
        sent, failing = [], [False]

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                if failing[0]:
                    failing[0] = False
                    raise source.ReviewError("interrupted")
                sent.append(publication["Body"])

        with patch.object(more_findings, "MAX_FOLLOW_UPS", 2), tempfile.TemporaryDirectory() as tmp, \
                patch.object(source, "run_forge", side_effect=forge):
            # Run 1 posts the summary and both follow-ups; the second counts the findings past the limit.
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            self.assertEqual(len(sent), 3)
            self.assertIn("not posted: past the limit of 2 follow-up comments", sent[-1])
            # A retry posts none of the findings held back past the limit.
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            self.assertEqual(len(sent), 3)
        sent.clear()
        with patch.object(more_findings, "MAX_FOLLOW_UPS", 2), tempfile.TemporaryDirectory() as tmp, \
                patch.object(source, "run_forge", side_effect=forge):
            # Run 1 posts the summary and one follow-up, then fails; a retry may post only one more.
            calls = [0]
            original = forge

            def failing_second(verb, project, *, publication, **options):
                if verb == "comment" and not publication["AlreadyPosted"]:
                    calls[0] += 1
                    if calls[0] == 3:
                        raise source.ReviewError("interrupted")
                return original(verb, project, publication=publication, **options)

            with patch.object(source, "run_forge", side_effect=failing_second):
                cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp),
                            state=Path(tmp))
                cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp),
                            state=Path(tmp))
                cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp),
                            state=Path(tmp))
        self.assertEqual(len(sent), 3, "the summary and two follow-ups in all")

    def test_security_findings_apart_only_by_rule_or_side_have_their_own_identity(self):
        finding = {"path": "app.py", "line": 1, "end_line": 1, "title": "T", "message": "M", "rule": "R1"}
        self.assertNotEqual(cli.finding_id(finding), cli.finding_id(dict(finding, rule="R2")))
        self.assertNotEqual(cli.finding_id(finding), cli.finding_id(dict(finding, side="base")))

    def test_a_follow_up_is_credited_with_the_findings_it_carried_not_with_rows_that_read_alike(self):
        # Two findings apart only by their end line render the same row; one per follow-up, the second fails.
        items = [("first", "- ` a.py `:1 — ` Same `. ` Same. `"), ("second", "- ` a.py `:1 — ` Same `. ` Same. `")]
        posts = []

        def post(project, number, head, body, state, **options):
            posts.append(body)
            if len(posts) == 2:
                raise source.ReviewError("interrupted")

        with tempfile.TemporaryDirectory() as tmp, seams.seam("post_comment", publication, side_effect=post), \
                patch.object(more_findings, "COMMENT_BYTES", more_findings.FOLLOW_UP_RESERVE + 40):
            record = Path(tmp) / "summary.followed"
            cli.post_follow_ups(None, 1, self.head, Path(tmp), "Review", set(), items, 6, record=record)
            self.assertEqual(cli.followed(record), ({"first"}, 1))
            cli.post_follow_ups(None, 1, self.head, Path(tmp), "Review", set(), items, 6, record=record)
            self.assertEqual(cli.followed(record), ({"first", "second"}, 2))
        self.assertEqual(len(posts), 3)

    def test_a_summary_the_released_build_posted_keeps_its_rows_after_the_upgrade(self):
        # The released build kept the summary's whole body instead of a record. A replay after the upgrade reads
        # it once for the rows its section shows, records them, removes the body, and posts none of them again.
        report = self.receipted(self.report(6, 3, message="It renders </details> from user input."))
        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            publications = Path(tmp) / "publications"
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            (summary,) = sent
            (record,) = publications.glob("*.shown")
            record.unlink()
            legacy = record.with_suffix(".body")
            legacy.write_text(summary)
            # The migrating replay gets no answer from the helper: its own screening clears none of the rows.
            with seams.seam("check_publication", publication, side_effect=subprocess.TimeoutExpired("forge", 15)):
                cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp),
                            state=Path(tmp))
            self.assertEqual(sent, [summary])
            self.assertFalse(legacy.exists())
            self.assertEqual(len(json.loads(record.read_text())), 3)
            # A later replay that clears them all still posts none of the rows the summary shows.
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            self.assertEqual(sent, [summary])

    def test_findings_a_retry_cannot_post_past_the_follow_up_limit_are_counted(self):
        report = self.receipted(self.report(6, 80, message="m" * 900))
        answers = {"run": 1}

        def forge(verb, project, *, publication, **_):
            # Run 1 gets no answer past the first group, so it posts fewer rows; run 2 clears the rest.
            if verb == "check-publication" and answers["run"] == 1 and "Finding 40 " in publication["Body"]:
                raise subprocess.TimeoutExpired("pr-agent-forge", 15)

        with patch.object(more_findings, "MAX_FOLLOW_UPS", 1), tempfile.TemporaryDirectory() as tmp, \
                patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            answers["run"] = 2
            retry = copy.deepcopy(report)
            cli.publish("acme/app#1", self.head, retry, project=self.project(tmp), state=Path(tmp))
        self.assertEqual(retry["follow_ups"]["state"], "limit-reached")
        self.assertGreater(retry["follow_ups"]["not_posted"], 0)
        check = forge_status.github(dict(retry, head=self.head), "https://example.org", "reviewed", "Detail.",
                                    self.head)
        self.assertIn(f"{retry['follow_ups']['not_posted']} of them were not posted in any comment",
                      check["output"]["summary"])

    def test_the_migration_counts_each_line_once_for_findings_whose_rows_read_alike(self):
        body = "\n".join(["Summary", "", "<details><summary>More findings: 2 past the 6-finding cap</summary>", "",
                          "- same row", "1 more finding in the follow-up comments below.", "", "</details>"])
        self.assertEqual(cli.legacy_section_ids(body, [("a", "- same row"), ("b", "- same row")]), {"a"})

    def test_a_follow_up_posted_but_not_recorded_is_not_posted_again_under_another_number(self):
        report = self.receipted(self.report(6, 40, message="m" * 900))
        sent, remember, calls = [], cli.remember_followed, []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        def stops_after_the_second_post(record, ids, key):
            calls.append(key)
            if len(calls) != 2:  # The run stops between posting follow-up 2 and recording it.
                remember(record, ids, key)

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with seams.seam("remember_followed", publication, side_effect=stops_after_the_second_post):
                cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp),
                            state=Path(tmp))
            first = len(sent)
            self.assertGreater(first, 2)
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
        self.assertEqual(len(sent), first, "the retry renumbers follow-up 2 but carries the same findings")
        joined = "".join(sent)
        for n in range(7, 47):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_a_follow_up_the_released_build_posted_is_recognised_by_its_body(self):
        # The released build keyed a follow-up's receipt by its body and kept no record of it.
        report = self.receipted(self.report(6, 40, message="m" * 900))
        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            publications = Path(tmp) / "publications"
            # As the released build left it: follow-up receipts keyed by body, and no follow-up record.
            (summary_record,) = publications.glob("*.shown")
            for marker in publications.glob("*.posted"):
                if marker.stem != summary_record.stem:
                    marker.unlink()
            for record in publications.glob("*.followed"):
                record.unlink()
            project = self.project(tmp)
            for body in sent[1:]:
                key = source.publication_keys(project, 1, self.head, body)[0]
                (publications / (key + ".posted")).write_text("posted\n")
            first = len(sent)
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=project, state=Path(tmp))
        self.assertEqual(len(sent), first)

    def test_a_last_follow_up_that_now_counts_findings_not_posted_is_not_taken_for_one_that_counted_none(self):
        # Run 1 posted follow-ups 1 and 2 (the last, counting none) and stopped before recording the second. The
        # retry clears more findings, so its last follow-up also counts some as not posted: it must be posted.
        items = [(f"f{n}", f"- ` a.py `:{n} — ` F{n} `. ` M. `") for n in range(1, 4)]
        posts = []

        def post(project, number, head, body, state, **options):
            posts.append(options.get("dedupe_body"))

        with tempfile.TemporaryDirectory() as tmp, seams.seam("post_comment", publication, side_effect=post), \
                patch.object(more_findings, "COMMENT_BYTES", more_findings.FOLLOW_UP_RESERVE + 40), \
                patch.object(more_findings, "MAX_FOLLOW_UPS", 2):
            record = Path(tmp) / "summary.followed"
            remember = cli.remember_followed
            with seams.seam("remember_followed", publication,
                              side_effect=lambda r, ids, key: None if len(posts) == 2 else remember(r, ids, key)):
                cli.post_follow_ups(None, 1, self.head, Path(tmp), "Review", set(), items[:2], 6, record=record)
            cli.post_follow_ups(None, 1, self.head, Path(tmp), "Review", set(), items, 6, record=record)
        self.assertEqual(len(posts), 3)
        self.assertNotEqual(posts[1], posts[2], "the retry's last follow-up settles more, so it has its own key")

    def test_a_follow_up_two_runs_post_counts_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "summary.followed"
            key = cli.follow_up_key("Review", [("a", "row a"), ("b", "row b")])
            cli.remember_followed(record, ["a", "b"], key)
            cli.remember_followed(record, ["a", "b"], key)
            self.assertEqual(cli.followed(record), ({"a", "b"}, 1))

    def project(self, tmp):
        return project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7], checkout=tmp))

    def test_a_finding_past_the_cap_the_helper_refuses_is_left_out_everywhere_and_counted(self):
        report = dict(self.report(6, 3), head=self.head)
        report["findings"][7]["message"] = "It hard-codes ghp_token123."
        sent, asked = [], []

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication":
                asked.append(publication["Body"])
            if "ghp_" in publication["Body"]:
                raise source.ReviewError("refused: credential")  # A rule only the helper applies.
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp))
        self.assertEqual(len(sent), 1)
        summary = sent[0]
        self.assertNotIn("ghp_", summary)
        self.assertIn("1 more finding past the cap left out: they could not be cleared for publication.", summary)
        for n in (7, 9):
            self.assertEqual(summary.count(f"` Finding {n} `"), 1, n)
        # Asked once together, then in halves (all; [7]; [8, 9]; [8]; [9]): never once per publication point.
        self.assertEqual(len(asked), 5)
        self.assertTrue(report["findings"][7]["refused"])
        self.assertNotIn("ghp_", json.dumps(forge_status.github(report, "https://example.org", "reviewed", "Detail.",
                                                                self.head)))

    def test_rows_too_many_for_one_ask_are_screened_in_groups_and_none_is_lost(self):
        # Forty rows of 900 bytes are more than the helper takes in one body: no group may be refused for its size.
        report = self.report(6, 40, message="m" * 900)
        sent = []

        def forge(verb, project, *, publication, **_):
            if len(publication["Body"].encode("utf-8")) > 16 * 1024:
                raise source.ReviewError("refused: body too large")
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp))
        self.assertFalse(any(row.get("refused") for row in report["findings"]))
        joined = "".join(sent)
        for n in range(7, 47):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_an_automatic_review_rechecks_eligibility_after_screening_and_before_its_summary(self):
        report = self.report(6, 3)
        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "comment":
                sent.append(publication["Body"])

        def before_post():
            raise source.AutomaticIneligible("automatic review was turned off while the rows were screened")

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge), \
                self.assertRaises(source.AutomaticIneligible):
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp),
                        before_post=before_post)
        self.assertEqual(sent, [])

    def test_a_finding_past_the_cap_that_reads_like_a_capped_one_is_still_posted(self):
        report = self.report(6, 40, message="m" * 900)
        # The same title and message as a capped finding, at another end line: a separate finding, the same row.
        report["findings"][-1].update(line=1, end_line=3, title="Finding 1")
        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp))
        self.assertEqual("".join(sent).count("` Finding 1 `"), 2)
        self.assertIn(" to 40 of the 40 past", sent[-1])

    def test_a_security_review_screens_and_continues_its_findings_past_the_cap(self):
        rows = [{"path": "app.py", "line": n, "end_line": n, "severity": "high", "rule": "Rule",
                 "title": f"Finding {n}", "message": "Introduced here.", "uncertain": "none"} for n in range(1, 41)]
        rows[20]["message"] = "It hard-codes ghp_token123."
        findings = [*rows[:8], *(dict(row, beyond_cap=True) for row in rows[8:])]
        report = {"provider": "cursor", "state": "reviewed", "head": self.head, "findings": findings,
                  "dropped": [], "omitted": [], "security": {"answered": True}}
        sent = []

        def forge(verb, project, *, publication, **_):
            if "ghp_" in publication["Body"]:
                raise source.ReviewError("refused: credential")
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp))
            first = list(sent)
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp))
        self.assertEqual(sent, first)
        joined = "".join(sent)
        self.assertNotIn("ghp_", joined)
        self.assertIn("1 more finding past the cap left out", joined)
        for n in range(1, 41):
            self.assertEqual(joined.count(f"` Finding {n} `"), 0 if n == 21 else 1, n)

    def test_a_refused_finding_past_the_cap_never_stops_the_follow_ups(self):
        report = self.report(6, 40, message="m" * 900)
        report["findings"][30]["message"] = "ghp_token123 " + "m" * 900
        sent = []

        def forge(verb, project, *, publication, **_):
            if "ghp_" in publication["Body"]:
                raise source.ReviewError("refused: credential")
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, report, project=self.project(tmp), state=Path(tmp))
        self.assertEqual(report["follow_ups"]["state"], "posted-or-already-present")
        joined = "".join(sent)
        self.assertNotIn("ghp_", joined)
        for n in range(7, 47):
            self.assertEqual(joined.count(f"` Finding {n} `"), 0 if n == 31 else 1, n)

    def test_a_summary_posted_while_the_helper_did_not_answer_is_not_posted_again(self):
        report = self.report(6, 3)
        report.update(agent_version="0.1.0", models=["m"], max_input_tokens=40000, estimated_input_tokens=100,
                      model_invocations=1, coverage={})
        report["receipt"] = cli.receipt.build(report)
        sent, answering = [], [False]

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication" and not answering[0]:
                raise subprocess.TimeoutExpired("pr-agent-forge", 15)
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
            self.assertEqual(len(sent), 1)
            self.assertIn("3 more findings past the cap left out", sent[0])
            answering[0] = True
            cli.publish("acme/app#1", self.head, copy.deepcopy(report), project=self.project(tmp), state=Path(tmp))
        self.assertEqual(sum(body.startswith(f"Cursor review of {self.head}\n") for body in sent), 1)
        joined = "".join(sent)
        for n in range(7, 10):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_a_review_with_other_findings_past_the_cap_is_not_taken_for_the_posted_one(self):
        def report(word):
            value = self.report(6, 3)
            for row in value["findings"][6:]:
                row["message"] = f"A {word} finding."
            value.update(agent_version="0.1.0", models=["m"], max_input_tokens=40000, estimated_input_tokens=100,
                         model_invocations=1, coverage={})
            value["receipt"] = cli.receipt.build(value)
            return value

        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", self.head, report("first"), project=self.project(tmp), state=Path(tmp))
            cli.publish("acme/app#1", self.head, report("second"), project=self.project(tmp), state=Path(tmp))
        self.assertEqual(len(sent), 2)
        self.assertIn("A second finding.", sent[1])

    def test_a_finding_past_the_cap_naming_a_withheld_identifier_is_posted_with_the_name_redacted(self):
        report = self.report(6, 3)
        report["findings"][7]["message"] = "The Acme-Internal token leaks."
        self.assertIn("The [withheld] token leaks.", cli.more_row(report["findings"][7], ["acme-internal"]))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"REVIEW_WITHHELD_IDENTIFIERS": "acme-internal"}), \
                seams.seam("post_comment", publication) as post, seams.seam("check_publication", publication):
            project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                        checkout=tmp, visibility="public"))
            cli.publish("acme/app#1", self.head, report, project=project, state=Path(tmp))
        joined = "".join(call.args[3] for call in post.call_args_list)
        self.assertNotIn("Acme-Internal", joined)
        self.assertNotIn("left out", joined)
        self.assertIn("The [withheld] token leaks.", joined)

    def test_a_security_review_shows_findings_past_its_cap(self):
        rows = [{"file": "app.py", "line": n, "end_line": n, "relevant_code": f"line {n}", "severity": "high",
                 "rule": "Rule", "title": f"Finding {n}", "introduced": "Introduced here.", "uncertain": "none"}
                for n in range(1, 11)]
        raw = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                          "result": json.dumps({"security": {"findings": rows, "candidates": []}})})
        anchors = {"app.py": {n: f"line {n}" for n in range(1, 11)}}
        answer = security.parse_answer(raw, anchors)
        self.assertEqual(answer["dropped"], [])
        self.assertEqual([bool(row.get("beyond_cap")) for row in answer["findings"]], [False] * 8 + [True] * 2)
        report = {"provider": "cursor", "state": "reviewed", "head": self.head, "findings": answer["findings"],
                  "dropped": [], "omitted": [], "security": {"answered": True}}
        with seams.seam("post_comment", publication) as post:
            cli.publish("org/repo#1", self.head, report)
        self.assertEqual(post.call_count, 1)
        body = post.call_args.args[3]
        self.assertIn("<details><summary>More findings: 2 past the 8-finding cap</summary>", body)
        for n in range(1, 11):
            self.assertEqual(body.count(f"` Finding {n} `"), 1, n)

    def test_the_section_shows_every_row_when_that_drops_its_pointer_and_fits(self):
        rows = ["- " + "r" * 60, "- s"]
        whole = more_findings.size_of(more_findings.text(more_findings.section(rows, 6, 2)))
        self.assertGreater(more_findings.size_of(more_findings.text(more_findings.section(rows, 6, 1))), whole)
        self.assertEqual(more_findings.fitted_section(rows, 6, whole), more_findings.section(rows, 6, 2))

    def test_a_security_row_always_fits_a_follow_up(self):
        wide = "\U0001F600"
        issue = {"path": wide * 5000, "line": 99999, "end_line": 100000, "severity": "critical", "title": wide * 5000,
                 "rule": wide * 5000, "message": wide * 5000, "uncertain": wide * 5000}
        bounded = {key: value[:security.LIMITS[key if key != "message" else "introduced"]]
                   if key in ("title", "rule", "message", "uncertain") else value for key, value in issue.items()}
        self.assertLess(more_findings.size_of(security.finding_row(bounded)), more_findings.ROW_BYTES)

    def test_the_check_run_annotates_findings_within_the_cap_and_names_the_rest(self):
        for past, noted in ((0, False), (60, True)):
            with self.subTest(past=past):
                report = dict(self.report(6, past, message="m" * 900), head=self.head)
                body = forge_status.github(report, "https://example.org", "reviewed", "Detail.", self.head)
                # Annotations past the cap could take the check run past what the forge helper publishes.
                self.assertEqual(len(body["output"]["annotations"]), 6)
                self.assertEqual(f"the {past} past it have none" in body["output"]["summary"], noted)

    def test_an_overflowing_summary_with_a_file_without_text_still_posts(self):
        report = self.report(6, 3, message="m" * 4000)
        report["not_reviewable"] = ["img.png"]
        summary, *_ = self.posts(report)
        self.assertLessEqual(cli.size_of(summary), cli.FORGE_COMMENT_BYTES)
        self.assertIn("- Not reviewed, no text to review: ` img.png `.", summary)
        for n in range(1, 7):
            self.assertIn(f"` Finding {n} `", summary)

    def test_a_finding_past_the_cap_with_text_the_forge_refuses_is_posted_with_the_span_redacted(self):
        report = self.report(6, 3)
        report["findings"][7]["message"] = "Mail admin@example.com for access."
        bodies = self.posts(report)
        joined = "".join(bodies)
        self.assertNotIn("admin@example.com", joined)
        self.assertNotIn("left out", bodies[0])
        self.assertIn("<details><summary>More findings: 3 past the 6-finding cap</summary>", bodies[0])
        self.assertIn("Mail [withheld] for access.", joined)
        for n in (7, 8, 9):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_a_finding_past_the_cap_whose_path_has_an_address_shape_is_posted_with_it_redacted(self):
        report = self.report(6, 3)
        report["findings"][7]["path"] = "docs/admin@example.com.md"
        bodies = self.posts(report)
        joined = "".join(bodies)
        self.assertNotIn("admin@example.com", joined)
        self.assertNotIn("left out", bodies[0])
        self.assertIn("- ` docs/[withheld] `:8 — [Medium] ` Finding 8 `", joined)

    def test_a_follow_up_that_fails_leaves_the_summary_published(self):
        report = self.report(6, 40, message="m" * 900)
        calls = []

        def post(project, number, head, body, state, **options):
            calls.append(body)
            if len(calls) == 2:
                raise source.ForgeCommentError("refused")

        with seams.seam("post_comment", publication, side_effect=post):
            cli.publish("org/repo#1", self.head, report)
        self.assertEqual(len(calls), 2, "the follow-ups after the failed one are not attempted")
        self.assertEqual(report["follow_ups"]["state"], "failed")
        self.assertEqual(report["follow_ups"]["posted"], 0)

    def test_an_automatic_review_rechecks_eligibility_before_each_follow_up(self):
        report = self.report(6, 40, message="m" * 900)
        checks = []

        def before_post():
            checks.append(True)
            if len(checks) == 2:
                raise source.AutomaticIneligible("automatic review was turned off")

        with seams.seam("post_comment", publication) as post:
            cli.publish("org/repo#1", self.head, report, before_post=before_post)
        self.assertEqual(post.call_count, 2, "the summary and the first follow-up only")
        self.assertEqual(report["follow_ups"]["state"], "failed")

    def test_a_failed_eligibility_read_before_a_follow_up_leaves_the_summary_published(self):
        report = self.report(6, 40, message="m" * 900)
        with seams.seam("post_comment", publication) as post:
            cli.publish("org/repo#1", self.head, report, before_post=lambda: {}["missing"])
        self.assertEqual(post.call_count, 1)
        self.assertEqual((report["follow_ups"]["state"], report["follow_ups"]["error"]), ("failed", "'missing'"))

    def test_a_security_count_of_refused_findings_sits_in_the_kept_heading(self):
        rows = [{"path": "app.py", "line": n, "end_line": n, "severity": "high", "rule": "Rule",
                 "title": f"Finding {n}", "message": "Introduced here.", "uncertain": "none"} for n in range(1, 11)]
        rows[9]["message"] = "Mail admin@example.com for access."
        findings = [*rows[:8], *(dict(row, beyond_cap=True) for row in rows[8:])]
        report = {"provider": "cursor", "state": "reviewed", "head": self.head, "findings": findings,
                  "dropped": [], "omitted": [], "security": {"answered": True}}
        text = "\n".join(security.comment(report))
        self.assertIn("**Findings**\n\n1 more finding past the 8-finding cap follows the others, in this "
                      "comment or in follow-up comments.\n\n1 more finding past the cap left out: they "
                      "could not be cleared for publication.\n", text)

    def test_a_follow_up_is_the_reviewers_own_comment_not_discussion(self):
        from cursor_pr import context
        bodies = self.posts(self.report(6, 40, message="m" * 900))
        self.assertGreater(len(bodies), 1)
        for body in bodies:
            self.assertTrue(context.is_review_summary(body), body[:120])
        self.assertFalse(context.is_review_summary(f"Cursor review of {self.head}, continued (1 of 2)\nI disagree."))

    def test_the_summary_points_to_findings_past_the_cap_when_it_has_no_room_for_their_section(self):
        report = self.report(6, 3, message="m" * 900)
        with patch.object(more_findings, "fitted_section", return_value=[]):
            summary, *follow = self.posts(report)
        self.assertNotIn("<details>", summary)
        self.assertIn("3 more findings past the 6-finding cap follow the others, in this comment or in "
                      "follow-up comments.", summary)
        self.assertEqual(len(follow), 1)

    def test_findings_past_the_cap_leave_room_to_the_reading_order(self):
        report = self.report(6, 40, message="m" * 900)
        reading = "\n<details><summary>Suggested reading order</summary>\n\nStep 1.\n\n</details>\n"
        with seams.seam("walkthrough_section", comment, publication,
                          side_effect=lambda report, spare: reading if spare >= len(reading) else ""):
            summary, *follow = self.posts(report)
        self.assertIn(reading, summary)
        self.assertLess(summary.index("More findings:"), summary.index("Suggested reading order"))
        joined = "".join([summary, *follow])
        for n in range(7, 47):
            self.assertEqual(joined.count(f"` Finding {n} `"), 1, n)

    def test_line_comments_stay_within_the_cap(self):
        rows, left = inline.comments(self.report(6, 3))
        self.assertEqual(([row[1] for row in rows], left), ([1, 2, 3, 4, 5, 6], 0))


if __name__ == "__main__":
    unittest.main()
