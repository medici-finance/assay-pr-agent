from contextlib import closing
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import cli, usage


class ReviewUsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.project = "github/github.com/acme/app"
        self.attempts = {}

    def observe(self, day, request, provider, value=None):
        with patch.object(usage, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, day, tzinfo=timezone.utc)
            if value is None:
                self.attempts[request, provider] = usage.start(self.state, request, provider)
            else:
                usage.finish(self.state, request, provider, self.attempts[request, provider], value)

    def report(self):
        return usage.report(self.state, date(2026, 11, 1), date(2026, 11, 5))

    def test_provider_totals_distinguish_replays_cache_and_incomplete_attempts(self):
        first = (self.project, 3, 81)
        completed = {
            "receipt": {"model_calls": 1, "usage": {"input": 90, "output": 3}},
            "passes": [{"estimated_input_tokens": 77, "model_invocations": 1, "model_usage": {"input_tokens": 90}},
                       {"estimated_input_tokens": 40, "model_invocations": 0}],
            "findings": [{"severity": "high", "relevant_code": "private"}, {"message": "secret"}],
        }
        cached = {
            "receipt": {"model_calls": 0, "usage": {}}, "cache_hit": True,
            "estimated_input_tokens": 77, "findings": [],
        }
        self.observe(1, first, "cursor")
        self.observe(2, first, "codex")
        self.observe(2, first, "codex", completed)
        self.observe(3, first, "codex", completed)
        self.observe(3, (self.project, 3, 82), "codex")
        self.observe(3, (self.project, 3, 82), "codex", cached)
        self.observe(5, (self.project, 4, 89), "cursor")
        self.observe(5, (self.project, 4, 89), "cursor", cached)
        self.observe(3, ("gitlab/gitlab.com/acme/other", 3, 81), "codex")
        self.observe(3, ("gitlab/gitlab.com/acme/other", 3, 81), "codex", cached)
        report = self.report()
        row, other = report["repositories"]
        self.assertEqual((row["reviews"], row["changes"], row["confirmed_dispositions"]), (2, 1, None))
        self.assertEqual((other["reviews"], other["changes"]), (1, 1))
        codex, cursor = row["providers"]
        self.assertEqual((codex["model_calls"], codex["estimated_input_tokens"], codex["cache_hits"]), (1, 77, 1))
        self.assertEqual(codex["provider_tokens"], {"input": 90, "output": 3})
        self.assertEqual((codex["severity"]["unknown"], codex["severity"]["high"]), (1, 1))
        self.assertEqual((cursor["incomplete_attempts"], cursor["model_calls"]), (1, 0))
        self.assertNotIn(b"private", (self.state / usage.NAME).read_bytes())
        self.assertNotIn(b"secret", (self.state / usage.NAME).read_bytes())

    def test_current_dispositions_are_counted_once_and_stale_confirmations_are_excluded(self):
        self.observe(2, (self.project, 3, 81), "cursor")
        self.observe(3, (self.project, 3, 82), "codex")
        address = "https://github.com/acme/app/pull"
        with closing(sqlite3.connect(self.state / "outcomes.sqlite3")) as db, db:
            db.execute("CREATE TABLE findings (project,number,thread,head,status)")
            db.execute("CREATE TABLE finding_dispositions (project,number,thread,head,disposition)")
            db.executemany("INSERT INTO findings VALUES (?,?,?,?,?)",
                           [(address, 3, "first", "sha", "open"),
                            (address, 3, "second", "new-sha", "open"),
                            (address, 3, "third", "sha", "open")])
            db.executemany("INSERT INTO finding_dispositions VALUES (?,?,?,?,?)",
                           [(address, 3, "first", "sha", "fixed"),
                            (address, 3, "second", "old-sha", "fixed"),
                            (address, 3, "third", "sha", "dismissed"),
                            (address, 3, "first", "sha", "fixed")])
        self.assertEqual(self.report()["repositories"][0]["confirmed_dispositions"], {"fixed": 1, "dismissed": 1})

    def test_pre_install_publication_retry_is_not_backdated_to_the_replay_day(self):
        args = cli.parser().parse_args(["--change", "acme/app#24", "--post", "--queue", str(self.state / "requests.sqlite3"),
                                        "--request", self.project, "24", "81"])
        completed = dict(provider="cursor", state="reviewed", head="a"*40, cursor_invocations=1,
                         cursor_usage={"input_tokens": 88}, estimated_input_tokens=70, max_input_tokens=100,
                         cache_hit=False, checks=[], findings=[])
        with patch.object(cli, "execute", return_value=(completed, 0)), \
             patch.object(cli, "prepare_publication"), patch.object(cli, "publish"), \
             patch.object(cli.forge_status, "outcome"):
            cli.run_request(args)
        self.assertEqual(self.report()["repositories"], [])

    def test_accounting_can_finish_after_a_transient_lock_at_admission(self):
        request = (self.project, 3, 81)
        with patch.object(usage, "ledger", side_effect=sqlite3.OperationalError("busy")):
            self.observe(2, request, "cursor")
        self.observe(3, request, "cursor", {"receipt": {"model_calls": 1, "usage": {"input": 88}},
                                           "estimated_input_tokens": 70, "findings": []})
        row = usage.report(self.state, date(2026, 11, 2), date(2026, 11, 3))["repositories"][0]["providers"][0]
        self.assertEqual((row["model_calls"], row["provider_usage_missing"]), (1, 1))

    def test_completed_execution_is_accounted_even_if_preparing_publication_fails(self):
        request = (self.project, 3, 81)
        self.observe(2, request, "codex")
        args = cli.parser().parse_args(["--change", "acme/app#3", "--post", "--queue", str(self.state / "requests.sqlite3"),
                                        "--request", self.project, "3", "81"])
        args.usage_attempt = self.attempts[request, "codex"]
        raw = dict(provider="codex", state="reviewed", head="a"*40, cursor_invocations=1,
                   cursor_usage={"input_tokens": 81, "output_tokens": 4}, estimated_input_tokens=70,
                   max_input_tokens=100, cache_hit=False, checks=[], findings=[])

        def fail_preparation(_, prepared, status):
            self.assertEqual((prepared["cursor_invocations"], status), (1, 0))
            self.assertNotIn("model_invocations", prepared)
            raise cli.ReviewError("busy")

        with patch.object(cli, "execute", return_value=(raw, 0)), \
             patch.object(cli, "prepare_publication", side_effect=fail_preparation):
            with self.assertRaisesRegex(cli.ReviewError, "busy"):
                cli.run_request(args)
        scope = self.report()["repositories"][0]["providers"][0]
        self.assertEqual((scope["model_calls"], scope["provider_tokens"]["input"]), (1, 81))

    def test_queue_restart_keeps_each_attempt_in_its_own_date_range(self):
        request = (self.project, 3, 81)
        self.observe(1, request, "cursor")
        self.observe(2, request, "cursor")
        self.observe(3, request, "cursor", {"receipt": {"model_calls": 1, "usage": {"input": 88}},
                                           "estimated_input_tokens": 70, "findings": []})
        first = usage.report(self.state, date(2026, 11, 1), date(2026, 11, 2))["repositories"][0]["providers"][0]
        second = usage.report(self.state, date(2026, 11, 2), date(2026, 11, 3))["repositories"][0]["providers"][0]
        self.assertEqual((first["model_calls"], first["incomplete_attempts"]), (0, 1))
        self.assertEqual((second["model_calls"], second["provider_tokens"]["input"]), (1, 88))
        report = self.report()["repositories"][0]
        self.assertEqual((report["reviews"], report["providers"][0]["reviews"]), (1, 1))

    def test_partially_initialized_ledger_reads_as_empty(self):
        (self.state / usage.NAME).touch()
        output = self.report()
        self.assertEqual(output["repositories"], [])
        self.assertFalse(output["ledger_available"])

    def test_initialized_empty_ledger_is_available(self):
        self.observe(9, (self.project, 3, 81), "cursor")
        output = self.report()
        self.assertEqual(output["repositories"], [])
        self.assertTrue(output["ledger_available"])

    def test_result_refused_by_a_locked_ledger_settles_on_the_next_write(self):
        request = (self.project, 3, 81)
        self.observe(2, request, "codex")
        with patch.object(usage, "ledger", side_effect=sqlite3.OperationalError("database is locked")):
            self.observe(2, request, "codex", {"receipt": {"model_calls": 1, "usage": {"input": 88, "output": 2}},
                                               "estimated_input_tokens": 70, "findings": [{"severity": "low"}]})
        pending = list((self.state / usage.PENDING).iterdir())
        self.assertEqual(len(pending), 1)
        self.assertNotIn(b"secret", pending[0].read_bytes())
        before = self.report()
        self.assertEqual((before["repositories"][0]["providers"][0]["incomplete_attempts"],
                          before["deferred_results"]), (1, 1))
        self.observe(4, (self.project, 5, 90), "cursor")
        codex = next(row for row in self.report()["repositories"][0]["providers"] if row["provider"] == "codex")
        self.assertEqual((codex["model_calls"], codex["incomplete_attempts"], codex["severity"]["low"]), (1, 0, 1))
        self.assertEqual(list((self.state / usage.PENDING).iterdir()), [])
        self.assertEqual(self.report()["deferred_results"], 0)

    def test_malformed_deferred_result_does_not_stop_later_accounting(self):
        directory = self.state / usage.PENDING
        directory.mkdir()
        (directory / "bad.json").write_text('{"attempt": "x", "admitted": "2026-11-02", "provider": "codex", '
                                            '"request": ["p", 99999999999999999999999, 1], "result": "{}"}')
        (directory / "worse.json").write_text('{"attempt": "y"')
        request = (self.project, 3, 81)
        self.observe(2, request, "codex")
        self.observe(2, request, "codex", {"receipt": {"model_calls": 0, "usage": {}}, "findings": []})
        output = self.report()
        row = output["repositories"][0]["providers"][0]
        self.assertEqual((row["incomplete_attempts"], row["reviews"]), (0, 1))
        self.assertEqual(output["deferred_results"], 0)
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["bad.rejected", "worse.rejected"])

    def test_settled_file_that_cannot_be_removed_does_not_defer_a_recorded_result(self):
        request, later = (self.project, 3, 81), (self.project, 4, 90)
        self.observe(2, request, "codex")
        self.observe(3, later, "codex")
        with patch.object(usage, "ledger", side_effect=sqlite3.OperationalError("database is locked")):
            self.observe(2, request, "codex", {"receipt": {"model_calls": 0, "usage": {}}, "findings": []})
        with patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            self.observe(3, later, "codex", {"receipt": {"model_calls": 0, "usage": {}}, "findings": []})
        self.assertEqual(self.report()["deferred_results"], 1)
        self.observe(4, (self.project, 5, 91), "cursor")
        output = self.report()
        self.assertEqual(output["deferred_results"], 0)
        codex = next(row for row in output["repositories"][0]["providers"] if row["provider"] == "codex")
        self.assertEqual(codex["incomplete_attempts"], 0)

    def test_transient_read_failure_keeps_a_deferred_result_pending(self):
        request = (self.project, 3, 81)
        self.observe(2, request, "codex")
        with patch.object(usage, "ledger", side_effect=sqlite3.OperationalError("database is locked")):
            self.observe(2, request, "codex", {"receipt": {"model_calls": 0, "usage": {}}, "findings": []})
        with patch.object(Path, "read_bytes", side_effect=OSError("busy")):
            self.observe(3, (self.project, 5, 90), "cursor")
        self.assertEqual(self.report()["deferred_results"], 1)
        self.observe(3, (self.project, 5, 91), "cursor")
        self.assertEqual(self.report()["deferred_results"], 0)

    def test_undecodable_or_misshapen_deferred_results_are_set_aside(self):
        directory = self.state / usage.PENDING
        directory.mkdir()
        (directory / "binary.json").write_bytes(b"\xff\xfe{")
        (directory / "deep.json").write_text("[" * 100000)
        (directory / "shape.json").write_text('{"attempt": "z", "admitted": "2026-11-02", "provider": "codex", '
                                             '"request": ["%s", 3, 80], "result": "{}"}' % self.project)
        self.observe(2, (self.project, 3, 81), "codex")
        self.assertEqual(sorted(path.suffix for path in directory.iterdir()), [".rejected"] * 3)
        self.assertEqual(self.report()["repositories"][0]["reviews"], 1)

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
        with patch.object(cli, "run_attempt", side_effect=attempt):
            cli.run_pass(row, "prompt", {}, None, None, cap=1, timeout=1, retry_head=lambda: "admitted", remaining=100)
        return row

    def summarize(self, row):
        report = {"passes": [row], "findings": [], "model_invocations": row["model_invocations"],
                  "model_usage": row.get("model_usage"), "cursor_invocations": 0, "checks": [],
                  "estimated_input_tokens": row["estimated_input_tokens"], "max_input_tokens": 1000, "cache_hit": False, "state": "reviewed"}
        report["receipt"] = cli.receipt.build(report)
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

    def test_interrupted_deferral_is_counted(self):
        (self.state / usage.PENDING).mkdir()
        (self.state / usage.PENDING / ("a" * 32 + ".tmp")).write_text("{")
        self.assertEqual(self.report()["deferred_results"], 1)

    def test_retry_answered_from_cache_reserves_only_the_first_attempt(self):
        value = self.summarize(self.retried_pass(("failed", 1, {"input_tokens": 10, "output_tokens": 1}),
                                                 ("cached", 0, None)))
        self.assertEqual((value["calls"], value["estimate"], value["missing_usage"]), (1, 50, False))

    def test_unknown_call_count_keeps_the_pass_reservations(self):
        value = json.loads(usage.summary({
            "receipt": {"model_calls": None, "usage": {}}, "findings": [],
            "passes": [{"estimated_input_tokens": 60, "model_invocations": 1}]}))
        self.assertEqual((value["calls"], value["estimate"], value["missing_usage"]), (None, 60, True))
        self.assertTrue(usage.well_formed(value))

    def test_unexpected_report_shape_does_not_block_publication(self):
        request = (self.project, 3, 81)
        self.observe(2, request, "codex")
        self.observe(2, request, "codex", {"receipt": {"model_calls": 1, "usage": {}}, "findings": [None]})
        self.assertEqual(self.report()["repositories"][0]["providers"][0]["incomplete_attempts"], 1)

    def test_deferred_result_with_an_unsafe_identity_is_not_written(self):
        usage.defer(self.state, {"id": "../escape", "admitted": "2026-11-02"}, (self.project, 3, 81), "codex", "{}")
        self.assertFalse((self.state / usage.PENDING).exists())

    def test_missing_ledger_is_reported_without_creating_a_file(self):
        output = self.report()
        self.assertEqual(output["repositories"], [])
        self.assertFalse(output["ledger_available"])
        self.assertFalse((self.state / usage.NAME).exists())
