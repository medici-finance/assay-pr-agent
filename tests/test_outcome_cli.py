import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from cursor_pr import cli, outcome_cli, outcomes


CHANGE = "https://github.com/acme/app/pull/7"
FIRST, NEXT = "a" * 40, "b" * 40
SOURCE = {"app.py": {1: "before()", 2: "suspect()", 3: "after()", 4: "other()"}}
FINDING = {"path": "app.py", "line": 2, "end_line": 2, "title": "First", "message": "Why it matters"}


class DispositionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def post(self, head=FIRST, findings=(FINDING,)):
        _, plan = outcomes.prepare(self.state, CHANGE, head, findings, SOURCE, {"app.py"})
        return outcomes.commit(self.state, plan)

    def run_cli(self, *args, change=CHANGE):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(outcome_cli.main(["--state-dir", str(self.state), "--change", change, *args]), 0)
        return json.loads(stdout.getvalue())

    def mark(self, finding, disposition, **options):
        return self.run_cli("--finding", finding["id"], "--head", finding["head"],
                            "--disposition", disposition, **options)["outcomes"]

    def test_reports_only_confirmed_dispositions_in_the_rate(self):
        other = dict(FINDING, line=4, end_line=4, title="Second")
        pending = dict(FINDING, title="Third")
        self.post(findings=(FINDING, other, pending))
        listed = {row["title"]: row for row in self.run_cli()["findings"]}
        first, second = listed["First"], listed["Second"]
        self.assertEqual(first["disposition"], "pending")
        self.assertNotIn("source", first)
        fixed = self.mark(first, "fixed")
        self.assertEqual((fixed["fixed"], fixed["dismissed"], fixed["open"], fixed["accept_rate"]), (1, 0, 2, 100))
        both = self.mark(second, "dismissed")
        self.assertEqual((both["fixed"], both["dismissed"], both["open"], both["accept_rate"]), (1, 1, 1, 50))
        self.assertIn("Accept rate 50%", " ".join(cli.tracked_summary(both)))
        self.assertEqual(listed["Third"]["disposition"], "pending")
        cleared = self.mark(first, "pending")
        self.assertEqual((cleared["fixed"], cleared["dismissed"], cleared["open"], cleared["accept_rate"]), (0, 1, 2, 0))

    def test_a_later_repeat_needs_a_fresh_confirmation(self):
        self.post()
        finding, = self.run_cli()["findings"]
        self.assertEqual(self.mark(finding, "fixed")["accept_rate"], 100)
        next_report = self.post(NEXT)
        self.assertEqual((next_report["repeated"], next_report["open"], next_report["accept_rate"]), (1, 1, None))
        current, = self.run_cli()["findings"]
        self.assertEqual((current["id"], current["head"], current["disposition"]), (finding["id"], NEXT, "pending"))
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            self.mark(finding, "fixed")
        self.assertIn("different head", stderr.getvalue())
        self.assertEqual(self.mark(current, "dismissed")["accept_rate"], 0)

    def test_listing_identifies_findings_at_the_same_start(self):
        self.post(findings=(FINDING, dict(FINDING, end_line=3), dict(FINDING, message="Another problem")))
        listed = self.run_cli()["findings"]
        self.assertEqual({(row["line"], row["end_line"], row["message"]) for row in listed},
                         {(2, 2, "Why it matters"), (2, 3, "Why it matters"), (2, 2, "Another problem")})
        self.assertEqual(len({row["id"] for row in listed}), 3)

    def test_nearly_unanimous_dispositions_are_not_displayed_as_unanimous(self):
        self.post(findings=tuple(dict(FINDING, title=f"Finding {index}") for index in range(200)))
        with outcomes.ledger(self.state, persist=True) as db:
            db.execute("""INSERT INTO finding_dispositions
                SELECT project, number, thread, head, CASE rowid WHEN 1 THEN 'dismissed' ELSE 'fixed' END
                FROM findings""")
        summary = self.run_cli()["outcomes"]
        self.assertEqual((summary["fixed"], summary["dismissed"], summary["accept_rate"]), (199, 1, 99.5))
        self.assertIn("Accept rate 99.5%", " ".join(cli.tracked_summary(summary)))

    def test_display_does_not_round_very_small_or_large_non_unanimous_rates_to_endpoints(self):
        for rate, expected in ((0.001, "<0.01%"), (99.999, ">99.99%")):
            with self.subTest(rate=rate):
                counts = dict(open=0, repeated=0, fixed=1, dismissed=1, accept_rate=rate)
                self.assertIn(f"Accept rate {expected}", " ".join(cli.tracked_summary(counts)))

    def test_confirmations_are_scoped_to_the_change(self):
        self.post()
        finding, = self.run_cli()["findings"]
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            self.mark(finding, "fixed", change=CHANGE + "0")
        self.assertIn("Unknown finding", stderr.getvalue())
        self.assertIsNone(self.run_cli()["outcomes"]["accept_rate"])

    def test_listing_an_empty_gitlab_change_does_not_create_a_database(self):
        report = self.run_cli(change="https://gitlab.example/team/subgroup/app/-/merge_requests/19")
        self.assertEqual(report["findings"], [])
        self.assertIsNone(report["outcomes"]["accept_rate"])
        self.assertFalse((self.state / outcomes.NAME).exists())

    def test_confirmation_requires_a_valid_id_and_head(self):
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            self.run_cli("--disposition", "fixed")
        self.assertIn("requires a finding ID", stderr.getvalue())
        self.assertFalse((self.state / outcomes.NAME).exists())

    def test_an_explicitly_empty_finding_or_head_without_a_disposition_is_rejected(self):
        for flag in ("--finding", "--head"):
            with self.subTest(flag=flag), redirect_stderr(io.StringIO()) as stderr, \
                    self.assertRaises(SystemExit) as failure:
                self.run_cli(flag, "")
            self.assertEqual(failure.exception.code, 2)
            self.assertIn("used with --disposition", stderr.getvalue())

    def test_a_same_head_review_backfills_the_message_of_an_older_sighting(self):
        first, second = FINDING, dict(FINDING, message="Another problem")
        self.post(findings=(first, second))
        with outcomes.ledger(self.state, persist=True) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                cited = json.loads(raw)
                del cited["message"]
                db.execute("UPDATE findings SET cited=? WHERE rowid=?", (json.dumps(cited), rowid))
        self.assertEqual({row["message"] for row in self.run_cli()["findings"]}, {None})
        ids = {row["id"] for row in self.run_cli()["findings"]}
        self.post(findings=(first, second))
        listed = self.run_cli()["findings"]
        self.assertEqual({row["message"] for row in listed}, {"Why it matters", "Another problem"})
        self.assertEqual({row["id"] for row in listed}, ids)

    def test_change_numbers_must_fit_the_ledger_integer_type(self):
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as failure:
            self.run_cli(change="https://github.com/acme/app/pull/9223372036854775808")
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("canonical GitHub pull request or GitLab merge request URL", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
