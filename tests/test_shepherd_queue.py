from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr.config import project_from
from cursor_pr.poll import Jobs, cycle, private_result
from cursor_pr.shepherd_queue import ShepherdQueue


class ShepherdIntakeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.queue = ShepherdQueue(self.path / "handoff")
        self.jobs = Jobs(self.path)
        self.project = project_from(dict(provider="github", url="https://github.com/acme/demo",
                                         requester_ids=[42], checkout=temp.name))
        self.now = self.queue.activated(self.project.key) + timedelta(seconds=5)
        self.job = (self.project.key, 7, 91)
        self.head = "b" * 40

    def note(self, comment, body, **kwargs):
        now = self.now.isoformat()
        return dict(dict(databaseId=comment, authorId=42, authorType="User", body=body, createdAt=now, updatedAt=now,
                         url=f"{self.project.change_url(7)}#issuecomment-{comment}"), **kwargs)

    def poll(self, notes):
        if self.jobs.shepherd:
            self.jobs.shepherd.activated(self.project.key)
        with patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({7: notes}, True)):
            cycle({self.project.key: self.project}, self.path, self.jobs,
                  {self.project.key: self.now-timedelta(days=1)})

    def test_default_off_exact_actor_activation_and_stop_order(self):
        start = self.note(91, "/shepherd")
        self.poll([start])
        self.assertEqual(self.queue.active(), [])
        self.jobs.shepherd = self.queue
        old = (self.now-timedelta(days=1)).isoformat()
        self.poll([self.note(50, "/shepherd", createdAt=old, updatedAt=old), self.note(51, "/shepherd", authorId=41),
                   self.note(52, "/shepherd please"), self.note(53, "/shepherd", authorType="Bot"),
                   self.note(54, "/shepherd", updatedAt="edited")])
        self.assertEqual(self.queue.active(), [])
        self.poll([start])
        self.assertEqual(self.queue.active(), [self.job])
        self.assertEqual(self.queue.requester(self.job), 42)
        self.assertTrue(self.queue.reserve(self.job, 12, token_limit=20, attempt_limit=2))
        self.poll([self.note(92, "/shepherd"), start])
        self.assertEqual(self.queue.active(), [self.job])
        self.assertEqual(self.queue.usage(self.job), (1, 12))
        self.poll([self.note(93, "/shepherd stop\n\n---\n_Signed by a tool._"), start])
        self.jobs.shepherd = ShepherdQueue(self.path / "handoff")
        self.poll([start, self.note(92, "/shepherd")])
        self.assertIsNone(self.queue.requester(self.job))
        self.assertFalse(self.queue.reserve(self.job, 1, token_limit=20, attempt_limit=2))
        self.poll([self.note(94, "/shepherd")])
        self.assertEqual(self.queue.active(), [(self.project.key, 7, 94)])
        self.assertFalse(self.queue.finish(self.job, "ready"))
        self.assertIsNone(self.jobs.next())

    def test_projection_consumes_disabled_requests_and_preserves_public_review(self):
        self.jobs.shepherd = self.queue
        path = self.path / "settings.json"
        value = {"schema": 1, "revision": 1, "enabled": False}
        path.write_text(json.dumps(value))
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.path), SHEPHERD_SETTINGS_FILE=str(path)), patch("cursor_pr.poll.run_review", return_value=("reviewed", self.head)) as runner:
            self.poll([self.note(90, "/review"), self.note(91, "/shepherd")])
            runner.assert_called_once()
            self.assertEqual(self.queue.active(), [])
            path.write_text(json.dumps(value | {"revision": 2, "enabled": True, "max_input_tokens": 17}))
            self.poll([self.note(91, "/shepherd"), self.note(92, "/shepherd")])
            job = (self.project.key, 7, 92)
            self.assertEqual(self.queue.active(), [job])
            self.queue.request_review(job, self.head)
            runner.return_value = {"state": "reviewed", "head": self.head, "findings": []}
            self.poll([])
            self.assertEqual(runner.call_args.kwargs["private_budget"], 17)
            path.write_text(json.dumps(value | {"revision": 3, "enabled": True, "requester_ids": []}))
            self.poll([])
            self.assertEqual(self.queue.active(), [])
            self.assertEqual(self.queue.usage(job), (0, 17))

    def test_invalid_projection_preserves_public_review_and_honors_stop(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.path), SHEPHERD_SETTINGS_FILE=str(self.path / "missing.json")), \
             patch("cursor_pr.poll.run_review", return_value=("reviewed", self.head)) as runner:
            self.poll([self.note(92, "/review"), self.note(93, "/shepherd stop")])
        runner.assert_called_once()
        self.assertNotIn("private_head", runner.call_args.kwargs)
        self.assertEqual(self.queue.active(), [])
        self.assertEqual(self.queue.usage(self.job), (0, 0))

    def test_invalid_projection_still_applies_bootstrap_revocation(self):
        from dataclasses import replace
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.project = replace(self.project, requesters=frozenset({43}))
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.path), SHEPHERD_SETTINGS_FILE=str(self.path / "missing.json")), \
             patch("cursor_pr.poll.run_review") as runner:
            self.poll([])
        runner.assert_not_called()
        self.assertEqual(self.queue.active(), [])
        self.assertIsNone(self.queue.requester(self.job))

    def test_private_review_debit_holds_the_settings_revision_lock(self):
        import fcntl
        policy = self.path / "settings.json"
        policy.write_text(json.dumps({"schema": 1, "revision": 1, "enabled": True}))
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        held = []
        start = self.queue.start_review
        def debit(*args):
            descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(descriptor)
            return start(*args)
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.path), SHEPHERD_SETTINGS_FILE=str(policy)), \
             patch.object(self.queue, "start_review", side_effect=debit), \
             patch("cursor_pr.poll.run_review", return_value=dict(head=self.head, state="reviewed", findings=[])):
            self.poll([self.note(91, "/shepherd")])
        self.assertEqual(held, [True])

    def test_revocation_holds_the_settings_revision_lock(self):
        import fcntl
        policy = self.path / "settings.json"
        policy.write_text(json.dumps({"schema": 1, "revision": 1, "enabled": True}))
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        held = []
        apply = self.queue.reconcile
        def reconcile(*args):
            descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(descriptor)
            return apply(*args)
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.path), SHEPHERD_SETTINGS_FILE=str(policy)), \
             patch.object(self.queue, "reconcile", side_effect=reconcile), \
             patch("cursor_pr.poll.run_review", return_value="reviewed"):
            self.poll([])
        self.assertEqual(held, [True])
        self.assertEqual(self.queue.active(), [self.job])

    def test_command_intake_holds_the_settings_revision_lock(self):
        import fcntl
        policy = self.path / "settings.json"
        policy.write_text(json.dumps({"schema": 1, "revision": 1, "enabled": True}))
        self.jobs.shepherd = self.queue
        held = []
        apply = self.queue.commands
        def commands(*args, **kwargs):
            descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(descriptor)
            return apply(*args, **kwargs)
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.path), SHEPHERD_SETTINGS_FILE=str(policy)), \
             patch.object(self.queue, "commands", side_effect=commands):
            self.poll([self.note(91, "/shepherd")])
        self.assertEqual(held, [True])
        self.assertEqual(self.queue.active(), [self.job])

    def test_gitlab_visibility_and_failed_lookup_defer_start(self):
        self.project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/demo",
                                         requester_ids=[42], checkout=str(self.path)))
        self.jobs.shepherd = self.queue
        self.queue.activated(self.project.key)
        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=[None, self.now.timestamp(), OSError()]):
            with self.assertLogs("cursor_pr.discovery", level="ERROR"):
                self.poll([self.note(90, "/shepherd"), self.note(91, "/shepherd"), self.note(92, "/shepherd stop")])
        self.assertEqual(self.queue.active(), [])
        with patch("cursor_pr.discovery.exact_gitlab_time", return_value=self.now.timestamp()):
            self.poll([self.note(91, "/shepherd")])
        self.assertEqual(self.queue.active(), [(self.project.key, 7, 91)])

    def test_concurrent_reservations_and_restarted_review_never_repeat_spend(self):
        self.queue.commands(*self.job[:2], [(91, 42, "/shepherd")])
        with ThreadPoolExecutor(max_workers=4) as workers:
            result = list(workers.map(lambda _: self.queue.reserve(self.job, 4, token_limit=12, attempt_limit=2),
                                      range(8)))
        self.assertEqual(result.count(True), 2)
        self.assertTrue(self.queue.request_review(self.job, self.head))
        self.assertTrue(self.queue.start_review(self.job, self.head, 3, 12))
        self.assertFalse(self.queue.request_review(self.job, self.head))
        self.assertEqual(self.queue.usage(self.job), (2, 11))
        self.queue.interrupted()
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "interrupted")
        self.assertFalse(self.queue.start_review(self.job, self.head, 3, 12))
        new = "c" * 40
        self.queue.request_review(self.job, new)
        self.assertFalse(self.queue.start_review(self.job, new, 3, 12))
        self.assertEqual(self.queue.review_result(self.job, new)["state"], "over-budget")
        self.assertEqual(self.queue.usage(self.job), (2, 11))

    def test_internal_review_uses_existing_command_and_pinned_budget(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        report = dict(head=self.head, state="reviewed", checks=[], findings=[])
        with patch.dict(os.environ, {"REVIEW_MAX_INPUT_TOKENS": "123", "REVIEW_FORGE_STATUS": "1"}), \
             patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()) as command:
            self.poll([])
            self.poll([])
        command.assert_called_once()
        argv = command.call_args.args[0]
        self.assertNotIn("--post", argv)
        self.assertIn("--shepherd-evidence", argv)
        self.assertEqual(argv[argv.index("--expected-head") + 1], self.head)
        self.assertEqual(argv[argv.index("--max-input-tokens") + 1], "123")
        self.assertEqual(command.call_args.kwargs["env"]["REVIEW_FORGE_STATUS"], "0")
        self.assertEqual(self.queue.usage(self.job), (0, 123))
        self.assertEqual(self.queue.review_result(self.job, self.head),
                         dict(head=self.head, state="reviewed", findings=[], policy_findings=0))

    def test_receipt_retains_scanner_evidence_and_partial_coverage(self):
        evidence = dict(line=8, rule="lint", message="diagnostic")
        result = dict(head=self.head, state="reviewed", findings=[], checks=[], static_checks=[
            dict(path="demo", findings=[evidence])])
        def receipt(**overrides):
            return private_result(json.dumps(result | overrides), self.head)
        finding, = receipt()["findings"]
        self.assertEqual(finding["title"], "lint")
        self.assertEqual(finding["provenance"]["source"], "scanner")
        self.assertEqual(receipt(dropped=[{"reason": "unverified"}])["state"], "partial")
        self.assertEqual(receipt(head="c"*40)["state"], "failed")

    def test_model_quote_cannot_claim_the_independent_verifier_result(self):
        from cursor_pr.shepherd_evidence import corroborated
        finding = dict(path="src/service.go", line=8, end_line=8, title="nil", message="check nil",
                       evidence="verified", verification_status="confirmed")
        report = dict(head=self.head, state="reviewed", findings=[finding], checks=[])
        def found(**overrides):
            return private_result(json.dumps(report | overrides), self.head)["findings"][0]
        quote = found()
        self.assertEqual(quote["provenance"]["quote_match"], "verified")
        self.assertNotIn("verification", quote["provenance"])
        self.assertFalse(corroborated(quote, self.head, ""))
        self.assertFalse(corroborated(found(verification={"state": "filtered"}), self.head, ""))
        confirmation = found(verification={"state": "filtered"}, passes=[{"name": "verification", "state": "called"}])
        self.assertTrue(corroborated(confirmation, self.head, ""))
        self.assertFalse(corroborated(confirmation, "d" * 40, ""))

    def test_refuses_world_accessible_or_symlinked_queue(self):
        loose = self.path / "loose"
        loose.mkdir()
        loose.chmod(0o755)
        with self.assertRaises(ValueError):
            ShepherdQueue(loose)
        link = self.path / "linked"
        link.symlink_to(self.path / "handoff")
        with self.assertRaises(ValueError):
            ShepherdQueue(link)

    def test_stop_after_review_state_rebuild_and_terminal_review_race(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        self.assertTrue(self.queue.pending_reviews())
        with patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({7: [self.note(92, "/shepherd stop")]}, True)):
            cycle({self.project.key: self.project}, self.path, self.jobs,
                  {self.project.key: self.now + timedelta(days=1)})
        self.assertFalse(self.queue.start_review(self.job, self.head, 10, 100))
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "stopped")
        self.assertEqual(self.queue.usage(self.job), (0, 0))

    def test_revoked_requester_blocks_repairs_without_pending_reviews(self):
        from dataclasses import replace
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.project = replace(self.project, requesters=frozenset({43}))
        self.poll([self.note(92, "/shepherd", authorId=43)])
        self.assertIsNone(self.queue.requester(self.job))
        self.assertFalse(self.queue.reserve(self.job, 10, token_limit=100, attempt_limit=2))
        self.assertEqual(self.queue.requester((self.project.key, 7, 92)), 43)

    def test_public_queue_and_only_one_private_head_per_discovery(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        self.queue.request_review(self.job, "c" * 40)
        self.jobs.enqueue(*self.job)
        with patch("cursor_pr.poll.run_review", side_effect=[("reviewed", self.head), dict(head=self.head,state="reviewed",findings=[])]) as run:
            self.poll([])
        calls = run.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertNotIn("private_head", calls[0].kwargs)
        self.assertEqual(calls[1].kwargs["private_head"], self.head)
        self.assertIsNone(self.queue.review_result(self.job, "c"*40))

    def test_large_receipt_preserves_bounded_evidence(self):
        rows = [dict(path="x", line=i,end_line=i,title="issue",message="reason") for i in range(1, 102)]
        result = private_result(json.dumps(dict(head=self.head, state="reviewed", checks=[], findings=rows)), self.head)
        self.assertEqual(result["state"], "partial")
        provenance = {"source": "model", "head": self.head}
        self.assertEqual(result["findings"], [dict(item, provenance=provenance) for item in rows[:100]])
        self.assertEqual(result["omitted_findings"], 1)

    def test_timeout_keeps_interrupted_receipt(self):
        self.assertEqual(private_result(None, self.head), dict(state="interrupted", head=self.head, findings=[]))

    def test_skip_oversized_finding_before_counting_kept_findings(self):
        rows = [dict(path="x", line=1,end_line=1,title="issue",message="x" * 140000)]
        rows.extend(dict(path="x", line=i,end_line=i,title="issue", message="reason") for i in range(2, 102))
        result = private_result(json.dumps(dict(head=self.head, state="reviewed", checks=[], findings=rows)), self.head)
        provenance = {"source": "model", "head": self.head}
        self.assertEqual(result["findings"], [dict(item, provenance=provenance) for item in rows[1:]])
        self.assertEqual(result["omitted_findings"], 1)

    def test_handoff_cannot_expose_reviewer_state_by_mounting_its_parent(self):
        from test_poll_queue import poller
        state = self.path / "reviewer"
        state.mkdir(mode=0o700)
        for directory in (self.path, state, state / "cache"):
            with self.subTest(directory=directory), self.assertRaises(SystemExit) as stopped:
                poller(state, env={"SHEPHERD_STATE_DIR": str(directory)})
            self.assertEqual(stopped.exception.code, 2)
            self.assertFalse((directory / "shepherd.sqlite3").exists())

    def test_terminal_job_cannot_create_successful_review_receipt(self):
        self.queue.commands(*self.job[:2], [(91, 42, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        self.queue.finish(self.job, "ready")
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "superseded")

    def test_receipt_counts_upstream_and_local_omissions(self):
        finding = dict(path="x", line=1, end_line=1, title="issue", message="reason")
        for count in (99, 101):
            report = dict(head=self.head, state="reviewed", checks=[], omitted_findings=3, findings=[finding] * count)
            result = private_result(json.dumps(report), self.head)
            self.assertEqual(result["omitted_findings"], 3 + max(0, count-100))
            self.assertEqual(result["state"], "partial")

    def test_unavailable_handoff_preserves_public_review(self):
        self.jobs.shepherd = self.queue
        for i, method in enumerate(("reconcile", "commands", "pending_reviews")):
            with self.subTest(method=method), patch.object(self.queue, method, side_effect=sqlite3.OperationalError()), \
                 patch("cursor_pr.poll.run_review", return_value="reviewed") as run, self.assertLogs(level="ERROR"):
                self.poll([self.note(87+i, "/review"), self.note(91, "/shepherd")])
            run.assert_called_once()

    def test_failed_receipt_write_recovers_next_cycle_without_second_review(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        with patch("cursor_pr.poll.run_review", return_value=dict(head=self.head, state="reviewed", findings=[])) as run:
            with patch.object(self.queue, "reviewed", side_effect=sqlite3.OperationalError()), self.assertLogs(level="ERROR"):
                self.poll([])
            self.poll([])
        run.assert_called_once()
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "interrupted")

    def test_handoff_contention_on_startup_retries_while_public_reviews_run(self):
        self.jobs.shepherd_directory = self.path / "handoff"
        with patch("cursor_pr.poll.ShepherdQueue", side_effect=sqlite3.OperationalError("busy")), \
             patch("cursor_pr.poll.run_review", return_value="reviewed") as run, self.assertLogs(level="ERROR"):
            self.poll([self.note(90, "/review")])
        run.assert_called_once()
        self.poll([self.note(91, "/shepherd")])
        self.assertEqual(self.queue.active(), [self.job])

    def test_failed_stop_write_disallows_private_dispatch_that_cycle(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        notes = [self.note(92, "/shepherd stop")]
        with patch.object(self.queue, "commands", side_effect=sqlite3.OperationalError("busy")), \
             patch("cursor_pr.poll.run_review") as run, self.assertLogs(level="ERROR"):
            self.poll(notes)
        run.assert_not_called()
        self.poll(notes)
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "stopped")
        self.assertEqual(self.queue.usage(self.job), (0, 0))

    def test_repeat_during_active_job_cannot_reset_budget_when_seen_after_finish(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        with patch("cursor_pr.shepherd_queue.time.time", return_value=self.now.timestamp()+1):
            self.queue.finish(self.job, "ready")
        self.poll([self.note(92, "/shepherd")])
        self.assertEqual(self.queue.active(), [])
        fresh = (self.now+timedelta(seconds=2)).isoformat()
        self.poll([self.note(93, "/shepherd", createdAt=fresh, updatedAt=fresh)])
        self.assertEqual(self.queue.active(), [(self.project.key, 7, 93)])

    def test_private_dispatch_requires_complete_fresh_read_even_when_project_is_quiet(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        with patch.object(self.jobs, "waiting", return_value={7}), \
             patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({}, False)) as read, \
             patch("cursor_pr.poll.run_review") as run:
            cycle({self.project.key:self.project}, self.path, self.jobs, {self.project.key:self.now}, idle=(100,200))
        read.assert_called_once()
        run.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 0))

    def queue_two_reviews(self):
        self.jobs.shepherd = self.queue
        self.queue.commands(self.project.key, 7, [(91, 42, "/shepherd")])
        self.queue.commands(self.project.key, 8, [(95, 42, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        self.queue.request_review((self.project.key, 8, 95), "c" * 40)

    def cycle_with(self, numbers, listing_complete):
        threads = {number: [self.note(91 if number == 7 else 95, "/shepherd",
                                      url=f"{self.project.change_url(number)}#issuecomment-1")] for number in numbers}
        with patch("cursor_pr.discovery.open_changes", return_value=(numbers, listing_complete)), \
             patch("cursor_pr.discovery.comment_threads", return_value=(threads, True)), \
             patch("cursor_pr.poll.run_review", return_value=dict(head="c"*40, state="reviewed", findings=[])) as run:
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now-timedelta(days=1)})
        return run

    def test_closed_change_settles_its_review_and_later_reviews_run(self):
        self.queue_two_reviews()
        run = self.cycle_with([8], True)
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "closed")
        self.assertEqual(self.queue.active(), [(self.project.key, 8, 95)])
        self.assertFalse(self.queue.reserve(self.job, 1, token_limit=10, attempt_limit=2))
        self.assertEqual(run.call_args.args[1], 8)
        self.assertEqual(run.call_args.kwargs["private_head"], "c" * 40)

    def test_incomplete_listing_keeps_missing_review_queued_without_blocking_others(self):
        self.queue_two_reviews()
        run = self.cycle_with([8], False)
        self.assertIsNone(self.queue.review_result(self.job, self.head))
        self.assertEqual(self.queue.pending_reviews()[0][:2], (self.project.key, 7))
        self.assertEqual(run.call_args.args[1], 8)

    def test_failing_project_keeps_intake_and_reviews_of_later_projects(self):
        other = project_from(dict(provider="github", url="https://github.com/acme/other",
                                  requester_ids=[42], checkout=str(self.path)))
        projects = {other.key: other, self.project.key: self.project}
        self.jobs.shepherd = self.queue
        self.queue.activated(other.key)
        self.queue.commands(self.project.key, 7, [(91, 42, "/shepherd")])
        self.queue.commands(self.project.key, 8, [(95, 42, "/shepherd")])
        self.queue.request_review(self.job, self.head)

        def listing(project):
            if project.key == other.key:
                raise OSError("credentials expired")
            return [7, 8], True
        threads = {7: [self.note(91, "/shepherd")], 8: [self.note(96, "/shepherd stop", url=f"{self.project.change_url(8)}#issuecomment-96")]}
        since = {key: self.now - timedelta(days=1) for key in projects}
        with patch("cursor_pr.discovery.open_changes", side_effect=listing), \
             patch("cursor_pr.discovery.comment_threads", return_value=(threads, True)), \
             patch("cursor_pr.poll.run_review", return_value=dict(head=self.head, state="reviewed", findings=[])) as run, \
             self.assertLogs(level="ERROR"):
            cycle(projects, self.path, self.jobs, since)
        self.assertEqual(self.queue.active(), [self.job])
        self.assertEqual(run.call_args.kwargs["private_head"], self.head)
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "reviewed")

    def test_failing_project_defers_only_its_own_private_review(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        self.queue.request_review(self.job, self.head)
        with patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({7: [self.note(91, "/shepherd")]}, True)), \
             patch.object(self.queue, "activated", side_effect=sqlite3.OperationalError("busy")), \
             patch("cursor_pr.poll.run_review") as run, self.assertLogs(level="ERROR"):
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now-timedelta(days=1)})
        run.assert_not_called()

    def test_receipt_keeps_terminal_outcome_when_coverage_is_incomplete(self):
        report = dict(head=self.head, state="over-budget", checks=[], findings=[], omitted=["big.bin"])
        self.assertEqual(private_result(json.dumps(report), self.head)["state"], "over-budget")
        rows = [dict(path="x", line=i, end_line=i, title="issue", message="reason") for i in range(1, 102)]
        report = dict(head=self.head, state="model-unavailable", checks=[], findings=rows)
        self.assertEqual(private_result(json.dumps(report), self.head)["state"], "model-unavailable")
        report = dict(head=self.head, state="reviewed", checks=[], findings=[], omitted=["big.bin"])
        self.assertEqual(private_result(json.dumps(report), self.head)["state"], "partial")

    def test_stop_on_a_quiet_adopted_change_is_read_without_waiting(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        with patch.object(self.jobs, "waiting", return_value={7}), \
             patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({7: [self.note(92, "/shepherd stop")]}, True)):
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now-timedelta(days=1)},
                  idle=(100, 200))
        self.assertEqual(self.queue.active(), [])

    def test_unusable_handoff_directory_on_first_cycle_preserves_public_review(self):
        self.jobs.shepherd_directory = self.path / "handoff"
        with patch("cursor_pr.poll.ShepherdQueue", side_effect=ValueError("loose permissions")), \
             patch("cursor_pr.poll.run_review", return_value="reviewed") as run, self.assertLogs(level="ERROR"):
            self.poll([self.note(90, "/review")])
        run.assert_called_once()

    def test_closed_change_without_queued_review_ends_its_adoption(self):
        self.jobs.shepherd = self.queue
        self.poll([self.note(91, "/shepherd")])
        with patch("cursor_pr.discovery.open_changes", return_value=([], False)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({}, True)):
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now})
        self.assertEqual(self.queue.active(), [self.job])
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({}, True)):
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now})
        self.assertEqual(self.queue.active(), [])
        self.assertFalse(self.queue.reserve(self.job, 1, token_limit=10, attempt_limit=2))

    def test_stop_posted_during_public_reviews_lands_before_private_review(self):
        self.jobs.shepherd = self.queue
        start = self.note(91, "/shepherd")
        self.poll([start])
        self.queue.request_review(self.job, self.head)
        # The first read finds a public /review. While that review runs, the requester posts a stop.
        reads = [({7: [start, self.note(90, "/review")]}, True), ({7: [start, self.note(92, "/shepherd stop")]}, True)]
        with patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
             patch("cursor_pr.discovery.comment_threads", side_effect=reads), \
             patch("cursor_pr.poll.run_review", return_value=("reviewed", self.head)) as run:
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now-timedelta(days=1)})
        run.assert_called_once()
        self.assertNotIn("private_head", run.call_args.kwargs)
        self.assertEqual(self.queue.active(), [])
        self.assertEqual(self.queue.review_result(self.job, self.head)["state"], "stopped")
        self.assertEqual(self.queue.usage(self.job), (0, 0))

    def test_failed_command_read_before_private_review_defers_it(self):
        self.jobs.shepherd = self.queue
        start = self.note(91, "/shepherd")
        self.poll([start])
        self.queue.request_review(self.job, self.head)
        for second in (RuntimeError("forge down"), ({}, False), ({}, True)):
            with patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
                 patch("cursor_pr.discovery.comment_threads", side_effect=[({7: [start]}, True), second]), \
                 patch("cursor_pr.poll.run_review") as run:
                cycle({self.project.key: self.project}, self.path, self.jobs,
                      {self.project.key: self.now-timedelta(days=1)})
            run.assert_not_called()
            self.assertIsNone(self.queue.review_result(self.job, self.head))
            self.assertEqual(self.queue.usage(self.job), (0, 0))

    def test_gitlab_command_in_the_activation_second_is_adopted_and_an_earlier_one_is_not(self):
        self.project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/demo",
                                         requester_ids=[42], checkout=str(self.path)))
        with sqlite3.connect(self.queue.path) as db:
            db.execute("INSERT INTO activations VALUES (?,?)", (self.project.key, "2026-11-28T12:00:00.300000+00:00"))
        self.jobs.shepherd = self.queue
        listed = "2026-11-28T12:00:00+00:00"  # The conversation list gives whole seconds.
        exact = {90: "2026-11-28T12:00:00.100Z", 91: "2026-11-28T12:00:00.700Z"}

        with self.gitlab_lookup(exact):
            self.poll([self.note(90, "/shepherd", createdAt=listed, updatedAt=listed),
                       self.note(91, "/shepherd", createdAt=listed, updatedAt=listed)])
        self.assertEqual(self.queue.active(), [(self.project.key, 7, 91)])

    @staticmethod
    def gitlab_lookup(exact):
        """Answer GitLab single-note lookups with a public /shepherd note at the given exact times."""
        class Response:
            status_code = 200

            def __init__(self, comment):
                self.comment = comment

            def raise_for_status(self):
                pass

            def json(self):
                return dict(id=self.comment, body="/shepherd", author=dict(id=42), internal=False, system=False,
                            noteable_type="MergeRequest", noteable_iid=7,
                            created_at=exact[self.comment], updated_at=exact[self.comment])

        lookups = ExitStack()
        lookups.enter_context(patch("cursor_pr.discovery.gitlab_notes",
                                    return_value=("https://gitlab.com/api/v4/notes", "token")))
        lookups.enter_context(patch("cursor_pr.discovery.httpx.get",
                                    side_effect=lambda url, **_: Response(int(url.rsplit("/", 1)[1]))))
        return lookups

    def test_gitlab_restart_in_the_finish_second_uses_the_exact_note_time(self):
        self.project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/demo",
                                         requester_ids=[42], checkout=str(self.path)))
        with sqlite3.connect(self.queue.path) as db:
            db.execute("INSERT INTO activations VALUES (?,?)", (self.project.key, "2026-11-28T11:00:00+00:00"))
        self.jobs.shepherd = self.queue
        job = (self.project.key, 7, 91)
        early = "2026-11-28T11:30:00+00:00"
        with self.gitlab_lookup({91: "2026-11-28T11:30:00.000Z"}):
            self.poll([self.note(91, "/shepherd", createdAt=early, updatedAt=early)])
        self.assertEqual(self.queue.active(), [job])
        finish = datetime(2026, 11, 28, 12, 0, 0, 300000, tzinfo=timezone.utc).timestamp()
        with patch("cursor_pr.shepherd_queue.time.time", return_value=finish):
            self.assertTrue(self.queue.finish(job, "ready"))
        # Both are listed in the finish's second: 92 was posted during the run, 93 after it ended.
        listed = "2026-11-28T12:00:00+00:00"
        with self.gitlab_lookup({92: "2026-11-28T12:00:00.100Z", 93: "2026-11-28T12:00:00.700Z"}):
            self.poll([self.note(92, "/shepherd", createdAt=listed, updatedAt=listed),
                       self.note(93, "/shepherd", createdAt=listed, updatedAt=listed)])
        self.assertEqual(self.queue.active(), [(self.project.key, 7, 93)])
        self.assertEqual(self.queue.usage((self.project.key, 7, 93)), (0, 0))

    def test_github_command_in_the_activation_second_is_adopted(self):
        with sqlite3.connect(self.queue.path) as db:
            db.execute("UPDATE activations SET since=? WHERE project=?",
                       ("2026-11-28T12:00:00.300000+00:00", self.project.key))
        self.jobs.shepherd = self.queue
        listed = "2026-11-28T12:00:00+00:00"  # GitHub comment times are whole seconds.
        self.poll([self.note(91, "/shepherd", createdAt=listed, updatedAt=listed)])
        self.assertEqual(self.queue.active(), [self.job])
        earlier = "2026-11-28T11:59:59+00:00"
        self.poll([self.note(92, "/shepherd stop", createdAt=earlier, updatedAt=earlier)])
        self.assertEqual(self.queue.active(), [self.job])

    def test_failed_fresh_read_of_the_oldest_review_lets_a_later_one_run(self):
        self.queue_two_reviews()
        threads = {7: [self.note(91, "/shepherd")],
                   8: [self.note(95, "/shepherd", url=f"{self.project.change_url(8)}#issuecomment-95")]}
        reads = [(threads, True), RuntimeError("forge down"), ({8: threads[8]}, True)]
        with patch("cursor_pr.discovery.open_changes", return_value=([7, 8], True)), \
             patch("cursor_pr.discovery.comment_threads", side_effect=reads), \
             patch("cursor_pr.poll.run_review", return_value=dict(head="c"*40, state="reviewed", findings=[])) as run, \
             self.assertLogs("cursor_pr.poll", level="ERROR"):
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now-timedelta(days=1)})
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["private_head"], "c" * 40)
        self.assertIsNone(self.queue.review_result(self.job, self.head))

    def test_a_change_is_read_once_before_dispatch_however_many_heads_it_has_queued(self):
        self.jobs.shepherd = self.queue
        start = self.note(91, "/shepherd")
        self.poll([start])
        self.queue.request_review(self.job, self.head)
        self.queue.request_review(self.job, "c" * 40)
        with patch("cursor_pr.discovery.open_changes", return_value=([7], True)), \
             patch("cursor_pr.discovery.comment_threads", side_effect=[({7: [start]}, True), RuntimeError("slow")]) as read, \
             patch("cursor_pr.poll.run_review") as run, self.assertLogs("cursor_pr.poll", level="ERROR"):
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now-timedelta(days=1)})
        self.assertEqual(read.call_count, 2)
        run.assert_not_called()

    def test_one_failed_change_in_a_batch_holds_back_only_itself(self):
        def thread(number, *notes):
            return [self.note(comment, body, url=f"{self.project.change_url(number)}#issuecomment-{comment}")
                    for comment, body in notes]
        self.jobs.shepherd = self.queue
        self.queue.commands(self.project.key, 8, [(80, 42, "/shepherd")])
        self.queue.commands(self.project.key, 7, [(91, 42, "/shepherd")])
        self.queue.request_review((self.project.key, 8, 80), "c" * 40)  # Oldest in the queue.
        self.queue.request_review(self.job, self.head)
        seven, nine = thread(7, (91, "/shepherd")), thread(9, (99, "/shepherd"))
        batch = dict(items=[dict(number=7, comments=seven), dict(number=9, comments=nine)], partial=[8])
        fresh = dict(items=[dict(number=7, comments=seven)], partial=[])
        with patch("cursor_pr.discovery.open_changes", return_value=([7, 8, 9], True)), \
             patch("cursor_pr.discovery.run_forge", side_effect=[batch, fresh]), \
             patch("cursor_pr.poll.run_review", return_value=dict(head=self.head, state="reviewed", findings=[])) as run, \
             self.assertLogs("cursor_pr.discovery", level="WARNING"):
            cycle({self.project.key: self.project}, self.path, self.jobs, {self.project.key: self.now-timedelta(days=1)})
        # The fully read changes proceed: 9 is adopted and 7's private review runs.
        self.assertIn((self.project.key, 9, 99), self.queue.active())
        run.assert_called_once()
        self.assertEqual(run.call_args.args[1], 7)
        # The change whose read failed stays held: still adopted, its review still queued and uncharged.
        self.assertIn((self.project.key, 8, 80), self.queue.active())
        self.assertIsNone(self.queue.review_result((self.project.key, 8, 80), "c" * 40))
        self.assertEqual(self.queue.usage((self.project.key, 8, 80)), (0, 0))

    def test_a_partial_list_that_names_a_returned_thread_is_refused(self):
        from cursor_pr.discovery import comment_threads
        from cursor_pr.source import ReviewError
        with patch("cursor_pr.discovery.run_forge", return_value=dict(items=[dict(number=7, comments=[])], partial=[7])):
            with self.assertRaises(ReviewError):
                comment_threads(self.project, [7, 8])
