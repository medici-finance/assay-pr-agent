"""A finding that quotes text shaped like personal data still publishes: the span is redacted, a finding the
forge helper refuses anyway is left out and counted, and a refusal that stops the summary is named."""
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import acknowledge, cli, failures, forge_status, inline, scanners, source
from cursor_pr.config import project_from
from cursor_pr.source import ForgeCommentError, ReviewError

HEAD = "a" * 40
# What the forge helper prints for a body its personal-data scan refuses.
REFUSAL = "pr-agent-forge comment exited 1: comment body refused by pii.email at line 7"


def finding(n, message="A finding.", **extra):
    return dict(dict(path="src/cursor_pr/trusted.py", line=n, end_line=n, title=f"Finding {n}", message=message,
                     severity="medium"), **extra)


def report(*findings):
    return {"provider": "codex", "state": "reviewed", "tier": "regular", "findings": list(findings), "checks": [],
            "omitted": [], "degraded": [], "max_findings": 6, "head": HEAD,
            "severity_counts": dict(critical=0, high=0, medium=len(findings), low=0, unknown=0)}


def project(tmp):
    return project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7], checkout=tmp))


class RedactionTests(unittest.TestCase):
    def posted(self, value):
        with patch.object(cli, "post_comment") as post:
            cli.publish("org/repo#1", HEAD, value)
        return post.call_args.args[3]

    def test_a_finding_within_the_cap_quoting_an_address_shape_publishes_with_the_span_redacted(self):
        body = self.posted(report(finding(1), finding(2, "An entry such as `x:1@github.com` is accepted off the list.")))
        self.assertNotIn("1@github.com", body)
        self.assertFalse(scanners.withheld(body))
        # The finding keeps its file, line, severity, title and the rest of its text.
        self.assertIn("- ` src/cursor_pr/trusted.py `:2 — [Medium] ` Finding 2 `. ", body)
        self.assertIn("An entry such as `x:[withheld]` is accepted off the list.", body)

    def test_the_reported_case_publishes(self):
        # The case of the issue: a model finding about the trusted-submitter entry form.
        body = self.posted(report(dict(finding(10), title="Loop entry not validated", message=(
            "An entry such as `bot:12345@github.com` in REVIEW_LOOP_ACCOUNTS is accepted off the list."))))
        self.assertFalse(scanners.withheld(body))
        self.assertIn("` Loop entry not validated `", body)
        self.assertIn("An entry such as `bot:[withheld]` in REVIEW_LOOP_ACCOUNTS", body)

    def test_a_telephone_shape_and_a_withheld_identifier_in_a_title_are_redacted(self):
        issue = finding(1, "Call +44 20 7946 0958 to reset it.", title="Acme-Internal key leaks")
        line = cli.finding_line(issue, withheld=["acme-internal"])
        with patch.dict(os.environ, {"REVIEW_WITHHELD_IDENTIFIERS": "acme-internal"}):
            self.assertFalse(scanners.withheld(line))
        self.assertIn("` [withheld] key leaks `", line)
        self.assertIn("Call [withheld] to reset it.", line)
        # A private project withholds no identifier: only the personal-data shape is redacted there.
        self.assertIn("` Acme-Internal key leaks `", cli.finding_line(issue))

    def test_a_span_split_across_lines_is_redacted_as_the_comment_joins_it(self):
        line = cli.finding_line(finding(1, "Dial +44 20\n7946 0958 now."))
        self.assertFalse(scanners.withheld(line))
        self.assertIn("[withheld]", line)

    def test_a_path_with_an_address_shape_is_shown_redacted_and_keeps_its_finding(self):
        # A change author names the file: a shaped path must not make the helper refuse, or hide the finding.
        body = self.posted(report(finding(1), dict(finding(2), path="src/ops@corp.io/handler.py")))
        self.assertFalse(scanners.withheld(body))
        self.assertIn("- ` src/[withheld]/handler.py `:2 — [Medium] ` Finding 2 `. ", body)
        long = dict(finding(3), path="d" * 100 + "/ops@corp.io/f.py")
        row = cli.finding_line(long, compact=True, shorten_path=True)
        self.assertFalse(scanners.withheld(row))
        # The abbreviation's tag is a digest of the path as shown, never of the redacted text.
        self.assertIn(hashlib.sha256(scanners.redact(long["path"]).encode()).hexdigest()[:12], row)
        # A check-run annotation must carry the real path, so a finding on such a file gets none.
        self.assertEqual(forge_status.annotations(report(dict(finding(1), path="src/ops@corp.io/handler.py"))), [])

    def test_a_redaction_never_leaves_a_new_address_shape_behind(self):
        for text in ("a@b.com@c.org", "x[y]@z.io", "mail a@b.co.uk, c@d.io"):
            with self.subTest(text):
                self.assertFalse(scanners.withheld(scanners.redact(text)))

    def test_an_address_whose_domain_is_withheld_is_redacted_whole(self):
        text = scanners.redact("Mail jane.doe@acme-corp.com now.", ["acme-corp.com"])
        self.assertEqual(text, "Mail [withheld] now.")

    def test_a_finding_past_the_cap_keeps_its_row_with_the_span_redacted(self):
        row = cli.more_row(finding(8, "Mail admin@corp.dev for access.", beyond_cap=True), ())
        self.assertIsNotNone(row)
        self.assertIn("Mail [withheld] for access.", row)

    def test_line_comments_and_check_run_annotations_carry_the_redacted_text(self):
        value = report(finding(1, "Mail admin@corp.dev for access."))
        rows, _ = inline.comments(value)
        self.assertNotIn("admin@corp.dev", rows[0][2])
        self.assertIn("[withheld]", rows[0][2])
        annotation = forge_status.annotations(value)[0]["message"]
        self.assertNotIn("admin@corp.dev", annotation)
        self.assertIn("[withheld]", annotation)


class FallbackTests(unittest.TestCase):
    def test_a_finding_the_helper_still_refuses_is_left_out_and_the_rest_is_posted(self):
        # The helper's allow-list and rules are not all mirrored here: it can refuse what redaction kept.
        value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
        sent, asked = [], []

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication":
                asked.append(publication["Body"])
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(sent), 1)
        summary = sent[0]
        self.assertNotIn("HELPER-ONLY", summary)
        self.assertIn("1 finding left out: it could not be cleared for publication.", summary)
        for n in (1, 3):
            self.assertEqual(summary.count(f"` Finding {n} `"), 1, n)
        self.assertNotIn("` Finding 2 `", summary)
        self.assertTrue(asked)
        # Nor is it sent again as a line comment or a check-run annotation.
        self.assertEqual([row[1] for row in inline.comments(value)[0]], [1, 3])
        self.assertNotIn("HELPER-ONLY", str(forge_status.annotations(value)))

    def test_a_retry_refused_again_leaves_no_finding_marked(self):
        # Finding 2 is refused on its own, and an outside-coverage line the screening cannot explain is refused too.
        value = report(finding(1), finding(2, "It names HELPER-ONLY."))
        value["omitted"] = ["HEADER-ONLY"]

        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"] or "HEADER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertFalse(any(issue.get("refused") for issue in value["findings"]))

    def test_a_refusal_no_finding_explains_still_fails_the_publication(self):
        value = report(finding(1), finding(2))

        def forge(verb, project, *, publication, **_):
            if verb == "comment":
                raise ReviewError(REFUSAL)

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError) as caught:
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(failures.classify(caught.exception)[0], failures.PERSONAL_DATA)

    def test_the_rows_screened_are_the_rows_the_refused_summary_held(self):
        # A summary too large for full paths abbreviates them: a path whose shaped part was cut off never reached
        # the helper, so the finding it belongs to is not what the helper refused.
        long_dir = "/".join(["d" * 60] * 32)
        value = report(finding(1, "It names HELPER-ONLY."),
                       *[dict(finding(n), path=f"{long_dir}/f{n}.py") for n in range(2, 12)],
                       dict(finding(12), path=f"PATH-ONLY/{long_dir}/f12.py"))
        value["max_findings"] = 12
        sent, refused_bodies = [], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if "HELPER-ONLY" in body or "PATH-ONLY" in body:  # Text only the helper refuses.
                refused_bodies.append(body)
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(body)

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertNotIn("PATH-ONLY", refused_bodies[0])  # The first summary held finding 12 abbreviated.
        self.assertEqual(len(sent), 1)
        self.assertIn("1 finding left out", sent[0])
        self.assertNotIn("` Finding 1 `", sent[0])
        self.assertIn("` Finding 12 `", sent[0])

    def test_the_retry_posts_the_screened_rows_without_laying_them_out_again(self):
        # Leaving out a long row frees room in which a fresh layout would show abbreviated paths whole: text the
        # helper was never asked about. The retry keeps every other line exactly as the refused summary held it.
        long_dir = "/".join(["d" * 60] * 32)
        value = report(dict(finding(1, "It names HELPER-ONLY."), path=f"{long_dir}/f1.py"),
                       *[dict(finding(n), path=f"{long_dir}/f{n}.py") for n in range(2, 9)],
                       *[finding(n) for n in range(9, 12)],
                       dict(finding(12), path=f"PATH-ONLY/{long_dir}/f12.py"))
        value["max_findings"] = 12
        sent, refused_bodies = [], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if "HELPER-ONLY" in body or "PATH-ONLY" in body:
                refused_bodies.append(body)
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(body)

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        first = refused_bodies[0]
        self.assertNotIn("PATH-ONLY", first)
        self.assertEqual(len(sent), 1)
        retry = sent[0]
        self.assertIn("1 finding left out: it could not be cleared for publication.", retry)
        self.assertNotIn("` Finding 1 `", retry)
        # Every other line of the refused summary is posted as it was.
        kept = [line if "` Finding 1 `" not in line else cli.LEFT_OUT_ROW for line in first.split("\n")]
        lines = retry.split("\n")
        count = lines.index("1 finding left out: it could not be cleared for publication.")
        self.assertEqual(lines[count + 1], cli.LEFT_OUT_ROW)  # Before the first row, which stands where it was.
        self.assertEqual(lines[:count] + lines[count + 1:], kept)

    def test_the_retry_keeps_the_verification_positions_and_drops_the_left_out_details(self):
        # The left-out finding's verification line repeats what the helper refused: kept, the retry is refused too.
        def checked(n, note):
            return finding(n, f"It names {note}." if note else "A finding.", verification_status="confirmed",
                           verification_summary=dict(line=n, trigger=f"trigger of {n} {note}".strip(),
                                                     consequence=f"consequence of {n}"))
        value = report(checked(1, ""), checked(2, "HELPER-ONLY"), checked(3, ""))
        sent = []

        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(sent), 1)
        lines = sent[0].split("\n")
        rows = [line for line in lines if line.startswith("- ` src/cursor_pr/trusted.py `:") or line == cli.LEFT_OUT_ROW]
        # The second row stands where finding 2 was, so "finding 3" still names the third row.
        self.assertEqual(rows[1], cli.LEFT_OUT_ROW)
        self.assertIn("` Confirmed Finding 3 `", rows[2])
        self.assertTrue(any(line.startswith("- Verification details for finding 3 (head line 3)") for line in lines))
        self.assertTrue(any(line.startswith("- Verification details for finding 1 (") for line in lines))
        self.assertFalse(any("finding 2" in line for line in lines))
        self.assertLess(lines.index("1 finding left out: it could not be cleared for publication."),
                        lines.index(rows[0]))

    def test_a_replay_that_clears_the_left_out_finding_posts_no_second_summary(self):
        # The summary posted without finding 2 keeps the keys of the summary that held it: a same-head replay
        # whose helper accepts finding 2 after all finds that summary posted.
        posts, refusing = [], [True]

        def forge(verb, project, *, publication, **_):
            if refusing[0] and "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                posts.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            for allowed in (False, True):
                refusing[0] = not allowed
                for record in Path(tmp).glob("publications/*.left-out.d"):
                    shutil.rmtree(record)  # The keys alone recognise the summary: the record is not what does it.
                value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(posts), 1)
        self.assertIn("1 finding left out", posts[0])

    def test_a_replay_takes_the_findings_left_out_from_the_record_without_asking_again(self):
        asks, posts = [], []

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication":
                asks.append(publication["Body"])
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                posts.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3)),
                        project=project(tmp), state=Path(tmp))
            first_asks, asks[:] = len(asks), []
            value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertGreater(first_asks, 0)
        self.assertEqual(asks, [])
        self.assertEqual(len(posts), 1)
        self.assertTrue(value["findings"][1].get("refused"))
        self.assertNotIn("refused", value["findings"][0])

    def test_a_replay_refused_even_without_the_recorded_findings_asks_about_every_row_again(self):
        # The helper's rules changed between runs: finding 3 is refused now as well. The replay leaves out both
        # and finds the summary posted, rather than failing at that head for good.
        posts, refused = [], {"HELPER-ONLY"}

        def forge(verb, project, *, publication, **_):
            if any(text in publication["Body"] for text in refused):
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                posts.append(publication["Body"])

        def run():
            value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3, "It names LATER-ONLY."))
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
            return [bool(issue.get("refused")) for issue in value["findings"]]

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            self.assertEqual(run(), [False, True, False])
            refused.add("LATER-ONLY")
            self.assertEqual(run(), [False, True, True])
            self.assertEqual(run(), [False, True, True])
        self.assertEqual(len(posts), 1)

    def test_the_findings_left_out_are_marked_for_a_replay_that_does_not_post_the_summary(self):
        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3)),
                        project=project(tmp), state=Path(tmp))
            value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
            cli.mark_left_out("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
            other = report(finding(1), finding(2, "It names HELPER-ONLY."))  # Another summary: no record.
            cli.mark_left_out("acme/app#1", HEAD, other, project=project(tmp), state=Path(tmp))
        self.assertEqual([bool(issue.get("refused")) for issue in value["findings"]], [False, True, False])
        self.assertNotIn("refused", other["findings"][1])
        self.assertEqual([row[1] for row in inline.comments(value)[0]], [1, 3])

    def test_a_replay_whose_refusal_the_recorded_findings_explain_fails_without_posting_again(self):
        # The helper's rules changed: it now refuses a line of the posted summary that is no finding's row. Asked
        # again, only the recorded finding is refused: leaving it out once more cannot clear the summary.
        posts, extra, tries = [], [None], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if verb == "comment":
                tries.append(body)
            if "HELPER-ONLY" in body or (verb == "comment" and extra[0] and extra[0] in body):
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                posts.append(body)

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3)),
                        project=project(tmp), state=Path(tmp))
            extra[0], tries[:] = "1 finding left out", []
            value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(tries), 1)  # The summary without the recorded finding, and no second try.
        self.assertFalse(any(issue.get("refused") for issue in value["findings"]))

    def test_another_summary_with_the_same_findings_asks_about_each_row_itself(self):
        # The record is of the summary posted first. A summary that differs elsewhere is new: a finding the helper
        # now accepts is shown in it, not left out on that record's word.
        posts, refusing = [], [True]

        def forge(verb, project, *, publication, **_):
            if refusing[0] and "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                posts.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3)),
                        project=project(tmp), state=Path(tmp))
            refusing[0] = False
            value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
            value["omitted"] = ["docs/other.md"]
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(posts), 2)
        self.assertIn("` Finding 2 `", posts[1])
        self.assertNotIn("refused", value["findings"][1])

    def test_a_record_written_for_a_summary_that_could_not_be_posted_is_not_trusted_by_its_replay(self):
        # The post failed after the record was written: the replay asks about each row again.
        fail, asks = [True], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if verb == "check-publication":
                asks.append(body)
            if "HELPER-ONLY" in body:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and fail[0]:
                raise ReviewError("pr-agent-forge comment exited 1: POST https://api.github.com/x: 502 Bad Gateway")

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
            self.assertFalse(any(issue.get("refused") for issue in value["findings"]))
            fail[0], asks[:] = False, []
            cli.publish("acme/app#1", HEAD, report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3)),
                        project=project(tmp), state=Path(tmp))
        self.assertTrue(asks)

    def test_two_summaries_of_the_same_findings_each_keep_what_they_left_out(self):
        # The helper's rules changed between two summaries at the same head: the first left out finding 1, the
        # second finding 2. A replay that skips the first still keeps finding 1 out of its line comments.
        refused, posts = ["ONE-ONLY"], []

        def forge(verb, project, *, publication, **_):
            if refused[0] in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                posts.append(publication["Body"])

        def value(*omitted):
            made = report(finding(1, "It names ONE-ONLY."), finding(2, "It names TWO-ONLY."), finding(3))
            made["omitted"] = list(omitted)
            return made

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, value("docs/a.md"), project=project(tmp), state=Path(tmp))
            refused[0] = "TWO-ONLY"
            cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            replay = value("docs/a.md")
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
            # The first summary, replayed in full once the helper refuses neither, is checked as it was posted:
            # its own record leaves out finding 1 only.
            refused[0] = "NEITHER"
            again = value("docs/a.md")
            cli.publish("acme/app#1", HEAD, again, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(posts), 2)
        self.assertTrue(replay["findings"][0].get("refused"))
        self.assertEqual([bool(issue.get("refused")) for issue in again["findings"]], [True, False, False])

    def test_a_summary_that_was_never_posted_leaves_no_record_behind(self):
        # The summary without finding 2 fails to post. The helper then accepts finding 2 and the whole summary is
        # posted: finding 2 is in it, so neither a replay that skips it nor a later run keeps finding 2 out.
        refusing, failing, posts = [True], [True], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if refusing[0] and "HELPER-ONLY" in body:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                if failing[0]:
                    raise ReviewError("pr-agent-forge comment exited 1: POST https://api.github.com/x: 502 Bad Gateway")
                posts.append(body)

        def value():
            return report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            refusing[0] = failing[0] = False
            cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            replay, later = value(), value()
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
            cli.publish("acme/app#1", HEAD, later, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(posts), 1)
        self.assertIn("` Finding 2 `", posts[0])
        self.assertFalse(any(issue.get("refused") for issue in replay["findings"] + later["findings"]))

    def test_a_record_that_cannot_be_written_fails_the_publication_before_the_post(self):
        # A replay can take the summary as posted from its receipt alone: without the record, it would send the
        # finding left out to the line comments and the check run. Nothing is posted instead.
        posts = []

        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment":
                posts.append(publication["Body"])

        value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge), \
             patch.object(cli, "durable_private_file", side_effect=OSError("disk full")):
            with self.assertRaises(ReviewError) as failed:
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertIn("could not be recorded", str(failed.exception))
        self.assertEqual(posts, [])
        self.assertFalse(any(issue.get("refused") for issue in value["findings"]))

    def test_a_summary_stopped_between_its_post_and_its_confirmation_keeps_its_record(self):
        # The receipt can confirm the summary before this run confirms its body: the entry written before the
        # post counts for a replay that skips the summary.
        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge), \
             patch.object(cli, "confirm_posted", side_effect=SystemExit("stopped")):
            with self.assertRaises(SystemExit):
                cli.publish("acme/app#1", HEAD, report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3)),
                            project=project(tmp), state=Path(tmp))
            replay = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
        self.assertEqual([bool(issue.get("refused")) for issue in replay["findings"]], [False, True, False])

    def test_a_finding_refused_only_for_its_verification_details_is_left_out(self):
        # The row itself is clean; its verification line quotes what the helper refuses. Asked about together,
        # the finding is left out with its line, instead of the whole summary failing.
        issue = finding(2, "A finding.", verification_status="confirmed",
                        verification_summary=dict(line=2, trigger="trigger HELPER-ONLY", consequence="consequence"))
        value = report(finding(1), issue, finding(3))
        sent = []

        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment":
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(sent), 1)
        self.assertNotIn("HELPER-ONLY", sent[0])
        self.assertIn(cli.LEFT_OUT_ROW, sent[0])
        self.assertTrue(value["findings"][1].get("refused"))

    def test_a_body_the_forge_only_checked_is_never_confirmed(self):
        # The summary without finding 2 was posted, but its confirmation was lost. The helper then accepts the
        # whole summary, which the forge only checks against the one posted: confirming it would stop counting
        # the entry of the body the forge shows, and a replay would send finding 2 to the check run.
        refusing, posts = [True], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if refusing[0] and "HELPER-ONLY" in body:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                posts.append(body)

        def value():
            return report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with patch.object(cli, "confirm_posted"):  # Lost: a stop, or a write that failed.
                cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            refusing[0] = False
            # Without the summary's own record the run takes the plain path, as when that record is missing.
            own = [path for path in Path(tmp).glob("publications/*.left-out.d")
                   if not cli.left_out_record(project(tmp), 1, HEAD, Path(tmp), value()["findings"]) == path]
            self.assertEqual(len(own), 1)
            shutil.rmtree(own[0])
            cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            replay = value()
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
        self.assertEqual(len(posts), 1)
        self.assertNotIn("HELPER-ONLY", posts[0])
        self.assertTrue(replay["findings"][1].get("refused"))

    def test_post_comment_tells_whether_it_created_the_comment(self):
        created = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge"):
            for _ in range(2):
                source.post_comment(project(tmp), 1, HEAD, "Body.\n", Path(tmp), created=created)
        self.assertEqual(created, [True, False])

    def test_a_record_naming_a_finding_not_rendered_still_leaves_out_the_others(self):
        capped = report(finding(1), finding(2), finding(3))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            cli.add_left_out(path, [finding(9), capped[1]], "key", "body")
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[1]])

    def test_an_entry_of_a_body_never_posted_stops_counting_once_another_is_confirmed(self):
        capped = report(finding(1), finding(2), finding(3))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            cli.mark_failed(path, cli.add_left_out(path, [capped[0]], "key", "reduced"))  # Its post failed.
            cli.add_left_out(path, [capped[2]], "other", "its body")
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[0], capped[2]])  # Nothing confirmed.
            cli.confirm_posted(path, "key", "whole")
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[2]])
            cli.confirm_posted(path, "key", "reduced")  # Both bodies were taken: what either left out counts.
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[0], capped[2]])
            cli.add_left_out(path, [capped[0]], "key", "reduced")
            self.assertEqual(len(list(path.glob("*.json"))), 3)  # Each attempt adds an entry of its own.

    def test_an_entry_written_after_another_body_was_confirmed_still_counts(self):
        # The whole body was taken, then the helper's rules tightened: a later run left a finding out of a body it
        # only checked against that comment. Only entries already there when a body was confirmed stop counting.
        capped = report(finding(1), finding(2), finding(3))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            cli.mark_failed(path, cli.add_left_out(path, [capped[0]], "key", "reduced"))  # Its post failed.
            cli.confirm_posted(path, "key", "whole")
            cli.add_left_out(path, [capped[1]], "key", "stricter")
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[1]])

    def test_an_entry_in_a_record_made_by_another_writer_still_syncs_the_record_itself(self):
        # An earlier attempt made the directory, but could not sync it or was still syncing it. The entry this
        # writer adds is durable only once the directory is too.
        capped = report(finding(1))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            path.mkdir(mode=0o700)
            opened, real = [], os.open

            def recording(target, *args, **kwargs):
                opened.append(Path(target))
                return real(target, *args, **kwargs)

            with patch.object(cli.os, "open", side_effect=recording):
                cli.add_left_out(path, [capped[0]], "key", "reduced")
            self.assertIn(Path(tmp), opened)

    def test_an_entry_whose_post_is_still_pending_is_never_superseded(self):
        # A stricter run wrote its entry and is still posting (a check against the comment another run is
        # creating). That run's confirmation lists the record before its post: the pending entry is there, but
        # nothing says its post failed, so it keeps counting.
        capped = report(finding(1), finding(2), finding(3))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            cli.add_left_out(path, [capped[1]], "key", "stricter")
            before = cli.other_bodies(path, "key", "whole")
            cli.confirm_posted(path, "key", "whole", before)
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[1]])

    def test_a_replay_of_known_omissions_writes_nothing_and_survives_a_failed_write(self):
        # The summary without finding 2 is posted and recorded. A later run at the same head takes the known path:
        # the existing entries already leave finding 2 out, so it writes none, and a volume that refuses writes
        # does not stop it.
        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))

        def value():
            return report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            entries = sorted(Path(tmp).glob("publications/*.left-out.d/*.json"))
            self.assertEqual(len(entries), 2)
            again = value()
            with patch.object(cli, "durable_private_file", side_effect=OSError("read-only")):
                cli.publish("acme/app#1", HEAD, again, project=project(tmp), state=Path(tmp))
            self.assertEqual(sorted(Path(tmp).glob("publications/*.left-out.d/*.json")), entries)
            self.assertTrue(again["findings"][1].get("refused"))
            replay = value()
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
        self.assertTrue(replay["findings"][1].get("refused"))

    def test_a_known_replay_covered_only_by_entries_its_confirmation_supersedes_writes_its_own(self):
        # Two earlier reduced bodies, each leaving out one finding, failed to post. A replay takes the known path
        # and leaves out both. Should its post create the comment (its marker gone between the check and the
        # post), its confirmation supersedes both failed entries: the replay needs an entry of its own body.
        refused, posts = ["A-ONLY"], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if refused[0] and refused[0] in body:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                raise ReviewError("The forge is unavailable")

        def value():
            return report(finding(1), finding(2, "It names A-ONLY."), finding(3, "It names B-ONLY."))

        def created_post(*args, created=None, **kwargs):
            created.append(True)

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            for token in ("A-ONLY", "B-ONLY"):
                refused[0] = token
                with self.assertRaises(ReviewError):
                    cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            refused[0] = None
            with patch.object(cli, "source_posted_marker", return_value=(True, True)), \
                    patch.object(cli, "post_comment", side_effect=created_post):
                cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            replay = value()
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
        self.assertEqual([bool(issue.get("refused")) for issue in replay["findings"]], [False, True, True])

    def test_a_known_replay_covered_by_pending_entries_of_other_bodies_writes_its_own(self):
        # Two other runs wrote entries of other bodies and are still posting. A replay at the same head checks the
        # record, then both those posts fail before the replay lists the record for its confirmation. Entries that
        # can still fail never complete a known replay: it writes its own.
        refused = ["A-ONLY"]

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if refused[0] and refused[0] in body:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                raise RuntimeError("stopped")  # Still posting: no forge error, so the entry stays pending.

        def value():
            return report(finding(1), finding(2, "It names A-ONLY."), finding(3, "It names B-ONLY."))

        def created_post(*args, created=None, **kwargs):
            created.append(True)

        real, checks = cli.recorded_ids, []

        def failing_meanwhile(path, *args, **kwargs):
            ids = real(path, *args, **kwargs)
            if (args or kwargs) and len(checks) < 2:  # The replay's check reads each record with a filter.
                checks.append(path)
                if len(checks) == 2:  # After the check of both records, before the listing: the posts fail.
                    for entry in Path(path).parent.glob("*.left-out.d/*.json"):
                        entry.with_suffix(".failed").write_text("")
            return ids

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            for token in ("A-ONLY", "B-ONLY"):
                refused[0] = token
                with self.assertRaises(RuntimeError):
                    cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            refused[0] = None
            with patch.object(cli, "source_posted_marker", return_value=(True, True)), \
                    patch.object(cli, "post_comment", side_effect=created_post), \
                    patch.object(cli, "recorded_ids", side_effect=failing_meanwhile):
                cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            replay = value()
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
        self.assertEqual([bool(issue.get("refused")) for issue in replay["findings"]], [False, True, True])

    def test_only_entries_of_the_same_summary_and_body_complete_a_known_replay(self):
        # Any other entry can still be taken back by a confirmation: one of another body of this summary once its
        # post fails, one of another summary by that summary's own. Entries of an earlier build always count.
        capped = report(finding(1), finding(2), finding(3), finding(4))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "record.left-out.d"
            cli.add_left_out(path, [capped[0]], "mine", "this")
            cli.mark_failed(path, cli.add_left_out(path, [capped[1]], "mine", "other"))
            cli.add_left_out(path, [capped[2]], "theirs", "this")
            (Path(tmp) / "record.left-out").write_text(json.dumps([cli.finding_id(capped[3])]))
            self.assertEqual(cli.lasting_ids(path, "mine", "this"),
                             sorted([cli.finding_id(capped[0]), cli.finding_id(capped[3])]))

    def test_a_failed_entry_of_the_same_body_never_completes_a_known_replay(self):
        # Another run's confirmation can still supersede it, and the replay's own confirmation may be lost.
        capped = report(finding(1))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "record.left-out.d"
            cli.mark_failed(path, cli.add_left_out(path, [capped[0]], "mine", "this"))
            self.assertEqual(cli.lasting_ids(path, "mine", "this"), [])

    def test_a_record_that_cannot_be_synced_takes_no_entry(self):
        # The sync fails: the publication fails with nothing posted, and no pending entry is left behind for it.
        capped = report(finding(1))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            with patch.object(cli, "sync_directory", side_effect=OSError("EIO")), self.assertRaises(OSError):
                cli.add_left_out(path, [capped[0]], "key", "reduced")
            self.assertEqual(list(path.glob("*.json")), [])

    def test_an_entry_left_behind_by_a_record_that_could_not_be_written_is_marked_failed(self):
        # The summary's own record took the entry, the record by findings did not: nothing is posted, so the
        # entry already written is of a body that was never posted.
        capped = report(finding(1), finding(2, "It names HELPER-ONLY."))
        real, calls = cli.add_left_out, []

        def second_fails(path, *args):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("full")
            return real(path, *args)

        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge), \
                patch.object(cli, "add_left_out", side_effect=second_fails):
            with self.assertRaises(ReviewError):
                cli.publish("acme/app#1", HEAD, capped, project=project(tmp), state=Path(tmp))
            entries = list(calls[0].glob("*.json"))
            self.assertEqual(len(entries), 1)
            self.assertTrue(entries[0].with_suffix(".failed").is_file())
        self.assertFalse(any(issue.get("refused") for issue in capped["findings"]))

    def test_a_record_that_cannot_be_listed_before_the_post_leaves_no_finding_marked(self):
        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))

        value, real, calls = report(finding(1), finding(2, "It names HELPER-ONLY.")), cli.other_bodies, []

        def listing(path, *args):
            calls.append(path)
            if len(calls) > 2:  # The whole summary's post lists both records first; the fallback's cannot.
                raise PermissionError("denied")
            return real(path, *args)

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge), \
                patch.object(cli, "other_bodies", side_effect=listing):
            with self.assertRaises(PermissionError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertFalse(any(issue.get("refused") for issue in value["findings"]))

    def test_a_renewed_refusal_of_the_same_body_counts_again(self):
        # A reduced body failed to post, the whole summary was posted and confirmed, then the helper refused the
        # same finding again and the fallback rendered the same reduced body. Its post is only checked against
        # the whole one, so it is never confirmed: the new entry is not the one that confirmation superseded.
        capped = report(finding(1), finding(2), finding(3))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            cli.mark_failed(path, cli.add_left_out(path, [capped[1]], "key", "reduced"))  # Its post failed.
            cli.confirm_posted(path, "key", "whole")
            self.assertIsNone(cli.recorded_left_out(path, capped))
            cli.add_left_out(path, [capped[1]], "key", "reduced")
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[1]])

    def test_a_renewed_refusal_through_publish_keeps_the_finding_out_of_a_replay(self):
        # The same sequence through publish: the replay that skips the posted summary keeps finding 2 out.
        refusing, posts = [True], []

        def forge(verb, project, *, publication, **_):
            body = publication["Body"]
            if refusing[0] and "HELPER-ONLY" in body:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment" and not publication["AlreadyPosted"]:
                if not posts and "HELPER-ONLY" not in body:
                    posts.append(None)
                    raise ReviewError("The forge is unavailable")  # The reduced body's post fails.
                posts.append(body)

        def value():
            return report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ReviewError):
                cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))
            refusing[0] = False
            cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))  # The whole summary.
            refusing[0] = True
            cli.publish("acme/app#1", HEAD, value(), project=project(tmp), state=Path(tmp))  # Refused again.
            replay = value()
            cli.mark_left_out("acme/app#1", HEAD, replay, project=project(tmp), state=Path(tmp))
        self.assertIn("HELPER-ONLY", posts[-1])
        self.assertTrue(replay["findings"][1].get("refused"))

    def test_an_entry_written_before_still_syncs_its_record(self):
        # An earlier attempt at this body wrote the entry, then stopped before the record was synced. The retry
        # finds the entry and goes on to post: the record has to be durable first.
        capped = report(finding(1))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            cli.add_left_out(path, [capped[0]], "key", "reduced")
            opened, real = [], os.open

            def recording(target, *args, **kwargs):
                opened.append(Path(target))
                return real(target, *args, **kwargs)

            with patch.object(cli.os, "open", side_effect=recording):
                cli.add_left_out(path, [capped[0]], "key", "reduced")
            self.assertIn(Path(tmp), opened)
            self.assertIn(path, opened)

    def test_an_entry_written_by_another_run_during_the_post_still_counts(self):
        # While this run posts the summary, another run at the same head, under stricter rules, leaves out one
        # more finding of a body the forge only checks against this one. This run's confirmation names only the
        # entries already there before its post, so the other run's entry keeps counting.
        capped = report(finding(1), finding(2), finding(3))["findings"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.left-out.d"
            cli.mark_failed(path, cli.add_left_out(path, [capped[0]], "key", "failed"))  # Its post failed.
            before = cli.other_bodies(path, "key", "posted")
            cli.add_left_out(path, [capped[1]], "key", "stricter")  # The other run, during this run's post.
            cli.confirm_posted(path, "key", "posted", before)
            self.assertEqual(cli.recorded_left_out(path, capped), [capped[1]])

    def test_two_writers_of_one_record_at_once_both_keep_what_they_left_out(self):
        # Two summaries of the same findings record at the same moment: the second writes while the first is
        # writing. Neither takes the other's findings out of the record a skipping replay reads.
        value = report(finding(1), finding(2), finding(3))
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "publications").mkdir()
            capped = value["findings"]
            path = cli.left_out_record(project(tmp), 1, HEAD, state, capped)
            write, nested = cli.durable_private_file, []

            def interleaved(target, text):
                if not nested:
                    nested.append(True)
                    cli.add_left_out(path, [capped[1]], "key", "b")  # The other writer, mid-write of this one.
                return write(target, text)

            with patch.object(cli, "durable_private_file", side_effect=interleaved):
                cli.add_left_out(path, [capped[0]], "key", "a")
            cli.mark_left_out("acme/app#1", HEAD, value, project=project(tmp), state=state)
        self.assertEqual([bool(issue.get("refused")) for issue in value["findings"]], [True, True, False])

    def test_a_policy_row_like_a_finding_row_is_never_taken_for_it(self):
        # The policy row, ahead of the model's, renders the same path, line, severity and title. Only its message
        # makes the helper refuse: the model finding is clean and is never left out in its place.
        value = report(finding(1, "Model text."))
        value["policy_findings"] = [dict(path="src/cursor_pr/trusted.py", line=1, severity="medium",
                                         title="Finding 1", message="Policy text names HELPER-ONLY.")]
        sent = []

        def forge(verb, project, *, publication, **_):
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("comment", verb, 1))
            if verb == "comment":
                sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(sent, [])
        self.assertNotIn("refused", value["findings"][0])

    def test_findings_the_helper_could_not_be_asked_about_are_never_left_out(self):
        # Only a refusal leaves a finding out: a slow helper fails the publication instead of emptying the summary.
        value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication":
                raise subprocess.TimeoutExpired(["pr-agent-forge", verb], 15)
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL)
            sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(sent, [])

    def test_a_helper_error_that_is_no_refusal_never_leaves_a_finding_out(self):
        value = report(finding(1), finding(2, "It names HELPER-ONLY."), finding(3))
        sent = []

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication":
                raise ReviewError("pr-agent-forge check-publication exited 1: GET https://api.github.com/x: 502 Bad Gateway")
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL)
            sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(sent, [])

    def test_a_row_refused_for_another_rule_fails_the_publication(self):
        # The summary is refused for personal data, but one finding's row is refused under another rule.
        value = report(finding(1, "It names HELPER-ONLY."), finding(2, "It names SECRET-ONLY."))
        sent = []

        def forge(verb, project, *, publication, **_):
            if "SECRET-ONLY" in publication["Body"] and verb == "check-publication":
                raise ReviewError(REFUSAL.replace("pii.email", "secret.github-token"))
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL)
            sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(sent, [])

    def test_a_refusal_for_another_rule_leaves_no_finding_out(self):
        value = report(finding(1), finding(2, "It names HELPER-ONLY."))
        sent, asked = [], []

        def forge(verb, project, *, publication, **_):
            if verb == "check-publication":
                asked.append(publication["Body"])
            if "HELPER-ONLY" in publication["Body"]:
                raise ReviewError(REFUSAL.replace("pii.email", "secret.github-token"))
            sent.append(publication["Body"])

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual((sent, asked), ([], []))

    def test_a_failure_that_is_no_refusal_is_not_retried(self):
        value = report(finding(1))
        calls = []

        def forge(verb, project, *, publication, **_):
            calls.append(verb)
            raise ReviewError("pr-agent-forge comment exited 1: reviewed head x differs from current head y")

        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge", side_effect=forge):
            with self.assertRaises(ForgeCommentError):
                cli.publish("acme/app#1", HEAD, value, project=project(tmp), state=Path(tmp))
        self.assertEqual(calls, ["comment"])


class CategoryTests(unittest.TestCase):
    def test_a_personal_data_refusal_has_its_own_category_and_no_quoted_text(self):
        for rule in ("pii.email", "pii.phone"):
            with self.subTest(rule):
                category, detail = failures.classify(ForgeCommentError(REFUSAL.replace("pii.email", rule)))
                self.assertEqual(category, failures.PERSONAL_DATA)
                self.assertEqual(detail, "pr-agent-forge comment exited 1; matched personal-data refusal")
        # Another of the helper's content refusals is not named as personal data.
        other = "pr-agent-forge comment exited 1: comment body refused by withheld.identifier at line 2"
        self.assertEqual(failures.classify(ForgeCommentError(other))[0], failures.INTERNAL)
        # Nor is a model's text that only mentions the rule outside a helper error.
        self.assertEqual(failures.classify(ReviewError("refused by pii.email"))[0], failures.INTERNAL)
        # Nor a helper error that only echoes the phrase inside another line, as a body quoting it would.
        echoed = ("pr-agent-forge comment exited 1: POST https://api.github.com/x: 422 body `comment body refused "
                  "by pii.email at line 3` invalid")
        self.assertEqual(failures.classify(ReviewError(echoed))[0], failures.INTERNAL)
        self.assertIsNone(failures.PERSONAL_DATA_REFUSAL.search(echoed))
        # The refusal is still found after a notice line the helper printed first.
        noticed = "pr-agent-forge comment exited 1: NOTICE: publication scan flagged | " + REFUSAL.split(": ", 1)[1]
        self.assertEqual(failures.classify(ReviewError(noticed))[0], failures.PERSONAL_DATA)

    def test_the_notice_says_what_happened(self):
        with tempfile.TemporaryDirectory() as tmp:
            gh = project_from(dict(provider="github", url="https://github.com/acme/repo", requester_ids=[7],
                                   checkout=tmp, visibility="public"))
            with patch.object(acknowledge, "run_forge", return_value=dict(headSha=HEAD)), \
                    patch.object(acknowledge, "post_comment") as post:
                acknowledge.notify(gh, 3, 81, Path(tmp), command="/review-mid", category=failures.PERSONAL_DATA)
        body = post.call_args.args[3]
        self.assertIn(failures.sentence(failures.PERSONAL_DATA), body)
        self.assertIn("personal data", body)
        self.assertNotIn("could not be finished or published", body)


if __name__ == "__main__":
    unittest.main()
