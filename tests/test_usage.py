from contextlib import closing
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import cli, outcomes, poll, usage
import cursor_pr.attempt as attempt_module  # `attempt` is a variable of a test here


def raw(calls, provider_usage=None, **fields):
    """A provider result as `execute` returns it and the queue saves it for replay."""
    return dict(dict(provider="codex", state="reviewed", head="a" * 40, cursor_invocations=calls,
                     cursor_usage=provider_usage, estimated_input_tokens=70, max_input_tokens=100,
                     cache_hit=False, checks=[], findings=[]), **fields)


class NeutralNameTests(unittest.TestCase):
    def test_provider_neutral_counts_win_over_the_deprecated_cursor_aliases(self):
        neutral = dict(raw(0, None), model_invocations=1, model_usage={"input": 10, "output": 2})
        older = raw(1, {"input": 10, "output": 2})
        self.assertEqual(json.loads(usage.summary(neutral))["calls"], 1)
        self.assertEqual(json.loads(usage.summary(neutral)), json.loads(usage.summary(older)))


class ReviewUsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.queue = self.state / usage.NAME
        self.project = "github/github.com/acme/app"
        self.attempts = {}

    def observe(self, day, request, provider, value=None):
        with patch.object(usage, "datetime") as clock, closing(sqlite3.connect(self.queue)) as db, db:
            clock.now.return_value = datetime(2026, 11, day, tzinfo=timezone.utc)
            if value is None:
                self.attempts[request, provider] = usage.start(db, request, provider)
            else:
                usage.record(db, request, self.attempts[request, provider], value)

    def report(self):
        return usage.report(self.state, date(2026, 11, 1), date(2026, 11, 5))

    def started(self, number=3, comment=81):
        poll.Jobs(self.state).enqueue(self.project, number, comment, status="started")
        args = cli.parser().parse_args(["--change", f"acme/app#{number}", "--post", "--queue", str(self.queue),
                                        "--request", self.project, str(number), str(comment)])
        args.own_row = True
        return args

    def prepared(self, number=3, comment=81):
        with closing(sqlite3.connect(self.queue)) as db:
            return db.execute("SELECT prepared FROM requests WHERE project=? AND number=? AND comment=?",
                              (self.project, number, comment)).fetchone()[0]

    def test_provider_totals_distinguish_replays_cache_and_incomplete_attempts(self):
        first = (self.project, 3, 81)
        completed = raw(1, {"input_tokens": 90, "output_tokens": 3},
                        passes=[{"estimated_input_tokens": 77, "model_invocations": 1, "model_usage": {"input_tokens": 90}},
                                {"estimated_input_tokens": 40, "model_invocations": 0}],
                        findings=[{"severity": "high", "relevant_code": "private"}, {"message": "secret"}])
        cached = raw(0, cache_hit=True, estimated_input_tokens=77)
        self.observe(1, first, "cursor")
        self.observe(2, first, "codex")
        self.observe(2, first, "codex", completed)
        self.observe(3, first, "codex", completed)  # The same attempt again, as a replay: it records nothing more.
        self.observe(3, (self.project, 3, 82), "codex")
        self.observe(3, (self.project, 3, 82), "codex", cached)
        self.observe(5, (self.project, 4, 89), "cursor")
        self.observe(5, (self.project, 4, 89), "cursor", cached)
        self.observe(3, ("gitlab/gitlab.com/acme/other", 3, 81), "codex")
        self.observe(3, ("gitlab/gitlab.com/acme/other", 3, 81), "codex", cached)
        report = self.report()
        row, other = report["repositories"]
        self.assertEqual((row["reviews"], row["changes"], row["finding_outcomes"]), (2, 1, None))
        self.assertEqual((other["reviews"], other["changes"]), (1, 1))
        codex, cursor = row["providers"]
        self.assertEqual((codex["model_calls"], codex["estimated_input_tokens"], codex["cache_hits"]), (1, 77, 1))
        self.assertEqual(codex["provider_tokens"], {"input": 90, "output": 3})
        self.assertEqual((codex["severity"]["unknown"], codex["severity"]["high"]), (1, 1))
        self.assertEqual((cursor["incomplete_attempts"], cursor["model_calls"]), (1, 0))
        self.assertNotIn(b"private", self.queue.read_bytes())
        self.assertNotIn(b"secret", self.queue.read_bytes())

    def test_proposed_guidance_calls_contribute_to_estimates_and_usage_coverage(self):
        decisive = {"estimated_input_tokens": 100, "model_invocations": 1,
                    "model_usage": {"input_tokens": 90, "output_tokens": 3}}
        advisory = {"estimated_input_tokens": 60, "model_invocations": 1}
        for number, state, row, billed, estimate, missing in (
            (1, "completed", dict(advisory, model_usage={"input_tokens": 55, "output_tokens": 2}),
             {"input_tokens": 145, "output_tokens": 5}, 160, 0),
            (2, "failed", advisory, decisive["model_usage"], 160, 1),
            (3, "completed", dict(advisory, model_invocations=0, state="cached"), decisive["model_usage"], 100, 0),
            (4, "skipped", None, decisive["model_usage"], 100, 0),
        ):
            with self.subTest(state=state, pass_row=row):
                # Give each receipt its own project so the public report keeps the totals separate.
                request = (f"{self.project}-{number}", 3, 81)
                guidance = {"state": state}
                if row is not None:
                    guidance["pass"] = row
                calls = 1 + (row["model_invocations"] if row is not None else 0)
                result = raw(0, model_invocations=calls, model_usage=billed, estimated_input_tokens=100,
                             passes=[decisive], proposed_guidance=guidance)
                self.observe(2, request, "codex")
                self.observe(2, request, "codex", result)
                repository = next(row for row in self.report()["repositories"] if row["project"] == request[0])
                provider = repository["providers"][0]
                self.assertEqual((provider["model_calls"], provider["estimated_input_tokens"],
                                  provider["provider_usage_missing"]), (calls, estimate, missing))
                self.assertEqual(provider["provider_tokens"],
                                 {"input": billed["input_tokens"], "output": billed["output_tokens"]})

    def test_finding_outcomes_are_derived_from_the_finding_ledger(self):
        self.observe(2, (self.project, 3, 81), "cursor")
        self.observe(3, (self.project, 3, 82), "codex")
        address = "https://github.com/acme/app/pull/3"
        anchors = {"src/app.py": {1: "import os\n", 2: "value = compute()\n", 3: "print(value)\n"}}
        finding = {"path": "src/app.py", "line": 2, "end_line": 2, "title": "Unchecked", "message": "It can fail."}
        other = dict(finding, title="Other", message="Another defect.")
        with patch.dict("os.environ", {"REVIEW_STATE_DIR": str(self.state)}):
            outcomes.commit(self.state, outcomes.publication_plan(address, "a" * 40, [finding, other], anchors,
                                                                  {"src/app.py"}, seen=1.0))
            outcomes.commit(self.state, outcomes.publication_plan(address, "b" * 40, [finding], anchors,
                                                                  {"src/app.py"}, seen=2.0))
        # The first sighting is repeated at the second head; the other finding and the newest sighting are open.
        self.assertEqual(self.report()["repositories"][0]["finding_outcomes"], {"open": 2, "repeated": 1})

    def test_unsupported_finding_ledger_reports_no_outcomes(self):
        self.observe(2, (self.project, 3, 81), "cursor")
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db, db:
            db.execute("CREATE TABLE findings (project)")
        self.assertIsNone(self.report()["repositories"][0]["finding_outcomes"])

    def test_pre_install_publication_retry_is_not_backdated_to_the_replay_day(self):
        args = self.started(24, 81)
        with patch.object(cli, "execute", return_value=(raw(1, {"input_tokens": 88}), 0)), \
             patch.object(cli, "publish"), patch.object(cli.forge_status, "outcome"):
            cli.run_request(args)
        self.assertEqual(self.report()["repositories"], [])

    def test_usage_settles_with_the_saved_publication_and_a_replay_does_not_repeat_it(self):
        args = self.started()
        with patch.object(usage, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 2, tzinfo=timezone.utc)
            self.assertIsNone(cli.claim_head(args, "a" * 40, provider=lambda: "codex"))
        result = raw(1, {"input_tokens": 81, "output_tokens": 4})
        stopped = cli.Stopped("stopped by its supervisor")
        with patch.object(cli, "execute", return_value=(result, 0)), patch.object(cli, "publish", side_effect=stopped):
            with self.assertRaises(cli.Stopped):
                cli.run_request(args)
        # The stop came after the prepared publication was saved, so its usage is already settled with it.
        saved = self.prepared()
        self.assertIsNotNone(saved)
        scope = self.report()["repositories"][0]["providers"][0]
        self.assertEqual((scope["model_calls"], scope["incomplete_attempts"], scope["provider_tokens"]["input"]),
                         (1, 0, 81))
        # The restarted child claims the same row and finds the prepared result.
        again = cli.parser().parse_args(["--change", "acme/app#3", "--post", "--queue", str(self.queue),
                                         "--request", self.project, "3", "81"])
        again.own_row = True
        self.assertEqual(cli.claim_head(again, "a" * 40, provider=lambda: "codex"), saved)
        self.assertFalse(hasattr(again, "usage_attempt"))
        with patch.object(cli, "execute", return_value=tuple(json.loads(saved))), \
             patch.object(cli, "publish"), patch.object(cli.forge_status, "outcome"):
            cli.run_request(again)
        scope = self.report()["repositories"][0]
        self.assertEqual((scope["reviews"], scope["providers"][0]["model_calls"]), (1, 1))
        # Nothing is kept outside the queue: no ledger file and no spool of deferred results.
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), [usage.NAME])

    def test_replay_posts_without_touching_usage(self):
        args = self.started()
        cli.claim_head(args, "a" * 40, provider=lambda: "codex")
        with patch.object(cli, "execute", return_value=(raw(1, {"input_tokens": 81}), 0)), \
             patch.object(cli, "publish", side_effect=cli.Stopped("stopped")):
            with self.assertRaises(cli.Stopped):
                cli.run_request(args)
        saved = self.prepared()
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("DROP TABLE review_attempts")  # A queue rebuilt without the usage schema.
        again = cli.parser().parse_args(["--change", "acme/app#3", "--post", "--queue", str(self.queue),
                                         "--request", self.project, "3", "81"])
        again.own_row = True
        def unset():
            raise ValueError("Choose cursor, claude, or codex")  # The setting changed before the restart.

        self.assertEqual(cli.claim_head(again, "a" * 40, provider=unset), saved)
        with patch.object(cli, "execute", return_value=tuple(json.loads(saved))), \
             patch.object(cli, "publish") as publish, patch.object(cli.forge_status, "outcome"):
            cli.run_request(again)
        publish.assert_called_once()
        self.assertNotIn("usage_attempt", json.loads(saved)[0])

    def test_a_non_posting_review_survives_a_refused_usage_write(self):
        args = self.started()
        args.post = False
        cli.claim_head(args, "a" * 40, provider=lambda: "codex")
        with patch.object(cli, "execute", return_value=(raw(1, {"input_tokens": 81}), 0)), \
             patch.object(usage, "record", side_effect=sqlite3.OperationalError("database is locked")), \
             patch.object(cli.forge_status, "outcome"), patch("sys.stderr"):
            report, _ = cli.run_request(args)
        self.assertEqual(report["model_invocations"], 1)

    def test_a_refused_publication_write_saves_neither_the_publication_nor_its_usage(self):
        args = self.started()
        args.inline_comments = True
        cli.claim_head(args, "a" * 40, provider=lambda: "codex")
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("UPDATE requests SET attempts=1")
            db.execute("""CREATE TRIGGER refuse BEFORE UPDATE OF prepared ON requests
                WHEN NEW.prepared IS NOT NULL BEGIN SELECT RAISE(ABORT, 'refused'); END""")
        first = raw(1, {"input_tokens": 81})
        second = dict(first, head="b" * 40)
        with patch.object(cli, "execute", side_effect=[(first, 0), (second, 0)]) as execute, \
             patch.object(cli, "open_change", return_value=(None, {"headSha": second["head"]})) as read_head, \
             patch.object(cli, "publish") as publish:
            report, code = cli.run_request(args)
        self.assertEqual((report["publication"], code, report["model_invocations"]), ("failed", 2, 1))
        self.assertIn("refused", report["publication_error"])
        self.assertEqual(report["publication_failure_stage"], "queue")
        execute.assert_called_once_with(args)
        read_head.assert_not_called()
        publish.assert_not_called()
        self.assertIsNone(self.prepared())
        scope = usage.report(self.state, date(2000, 1, 1), date(2100, 1, 1))["repositories"][0]["providers"][0]
        self.assertEqual(scope["incomplete_attempts"], 1)

    def test_a_usage_table_rejecting_admission_does_not_block_the_claim(self):
        # Invariant: usage bookkeeping never blocks a claim, a run, a publication or a replay.
        args = self.started()
        with closing(sqlite3.connect(self.queue)) as db, db:
            usage.create(db)
            db.execute("""CREATE TRIGGER refuse BEFORE INSERT ON review_attempts
                BEGIN SELECT RAISE(ABORT, 'refused'); END""")
        self.assertIsNone(cli.claim_head(args, "a" * 40, provider=lambda: "codex"))
        self.assertFalse(hasattr(args, "usage_attempt"))
        with closing(sqlite3.connect(self.queue)) as db:
            self.assertEqual(db.execute("SELECT head FROM requests").fetchone()[0], "a" * 40)
        with patch.object(cli, "execute", return_value=(raw(1, {"input_tokens": 81}), 0)), \
             patch.object(cli, "publish") as publish, patch.object(cli.forge_status, "outcome"):
            cli.run_request(args)
        publish.assert_called_once()
        self.assertIsNotNone(self.prepared())

    def test_an_invalid_provider_setting_does_not_undo_the_claim(self):
        args = self.started()

        def unset():
            raise ValueError("Choose cursor, claude, or codex")

        self.assertIsNone(cli.claim_head(args, "a" * 40, provider=unset))
        self.assertFalse(hasattr(args, "usage_attempt"))
        with closing(sqlite3.connect(self.queue)) as db:
            self.assertEqual(db.execute("SELECT head FROM requests").fetchone()[0], "a" * 40)

    def test_a_usage_table_lost_mid_run_does_not_block_the_publication(self):
        args = self.started()
        cli.claim_head(args, "a" * 40, provider=lambda: "codex")
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("DROP TABLE review_attempts")
        with patch.object(cli, "execute", return_value=(raw(1, {"input_tokens": 81}), 0)), \
             patch.object(cli, "publish") as publish, patch.object(cli.forge_status, "outcome"):
            cli.run_request(args)
        publish.assert_called_once()
        self.assertIsNotNone(self.prepared())

    def test_a_transaction_ended_by_a_usage_error_reports_that_error(self):
        class Ended:
            def execute(self, statement):
                if statement.startswith("ROLLBACK"):
                    raise sqlite3.OperationalError("no such savepoint: usage")

        def full():
            raise sqlite3.OperationalError("database or disk is full")

        with self.assertRaisesRegex(usage.TransactionEnded, "disk is full") as raised:
            usage.isolated(Ended(), full, "unused")
        self.assertIsInstance(raised.exception.__cause__, sqlite3.OperationalError)

    def full_usage_table(self, event):
        # SQLITE_FULL can end the whole transaction; RAISE(ROLLBACK) makes SQLite do exactly that.
        with closing(sqlite3.connect(self.queue)) as db, db:
            usage.create(db)
            db.execute(f"""CREATE TRIGGER full BEFORE {event} ON review_attempts
                BEGIN SELECT RAISE(ROLLBACK, 'database or disk is full'); END""")

    def test_a_usage_write_that_ends_the_claim_transaction_is_retried_without_usage(self):
        args = self.started()
        self.full_usage_table("INSERT")
        with patch("sys.stderr"):
            self.assertIsNone(cli.claim_head(args, "a" * 40, provider=lambda: "codex"))
        self.assertFalse(hasattr(args, "usage_attempt"))
        with closing(sqlite3.connect(self.queue)) as db:
            self.assertEqual(db.execute("SELECT head FROM requests").fetchone()[0], "a" * 40)

    def test_a_usage_write_that_ends_the_publication_transaction_is_retried_without_usage(self):
        args = self.started()
        cli.claim_head(args, "a" * 40, provider=lambda: "codex")
        self.full_usage_table("UPDATE")
        with patch.object(cli, "execute", return_value=(raw(1, {"input_tokens": 81}), 0)), \
             patch.object(cli, "publish") as publish, patch.object(cli.forge_status, "outcome"), patch("sys.stderr"):
            cli.run_request(args)
        publish.assert_called_once()
        self.assertIsNotNone(self.prepared())
        # The retry saved the publication without usage, so the attempt stays incomplete.
        scope = usage.report(self.state, date(2000, 1, 1), date(2100, 1, 1))["repositories"][0]["providers"][0]
        self.assertEqual((scope["incomplete_attempts"], scope["model_calls"]), (1, 0))

    def test_a_non_posting_review_survives_an_unopenable_queue_path(self):
        args = self.started()
        args.post = False
        cli.claim_head(args, "a" * 40, provider=lambda: "codex")
        with patch.object(cli, "execute", return_value=(raw(1, {"input_tokens": 81}), 0)), \
             patch.object(cli, "open_queue", side_effect=RuntimeError("Symlink loop")), \
             patch.object(cli.forge_status, "outcome"), patch("sys.stderr"):
            report, _ = cli.run_request(args)
        self.assertEqual(report["model_invocations"], 1)

    def test_help_answer_is_not_an_execution(self):
        args = self.started()
        cli.claim_head(args, "a" * 40)
        self.assertFalse(hasattr(args, "usage_attempt"))
        self.assertFalse(self.report()["ledger_available"])

    def test_queue_restart_keeps_each_attempt_in_its_own_date_range(self):
        request = (self.project, 3, 81)
        self.observe(1, request, "cursor")
        self.observe(2, request, "cursor")
        self.observe(3, request, "cursor", raw(1, {"input_tokens": 88}))
        first = usage.report(self.state, date(2026, 11, 1), date(2026, 11, 2))["repositories"][0]["providers"][0]
        second = usage.report(self.state, date(2026, 11, 2), date(2026, 11, 3))["repositories"][0]["providers"][0]
        self.assertEqual((first["model_calls"], first["incomplete_attempts"]), (0, 1))
        self.assertEqual((second["model_calls"], second["provider_tokens"]["input"]), (1, 88))
        report = self.report()["repositories"][0]
        self.assertEqual((report["reviews"], report["providers"][0]["reviews"]), (1, 1))

    def test_queue_without_usage_schema_reads_as_unavailable(self):
        poll.Jobs(self.state)
        output = self.report()
        self.assertEqual(output["repositories"], [])
        self.assertFalse(output["ledger_available"])

    def test_initialized_empty_ledger_is_available(self):
        self.observe(9, (self.project, 3, 81), "cursor")
        output = self.report()
        self.assertEqual(output["repositories"], [])
        self.assertTrue(output["ledger_available"])

    def test_misshapen_ledger_row_counts_as_incomplete(self):
        self.observe(2, (self.project, 3, 81), "codex")
        with closing(sqlite3.connect(self.state / usage.NAME)) as db, db:
            db.execute("INSERT INTO review_attempts VALUES ('a', ?, 3, 82, 'codex', '2026-11-02', '{}')", (self.project,))
            db.execute("INSERT INTO review_attempts VALUES ('b', ?, 3, 83, 'codex', '2026-11-02', 'None')", (self.project,))
        row = self.report()["repositories"][0]["providers"][0]
        self.assertEqual((row["reviews"], row["incomplete_attempts"]), (3, 3))

    def retried_pass(self, *attempts):
        """A pass row exactly as cli.run_pass records an interrupted attempt and its retry."""
        outcomes = iter(attempts)

        def attempt(row, *_, **__):
            state, invocations, usage_sample = next(outcomes)
            row.update(state=state, model_invocations=invocations)
            if usage_sample is not None:
                row["model_usage"] = usage_sample
            return ({"findings": []}, None, False) if state != "failed" else (None, "timed out", True)

        row = {"estimated_input_tokens": 50}
        with patch.object(attempt_module, "run_attempt", side_effect=attempt):
            cli.run_pass(row, "prompt", {}, None, None, cap=1, timeout=1, retry_head=lambda: "admitted", remaining=100)
        return row

    def summarize(self, row):
        report = raw(row["model_invocations"], row.get("model_usage"), passes=[row],
                     estimated_input_tokens=row["estimated_input_tokens"])
        return json.loads(usage.summary(report))

    def test_retry_after_an_unreported_call_is_accounted_per_attempt(self):
        both = {"input_tokens": 15, "output_tokens": 2}
        value = self.summarize(self.retried_pass(("failed", 1, None), ("called", 1, both)))
        self.assertEqual((value["calls"], value["estimate"], value["missing_usage"]), (2, 100, True))

    def test_retry_with_both_attempts_reported_has_complete_usage(self):
        value = self.summarize(self.retried_pass(("failed", 1, {"input_tokens": 10, "output_tokens": 1}),
                                                 ("called", 1, {"input_tokens": 15, "output_tokens": 2})))
        self.assertEqual((value["calls"], value["estimate"], value["missing_usage"]), (2, 100, False))
        self.assertEqual(value["tokens"], {"input": 25, "output": 3})

    def test_retry_after_a_partially_reported_call_is_missing_usage(self):
        value = self.summarize(self.retried_pass(("failed", 1, {"input_tokens": 10}),
                                                 ("called", 1, {"input_tokens": 15, "output_tokens": 2})))
        self.assertEqual((value["calls"], value["estimate"], value["missing_usage"]), (2, 100, True))

    def test_retry_answered_from_cache_reserves_only_the_first_attempt(self):
        value = self.summarize(self.retried_pass(("failed", 1, {"input_tokens": 10, "output_tokens": 1}),
                                                 ("cached", 0, None)))
        self.assertEqual((value["calls"], value["estimate"], value["missing_usage"]), (1, 50, False))

    def test_unknown_call_count_keeps_the_pass_reservations(self):
        value = json.loads(usage.summary(raw(None, passes=[{"estimated_input_tokens": 60, "model_invocations": 1}])))
        self.assertEqual((value["calls"], value["estimate"], value["missing_usage"]), (None, 60, True))
        self.assertTrue(usage.well_formed(value))

    def test_unexpected_report_shape_does_not_block_publication(self):
        request = (self.project, 3, 81)
        self.observe(2, request, "codex")
        self.observe(2, request, "codex", raw(1, findings=[None]))
        self.assertEqual(self.report()["repositories"][0]["providers"][0]["incomplete_attempts"], 1)

    def test_symlinked_queue_is_read_where_the_reviewer_wrote_it(self):
        volume = tempfile.TemporaryDirectory()
        self.addCleanup(volume.cleanup)
        target = Path(volume.name) / usage.NAME
        self.queue = target
        self.observe(2, (self.project, 3, 81), "codex")
        self.observe(2, (self.project, 3, 81), "codex", raw(1, {"input_tokens": 9, "output_tokens": 1}))
        (self.state / usage.NAME).symlink_to(target)
        output = self.report()
        self.assertTrue(output["ledger_available"])
        self.assertEqual(output["repositories"][0]["providers"][0]["model_calls"], 1)

    def test_queue_path_that_is_not_a_regular_file_is_unavailable(self):
        (self.state / usage.NAME).mkdir()
        self.assertFalse(self.report()["ledger_available"])
        (self.state / usage.NAME).rmdir()
        (self.state / usage.NAME).symlink_to(self.state / "missing")
        self.assertFalse(self.report()["ledger_available"])
        (self.state / usage.NAME).unlink()
        (self.state / usage.NAME).symlink_to(self.state / "loop")
        (self.state / "loop").symlink_to(self.state / usage.NAME)
        self.assertFalse(self.report()["ledger_available"])

    def test_missing_ledger_is_reported_without_creating_a_file(self):
        output = self.report()
        self.assertEqual(output["repositories"], [])
        self.assertFalse(output["ledger_available"])
        self.assertFalse(self.queue.exists())


if __name__ == "__main__":
    unittest.main()
