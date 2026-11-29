from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import usage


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
                usage.finish(self.state, request, provider, self.attempts.get((request, provider), "untracked"), value)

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
                            (address, 3, "third", "sha", "dismissed")])
        self.assertEqual(self.report()["repositories"][0]["confirmed_dispositions"], {"fixed": 1, "dismissed": 1})

    def test_pre_install_publication_retry_is_not_backdated_to_the_replay_day(self):
        completed = {"receipt": {"model_calls": 1, "usage": {"input": 88}},
                     "estimated_input_tokens": 70, "findings": []}
        self.observe(4, (self.project, 24, 81), "cursor", completed)
        self.assertEqual(self.report()["repositories"], [])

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
        self.assertEqual(self.report()["repositories"], [])

    def test_missing_ledger_is_reported_without_creating_a_file(self):
        output = self.report()
        self.assertEqual(output["repositories"], [])
        self.assertFalse(output["ledger_available"])
        self.assertFalse((self.state / usage.NAME).exists())
