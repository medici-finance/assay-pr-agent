import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cursor_pr import cli, outcome_cli, outcomes, usage


CHANGE = "https://github.com/acme/app/pull/7"
FIRST, NEXT = "a" * 40, "b" * 40
SOURCE = {"app.py": {1: "before()", 2: "suspect()", 3: "after()", 4: "other()"}}
FINDING = {"path": "app.py", "line": 2, "end_line": 2, "title": "First", "message": "Why it matters"}


class DispositionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def plan(self, head=FIRST, findings=(FINDING,), **options):
        return dict(outcomes.publication_plan(CHANGE, head, list(findings), SOURCE, {"app.py"}), **options)

    def post(self, head=FIRST, findings=(FINDING,)):
        return outcomes.commit(self.state, self.plan(head, findings))

    def run_cli(self, *args, change=CHANGE):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(outcome_cli.main(["--state-dir", str(self.state), "--change", change, *args]), 0)
        return json.loads(stdout.getvalue())

    def refused(self, *args, change=CHANGE):
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as failure:
            outcome_cli.main(["--state-dir", str(self.state), "--change", change, *args])
        self.assertEqual(failure.exception.code, 2)
        return stderr.getvalue()

    def mark(self, finding, disposition, *options, change=CHANGE):
        return self.run_cli("--finding", finding["id"], "--head", finding["head"],
                            "--disposition", disposition, *options, change=change)["dispositions"]

    def tables(self):
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            return {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def test_reports_only_confirmed_dispositions_in_the_rate(self):
        other = dict(FINDING, line=4, end_line=4, title="Second")
        pending = dict(FINDING, title="Third")
        self.post(findings=(FINDING, other, pending))
        report = self.run_cli()
        self.assertEqual(report["outcomes"], {"open": 3, "repeated": 0})
        self.assertEqual(report["dispositions"], {"fixed": 0, "dismissed": 0, "pending": 3, "accept_rate": None})
        listed = {row["title"]: row for row in report["findings"]}
        first, second = listed["First"], listed["Second"]
        self.assertEqual(first["disposition"], "pending")
        self.assertNotIn("source", first)
        self.assertEqual(self.mark(first, "fixed"), {"fixed": 1, "dismissed": 0, "pending": 2, "accept_rate": 100.0})
        self.assertEqual(self.mark(second, "dismissed"), {"fixed": 1, "dismissed": 1, "pending": 1, "accept_rate": 50.0})
        self.assertEqual(self.mark(first, "pending"), {"fixed": 0, "dismissed": 1, "pending": 2, "accept_rate": 0.0})
        # The open-finding counts stay the ledger's own; a disposition is not a sighting.
        self.assertEqual(self.run_cli()["outcomes"], {"open": 3, "repeated": 0})

    def test_a_later_repeat_needs_a_fresh_confirmation(self):
        self.post()
        finding, = self.run_cli()["findings"]
        self.assertEqual(self.mark(finding, "fixed")["accept_rate"], 100.0)
        self.assertEqual(self.post(NEXT), {"open": 1, "repeated": 1})
        report = self.run_cli()
        current, = report["findings"]
        self.assertEqual((current["head"], current["thread"], current["disposition"]), (NEXT, finding["thread"], "pending"))
        self.assertNotEqual(current["id"], finding["id"])
        self.assertIsNone(report["dispositions"]["accept_rate"])
        self.assertIn("later review repeated", self.refused("--finding", finding["id"], "--head", FIRST,
                                                             "--disposition", "dismissed"))
        self.assertEqual(self.mark(current, "dismissed")["accept_rate"], 0.0)

    def test_a_confirmation_stays_with_its_sighting_when_thread_ids_are_derived_again(self):
        first = self.plan(FIRST)
        later = self.plan(NEXT, seen=first["seen"] + 1)
        outcomes.commit(self.state, later)
        confirmed, = self.run_cli()["findings"]
        self.assertEqual(confirmed["thread"], confirmed["id"])
        self.mark(confirmed, "fixed")
        # The earlier head's review arrives late and is placed first, so the order of the thread
        # changes. The later sighting stays open, keeps its confirmation, and keeps the thread id
        # it was first given (the thread keeps the id of its first recorded sighting).
        self.assertEqual(outcomes.commit(self.state, first), {"open": 1, "repeated": 1})
        report = self.run_cli()
        current, = report["findings"]
        self.assertEqual((current["id"], current["disposition"]), (confirmed["id"], "fixed"))
        self.assertEqual(current["thread"], confirmed["thread"])
        self.assertEqual(report["dispositions"]["accept_rate"], 100.0)

    def test_a_late_review_of_a_later_head_drops_the_confirmation_of_the_superseded_sighting(self):
        first = self.plan(FIRST)
        later = self.plan(NEXT, seen=first["seen"] + 1)
        outcomes.commit(self.state, first)
        finding, = self.run_cli()["findings"]
        self.mark(finding, "fixed")
        outcomes.commit(self.state, later)
        report = self.run_cli()
        self.assertEqual([row["disposition"] for row in report["findings"]], ["pending"])
        self.assertIsNone(report["dispositions"]["accept_rate"])

    def test_who_and_when_are_recorded_with_each_disposition(self):
        self.post()
        finding, = self.run_cli()["findings"]
        with patch.object(outcome_cli.time, "time", return_value=1_700_000_000.5):
            self.mark(finding, "fixed", "--by", "alice")
        listed, = self.run_cli()["findings"]
        self.assertEqual((listed["disposition"], listed["recorded_by"], listed["recorded_at"]),
                         ("fixed", "alice", "2023-11-14T22:13:20.500000+00:00"))
        with patch.object(outcome_cli.getpass, "getuser", return_value="operator"):
            self.mark(finding, "pending")
        listed, = self.run_cli()["findings"]
        self.assertEqual((listed["disposition"], listed["recorded_by"]), ("pending", "operator"))
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            history = db.execute("SELECT disposition, recorded_by FROM finding_dispositions ORDER BY rowid").fetchall()
        self.assertEqual(history, [("fixed", "alice"), ("pending", "operator")])

    def test_listing_identifies_findings_at_the_same_start(self):
        self.post(findings=(FINDING, dict(FINDING, end_line=3), dict(FINDING, message="Another problem")))
        listed = self.run_cli()["findings"]
        self.assertEqual({(row["line"], row["end_line"], row["message"]) for row in listed},
                         {(2, 2, "Why it matters"), (2, 3, "Why it matters"), (2, 2, "Another problem")})
        self.assertEqual(len({row["id"] for row in listed}), 3)

    def test_a_sighting_recorded_without_its_message_lists_a_null_message(self):
        self.post()
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                cited = json.loads(raw)
                del cited["message"]
                db.execute("UPDATE findings SET cited=? WHERE rowid=?", (json.dumps(cited), rowid))
        listed, = self.run_cli()["findings"]
        self.assertEqual((listed["title"], listed["message"]), ("First", None))

    def test_listing_does_not_add_the_disposition_table(self):
        self.post()
        self.run_cli()
        self.assertNotIn("finding_dispositions", self.tables())

    def test_a_ledger_with_dispositions_is_still_read_by_the_usage_report(self):
        self.post()
        finding, = self.run_cli()["findings"]
        self.mark(finding, "fixed")
        self.assertIn("finding_dispositions", self.tables())
        self.assertEqual(usage.outcome_counts(self.state, [outcomes.scope(CHANGE)]), {"open": 1, "repeated": 0})
        self.assertEqual(self.post(NEXT), {"open": 1, "repeated": 1})

    def test_confirmations_are_scoped_to_the_change(self):
        self.post()
        finding, = self.run_cli()["findings"]
        self.assertIn("Unknown finding", self.refused("--finding", finding["id"], "--head", finding["head"],
                                                      "--disposition", "fixed", change=CHANGE + "0"))
        self.assertIsNone(self.run_cli()["dispositions"]["accept_rate"])

    def test_a_confirmation_names_the_head_of_its_sighting(self):
        self.post()
        finding, = self.run_cli()["findings"]
        self.assertIn("different head", self.refused("--finding", finding["id"], "--head", NEXT,
                                                     "--disposition", "fixed"))

    def test_listing_an_empty_gitlab_change_does_not_create_a_database(self):
        report = self.run_cli(change="https://gitlab.example/team/subgroup/app/-/merge_requests/19")
        self.assertEqual(report["findings"], [])
        self.assertIsNone(report["dispositions"]["accept_rate"])
        self.assertFalse((self.state / outcomes.NAME).exists())

    def test_a_confirmation_without_a_ledger_does_not_create_one(self):
        self.assertIn("Unknown finding", self.refused("--finding", "0" * 24, "--head", FIRST, "--disposition", "fixed"))
        self.assertFalse((self.state / outcomes.NAME).exists())

    def test_confirmation_requires_a_valid_id_and_head(self):
        for args in (("--disposition", "fixed"), ("--finding", "0" * 24, "--disposition", "fixed"),
                     ("--finding", "xyz", "--head", FIRST, "--disposition", "fixed"),
                     ("--finding", "0" * 24, "--head", "main", "--disposition", "fixed")):
            with self.subTest(args=args):
                self.assertIn("requires a finding ID", self.refused(*args))
        self.assertFalse((self.state / outcomes.NAME).exists())

    def test_an_explicitly_empty_flag_without_a_disposition_is_rejected(self):
        for flag in ("--finding", "--head", "--by"):
            with self.subTest(flag=flag):
                self.assertIn("used with --disposition", self.refused(flag, ""))

    def test_an_empty_or_oversized_name_is_rejected(self):
        for name in ("", " ", "x" * 201, "a\nb"):
            with self.subTest(name=name):
                self.assertIn("--by", self.refused("--finding", "0" * 24, "--head", FIRST,
                                                   "--disposition", "fixed", "--by", name))

    def test_change_numbers_must_fit_the_ledger_integer_type(self):
        self.assertIn("canonical GitHub pull request or GitLab merge request URL",
                      self.refused(change="https://github.com/acme/app/pull/9223372036854775808"))

    def test_an_unsupported_ledger_is_refused_without_being_changed(self):
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            db.execute("CREATE TABLE findings (thread TEXT)")
            db.execute("PRAGMA user_version=2")
        # Listing, and a confirmation, which must not set the ledger aside either.
        for options in ((), ("--finding", "0" * 24, "--head", FIRST, "--disposition", "fixed")):
            with self.subTest(options=options):
                self.assertIn("unsupported build", self.refused(*options))
                self.assertEqual(sorted(path.name for path in self.state.iterdir() if "unsupported" in path.name), [])
                self.assertEqual(self.tables(), {"findings"})

    def test_a_confirmation_whose_report_cannot_be_read_is_not_recorded(self):
        self.post()
        finding, = self.run_cli()["findings"]
        with patch.object(outcomes, "acceptance", side_effect=sqlite3.OperationalError("broken")):
            self.assertIn("broken", self.refused("--finding", finding["id"], "--head", finding["head"],
                                                 "--disposition", "fixed"))
        self.assertEqual(self.run_cli()["findings"][0]["disposition"], "pending")

    def test_an_equivalent_change_url_finds_the_recorded_findings(self):
        self.post()
        for change in ("https://GITHUB.COM/acme/app/pull/7", "https://github.com:443/acme/app/pull/7",
                       "https://github.com/Acme/App/pull/7", "https://github.com/acme/app/pull/7/",
                       "https://github.com/acme/app/PULL/7", "https://github.com/acme/app/Pull/7/"):
            with self.subTest(change=change):
                finding, = self.run_cli(change=change)["findings"]
        # An upper-case GitLab route is read too, and names another change.
        self.assertEqual(self.run_cli(change="https://gitlab.example/team/app/-/MERGE_REQUESTS/7")["findings"], [])
        self.assertEqual(self.mark(finding, "fixed", change="HTTPS://github.com/ACME/app/pull/7")["accept_rate"], 100.0)
        self.assertEqual(self.run_cli()["dispositions"]["accept_rate"], 100.0)

    def respell(self, spelling, head=None):
        """Move rows to another project spelling, as a build before canonical addresses wrote them."""
        where, values = ("", (spelling,)) if head is None else (" WHERE head=?", (spelling, head))
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            for table in ("findings", "reviewed_heads"):
                db.execute(f"UPDATE {table} SET project=?{where}", values)

    def test_every_recorded_spelling_of_a_change_is_read_together(self):
        other = dict(FINDING, line=4, end_line=4, title="Second")
        self.post(findings=(FINDING,))
        self.respell("https://github.com/Acme/App/pull", FIRST)
        self.post(NEXT, findings=(other,))
        self.respell("https://github.com/ACME/app/pull", NEXT)
        report = self.run_cli()
        self.assertEqual({row["title"] for row in report["findings"]}, {"First", "Second"})
        self.assertEqual(report["outcomes"], {"open": 2, "repeated": 0})
        self.assertEqual(usage.outcome_counts(self.state, [outcomes.scope(CHANGE)]), {"open": 2, "repeated": 0})
        for row in report["findings"]:
            self.mark(row, "fixed")
        self.assertEqual(self.run_cli()["dispositions"], {"fixed": 2, "dismissed": 0, "pending": 0, "accept_rate": 100.0})

    def test_a_repeat_links_across_recorded_spellings(self):
        self.post()
        self.respell("https://github.com/Acme/App/pull")
        self.assertEqual(self.post(NEXT), {"open": 1, "repeated": 1})
        self.respell("https://github.com/ACME/app/pull", NEXT)
        self.assertEqual(self.run_cli()["outcomes"], {"open": 1, "repeated": 1})

    def test_a_head_keeps_its_first_review_time_across_spellings(self):
        first_seen = self.plan(FIRST)["seen"]
        outcomes.commit(self.state, self.plan(NEXT, seen=first_seen + 1))
        # A rerun of FIRST is written under the canonical key, with a later time of its own...
        outcomes.commit(self.state, self.plan(FIRST, seen=first_seen + 2))
        # ...but FIRST was first reviewed, finding nothing, under an older spelling before NEXT.
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            db.execute("INSERT INTO reviewed_heads VALUES ('https://github.com/Acme/App/pull', 7, ?, ?)",
                       (FIRST, first_seen))
        current, = self.run_cli()["findings"]
        self.assertEqual(current["head"], NEXT)

    def test_a_tie_in_first_review_time_follows_the_row_that_gave_the_time(self):
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            outcomes.create(db)
            legacy = "https://github.com/Acme/App/pull"
            db.execute("INSERT INTO reviewed_heads VALUES (?, 7, ?, 5.0)", (legacy, FIRST))
            db.execute("INSERT INTO reviewed_heads VALUES ('https://github.com/acme/app/pull', 7, ?, 3.0)", (NEXT,))
            db.execute("INSERT INTO reviewed_heads VALUES ('https://github.com/acme/app/pull', 7, ?, 3.0)", (FIRST,))
        # Both heads were first reviewed at 3.0; NEXT's row was added first, so NEXT comes first.
        for head in (FIRST, NEXT):
            outcomes.commit(self.state, self.plan(head, seen=3.0))
        current, = self.run_cli()["findings"]
        self.assertEqual(current["head"], FIRST)

    def test_installation_paths_that_differ_in_case_never_share_a_history(self):
        upper, lower = ("https://gitlab.example/GitLab/team/app/-/merge_requests/3",
                        "https://gitlab.example/gitlab/team/app/-/merge_requests/3")
        outcomes.commit(self.state, outcomes.publication_plan(upper, FIRST, [FINDING], SOURCE, {"app.py"}))
        # The same finding at a later head of the other installation's change is not its repeat.
        tracked = outcomes.commit(self.state, outcomes.publication_plan(lower, NEXT, [FINDING], SOURCE, {"app.py"}))
        self.assertEqual(tracked, {"open": 1, "repeated": 0})
        for change, head in ((upper, FIRST), (lower, NEXT)):
            with self.subTest(change=change):
                report = self.run_cli(change=change)
                self.assertEqual(([row["head"] for row in report["findings"]], report["outcomes"]),
                                 ([head], {"open": 1, "repeated": 0}))

    def test_one_sighting_with_different_citations_under_two_spellings_does_not_link(self):
        self.post()
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            (raw,), = db.execute("SELECT cited FROM findings").fetchall()
            other = dict(json.loads(raw), source=["other()"])
            db.execute("""INSERT INTO findings SELECT 'https://github.com/Acme/App/pull', number, head, path,
                          start, "end", digest, ? FROM findings""", (json.dumps(other),))
            db.execute("""INSERT INTO reviewed_heads SELECT 'https://github.com/Acme/App/pull', number, head, seen
                          FROM reviewed_heads""")
        # The two citations of one sighting disagree, so neither can identify a repeat.
        self.assertEqual(self.post(NEXT), {"open": 2, "repeated": 0})

    def test_a_change_never_writes_under_another_installations_key(self):
        lower, upper = ("https://gitlab.example/gitlab/team/app/-/merge_requests/3",
                        "https://gitlab.example/GitLab/team/app/-/merge_requests/3")
        outcomes.commit(self.state, outcomes.publication_plan(lower, FIRST, [FINDING], SOURCE, {"app.py"}))
        other = dict(FINDING, line=4, end_line=4, title="Second")
        outcomes.commit(self.state, outcomes.publication_plan(upper, NEXT, [other], SOURCE, {"app.py"}))
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            self.assertEqual(sorted(db.execute("SELECT project, head FROM findings")),
                             [("https://gitlab.example/GitLab/team/app/-/merge_requests", NEXT),
                              ("https://gitlab.example/gitlab/team/app/-/merge_requests", FIRST)])
        self.assertEqual([row["title"] for row in self.run_cli(change=lower)["findings"]], ["First"])

    def test_the_listing_shows_the_folded_citation_of_a_duplicated_sighting(self):
        self.post()
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            (raw,), = db.execute("SELECT cited FROM findings").fetchall()
            db.execute("""INSERT INTO findings SELECT 'https://github.com/Acme/App/pull', number, head, path,
                          start, "end", digest, ? FROM findings""", (json.dumps(dict(json.loads(raw), source=["other()"])),))
        folded = outcomes.merge(json.loads(raw), dict(json.loads(raw), source=["other()"]))
        with outcomes.ledger(self.state, persist=False) as db:
            _, _, cited = outcomes.sightings(db, *outcomes.scope(CHANGE))
        self.assertEqual([outcomes.loaded(raw) for raw in cited.values()], [json.loads(folded)])
        self.assertTrue(json.loads(folded)["conflicted"])

    def test_one_sighting_recorded_under_two_spellings_counts_once(self):
        self.post()
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            db.execute("""INSERT INTO findings SELECT 'https://github.com/Acme/App/pull', number, head, path,
                          start, "end", digest, cited FROM findings""")
            db.execute("""INSERT INTO reviewed_heads SELECT 'https://github.com/Acme/App/pull', number, head, seen
                          FROM reviewed_heads""")
        report = self.run_cli()
        self.assertEqual((report["outcomes"], len(report["findings"])), ({"open": 1, "repeated": 0}, 1))

    def test_gitlab_installation_paths_that_differ_in_case_stay_separate_changes(self):
        upper, lower = ("https://gitlab.example/GitLab/team/app/-/merge_requests/3",
                        "https://gitlab.example/gitlab/team/app/-/merge_requests/3")
        outcomes.commit(self.state, outcomes.publication_plan(upper, FIRST, [FINDING], SOURCE, {"app.py"}))
        self.assertEqual(self.run_cli(change=lower)["findings"], [])
        listed, = self.run_cli(change="https://GITLAB.example/GitLab/Team/App/-/merge_requests/3")["findings"]
        self.assertEqual(listed["title"], "First")

    def test_a_change_recorded_under_another_spelling_keeps_one_history(self):
        # Rows written before addresses were made canonical keep the form they were recorded under.
        self.post()
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            for table in ("findings", "reviewed_heads"):
                db.execute(f"UPDATE {table} SET project='https://github.com/Acme/App/pull'")
        finding, = self.run_cli()["findings"]
        self.mark(finding, "fixed")
        self.assertEqual(self.post(NEXT), {"open": 1, "repeated": 1})
        current, = self.run_cli()["findings"]
        self.assertEqual((current["head"], current["thread"]), (NEXT, finding["thread"]))
        self.assertEqual(usage.outcome_counts(self.state, [("https://github.com/acme/app/pull", 7)]),
                         {"open": 1, "repeated": 1})
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            self.assertEqual({project for project, in db.execute(
                "SELECT project FROM findings UNION SELECT project FROM reviewed_heads "
                "UNION SELECT project FROM finding_dispositions")}, {"https://github.com/Acme/App/pull"})

    def test_the_usage_report_counts_a_change_named_twice_once(self):
        self.post()
        spellings = [("https://github.com/acme/app/pull", 7), ("https://github.com/Acme/App/pull", 7)]
        self.assertEqual(usage.outcome_counts(self.state, spellings), {"open": 1, "repeated": 0})

    def test_a_new_change_is_recorded_under_its_canonical_address(self):
        outcomes.commit(self.state, outcomes.publication_plan(
            "https://GitHub.com:443/Acme/App/pull/7/", FIRST, [FINDING], SOURCE, {"app.py"}))
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            self.assertEqual(db.execute("SELECT DISTINCT project FROM findings").fetchall(),
                             [("https://github.com/acme/app/pull",)])
        self.assertEqual(len(self.run_cli()["findings"]), 1)

    def test_another_port_or_an_invalid_one_is_a_different_or_refused_change(self):
        self.post()
        self.assertEqual(self.run_cli(change="https://github.com:8443/acme/app/pull/7")["findings"], [])
        for change in ("https://github.com:99999/acme/app/pull/7", "https://github.com:x/acme/app/pull/7"):
            with self.subTest(change=change):
                self.assertIn("canonical GitHub pull request", self.refused(change=change))

    def test_the_time_of_a_disposition_is_read_once_the_ledger_is_locked(self):
        self.post()
        finding, = self.run_cli()["findings"]
        events, ledger = [], outcomes.ledger

        def opened(state, *, persist):
            events.append(f"ledger persist={persist}")
            return ledger(state, persist=persist)

        def now():
            events.append("time")
            return 1_700_000_000.0

        with patch.object(outcomes, "ledger", side_effect=opened), patch.object(outcome_cli.time, "time", side_effect=now):
            self.mark(finding, "fixed")
        self.assertEqual(events, ["ledger persist=False", "ledger persist=True", "time"])

    def test_an_account_name_that_cannot_be_read_falls_back_to_the_uid(self):
        # A fresh finding of its own, so no earlier row's record can stand in for this one.
        self.post()
        finding, = self.run_cli()["findings"]
        with patch.object(outcome_cli.getpass, "getuser", side_effect=OSError("no account")):
            self.mark(finding, "fixed")
        listed, = self.run_cli()["findings"]
        self.assertEqual(listed["recorded_by"], f"uid {os.getuid()}")

    def test_an_unusable_account_name_falls_back_to_the_uid(self):
        self.post()
        finding, = self.run_cli()["findings"]
        # The empty name comes first, on the fresh finding. Before each later row, another account's record
        # replaces the previous row's, so no row can pass on the uid an earlier one recorded.
        for getuser in ({"return_value": ""}, {"return_value": "a\nb"}, {"return_value": "x" * 201}):
            with self.subTest(getuser=getuser), patch.object(outcome_cli.getpass, "getuser", **getuser):
                self.mark(finding, "pending", "--by", "alice")
                self.assertEqual(self.run_cli()["findings"][0]["recorded_by"], "alice")
                self.mark(finding, "fixed")
                listed, = self.run_cli()["findings"]
                self.assertEqual(listed["recorded_by"], f"uid {os.getuid()}")

    def test_canonical_addresses(self):
        for raw, expected in (("https://[FD00::1]:443/Team/App/-/merge_requests", "https://[fd00::1]/team/app/-/merge_requests"),
                              ("https://[fd00::1]:8443/team/app/-/merge_requests",
                               "https://[fd00::1]:8443/team/app/-/merge_requests"),
                              # An installation path before the project keeps its case; GitLab can tell those apart.
                              ("HTTPS://GitLab.Example:443/Team/Sub/App/-/merge_requests/",
                               "https://gitlab.example/Team/sub/app/-/merge_requests"),
                              ("https://github.com/Acme/App/PULL/7", "https://github.com/acme/app/pull/7"),
                              ("https://gitlab.example/Git/Lab/Team/App/-/MERGE_REQUESTS",
                               "https://gitlab.example/Git/Lab/team/app/-/merge_requests"),
                              ("https://gitlab.example:8443/team/app/-/merge_requests",
                               "https://gitlab.example:8443/team/app/-/merge_requests"),
                              ("not a url", "not a url")):
            with self.subTest(raw=raw):
                self.assertEqual(outcomes.canonical(raw), expected)


class ReviewReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve()
        environment = patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)})
        environment.start()
        self.addCleanup(environment.stop)

    def run_review(self, head):
        plan = outcomes.publication_plan(CHANGE, head, [FINDING], SOURCE, {"app.py"})
        report = {"provider": "cursor", "source": CHANGE, "state": "reviewed", "head": head,
                  "cursor_invocations": 1, "cursor_usage": None, "_outcome_plan": plan}
        args = cli.parser().parse_args(["--change", "acme/app#7", "--post"])
        published = []
        with patch.object(cli, "execute", return_value=(report, 0)), \
             patch.object(cli.receipt, "build", return_value={}), \
             patch.object(cli, "publish", side_effect=lambda *args, **kwargs: published.append(dict(args[2]))):
            posted, code = cli.run_request(args)
        self.assertEqual(code, 0)
        return posted, published[0]

    def test_the_json_report_shows_the_accept_rate_after_the_ledger_commit(self):
        first, _ = self.run_review(FIRST)
        self.assertEqual(first["outcomes"], {"open": 1, "repeated": 0})
        self.assertEqual(first["dispositions"], {"fixed": 0, "dismissed": 0, "pending": 1, "accept_rate": None})
        with redirect_stdout(io.StringIO()) as stdout:
            outcome_cli.main(["--state-dir", str(self.state), "--change", CHANGE])
        finding, = json.loads(stdout.getvalue())["findings"]
        with redirect_stdout(io.StringIO()):
            outcome_cli.main(["--state-dir", str(self.state), "--change", CHANGE, "--finding", finding["id"],
                              "--head", FIRST, "--disposition", "fixed"])
        again, posted = self.run_review(FIRST)
        self.assertEqual(again["dispositions"]["accept_rate"], 100.0)
        # The comment is posted before the ledger is read, so it never carries the rate.
        self.assertNotIn("dispositions", posted)

    def test_a_failed_disposition_read_keeps_the_counts(self):
        with patch.object(outcomes, "acceptance", side_effect=sqlite3.OperationalError("broken")), \
             redirect_stderr(io.StringIO()) as stderr:
            report, _ = self.run_review(FIRST)
        self.assertEqual(report["outcomes"], {"open": 1, "repeated": 0})
        self.assertNotIn("dispositions", report)
        self.assertIn("finding dispositions could not be read", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
