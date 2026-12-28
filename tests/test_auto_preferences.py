from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import automatic, auto_preferences, cli, context, gitlab_note
from cursor_pr.config import AutoReview, project_from
from cursor_pr.discovery import auto_preference_commands, poll_project, refresh_auto_preferences
from cursor_pr.discovery import change_closed as read_change_closed  # Before setUp replaces it.
from cursor_pr.poll import Jobs, cycle, verify_deferred_preferences
from cursor_pr.source import ReviewError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seams  # noqa: E402  (a helper beside the tests)
import trusted_env  # noqa: E402  (a helper beside the tests)


HEAD = "a" * 40
NEXT = "b" * 40


class AutomaticPreferenceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        trusted_env.isolate(self, temp.name)
        self.project = project_from(dict(provider="github", url="https://github.com/acme/api", checkout=temp.name,
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        self.jobs = Jobs(self.state)
        self.since = {self.project.key: self.jobs.activated(self.project.key)}
        # A change a complete listing leaves out is closed unless a test says otherwise.
        closed = patch("cursor_pr.discovery.change_closed", return_value=True)
        self.change_closed = closed.start()
        self.addCleanup(closed.stop)

    def note(self, kind, comment, *, actor=9, at=None, project=None, **changes):
        project = project or self.project
        created = (self.since[project.key] + timedelta(seconds=comment if at is None else at)).isoformat()
        fields = dict(authorId=actor, authorType="User", databaseId=comment, body=kind,
                      createdAt=created, updatedAt=created,
                      url=project.change_url(3) + f"#issuecomment-{comment}")
        return fields | changes

    def change(self, project, head=HEAD, **changes):
        row = dict(url=project.change_url(3), state="open", draft=False, authorId=7,
                   sourceRepoId=22, targetRepoId=22, headSha=head, baseRef="main")
        return row | changes

    def review(self, project, number, state, tier, comment, *, automatic_pin):
        self.assertEqual((number, state, tier, comment), (3, self.state, "regular", 0))
        args = SimpleNamespace(forge_project=project, own_row=True, queue=self.jobs.path,
                               request=(project.key, str(number), str(comment)))
        cli.claim_head(args, automatic_pin)
        cli.reserve_automatic_attempt(args, automatic_pin)
        return "reviewed"

    def tick(self, notes=(), *, head=HEAD, project=None, fresh=None, live_changes=None, runner=None):
        project = project or self.project
        change = self.change(project, head, **(live_changes or {}))

        def conversations(_project, numbers, **options):
            found = fresh if "timeout" in options and fresh is not None else notes
            return ({3: found}, True) if found is not False else ({}, False)

        with patch("cursor_pr.discovery.open_changes", return_value=([3], True)), \
                patch("cursor_pr.discovery.comment_threads", side_effect=conversations), \
                patch("cursor_pr.discovery.run_forge", return_value=change), \
                patch("cursor_pr.poll.open_change", return_value=([3], change)), \
                patch("cursor_pr.poll.post_comment") as post, \
                patch("cursor_pr.poll.run_review", side_effect=self.review) as review:
            cycle({project.key: project}, self.state, self.jobs, self.since, runner=runner)
        return review.call_count, [call.args[3] for call in post.call_args_list]

    def test_authorized_manual_subscription_persists_and_dedupes_automatic_heads(self):
        subscribe = self.note("/review subscribe", 1)
        called, receipts = self.tick([subscribe])
        self.assertEqual(1, called)
        self.assertIn("Change preference is subscribed.", receipts[0])
        self.assertTrue(self.jobs.automatic_spent(self.project.key, 3))
        self.jobs = Jobs(self.state)
        self.assertEqual((0, []), self.tick([subscribe]))
        self.assertEqual(1, self.tick([subscribe], head=NEXT)[0])
        self.assertEqual(0, self.tick([subscribe], head=HEAD)[0])

    def test_a_subscription_reviews_automatically_only_a_trusted_author(self):
        subscribe = self.note("/review subscribe", 1)
        with patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": "bob:8@github.com"}):
            called, receipts = self.tick([subscribe])
        # The trusted list leaves the project no automatic contributor: the subscription cannot start a review.
        self.assertEqual(0, called)
        self.assertIn("The project needs explicit contributor and target branch allowlists", receipts[0])
        self.assertFalse(self.jobs.automatic_spent(self.project.key, 3))
        with patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": "alice:7@github.com"}):
            self.assertEqual(1, self.tick([subscribe, self.note("/review subscribe", 2)], head=NEXT)[0])
        # The project still has a trusted contributor, so the subscription is accepted, but the change's
        # own author, a listed contributor, is not trusted: no automatic review.
        project = replace(self.project, auto_review=replace(self.project.auto_review, contributors=frozenset({7, 8})))
        with patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": "bob:8@github.com"}):
            called, receipts = self.tick([self.note("/review subscribe", 3)], head=HEAD, project=project)
            self.assertEqual(0, called)
            self.assertIn("Change preference is subscribed.", receipts[0])
            self.assertEqual(1, self.tick([self.note("/review subscribe", 3)], head=HEAD, project=project,
                                          live_changes=dict(authorId=8))[0])

    def test_a_project_without_contributors_takes_the_trusted_list_for_subscriptions(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", target_branches=["main"])))
        with patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": "alice:7@github.com"}):
            self.assertTrue(auto_preferences.permitted(project))
            self.assertEqual(1, self.tick([self.note("/review subscribe", 1)], project=project)[0])
        with patch.dict(os.environ), patch("cursor_pr.trusted.DEFAULT_FILE", self.state / "absent"):
            os.environ.pop("REVIEW_TRUSTED_SUBMITTERS", None)
            os.environ.pop("REVIEW_TRUSTED_FILE", None)
            self.assertFalse(auto_preferences.permitted(project))

    def test_unsubscribe_overrides_project_and_status_does_not_run_model(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        stop, status = self.note("/review unsubscribe\n\n---\n_Signed by a tool._", 2), self.note("/review status", 3)
        called, receipts = self.tick([status, stop], project=project)
        self.assertEqual(0, called)
        self.assertEqual(2, len(receipts))
        self.assertTrue(all("Effective scheduling is `manual`." in reply for reply in receipts))
        self.jobs = Jobs(self.state)
        self.assertEqual((0, []), self.tick([stop, status], project=project, head=NEXT))
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))

    def test_late_stop_after_manual_work_and_incomplete_fresh_read_defer_automatic_attempt(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        manual, stop = self.note("/review", 1), self.note("/review unsubscribe", 2)
        stages = []

        def runner(*_):
            stages.append("manual")
            return "empty"

        self.assertEqual((0, []), self.tick([manual], fresh=False, project=project, runner=runner))
        self.assertEqual(["manual"], stages)
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        self.assertEqual((0, []), self.tick([manual], fresh=[manual, stop], project=project, runner=runner))
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))

    def test_stop_after_queue_start_is_checked_before_attempt_is_reserved(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        self.jobs.enqueue_automatic(project.key, 3, HEAD, once=False)
        job = self.jobs.next()
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.record(db, project, 3, 2, "auto-unsubscribe", 9, 20)
        args = SimpleNamespace(forge_project=project, own_row=True, queue=self.jobs.path, request=job,
                               change=f"{project.slug}#3", expected_change_url=project.change_url(3), expected_head=HEAD)
        cli.claim_head(args, HEAD)
        with self.assertRaisesRegex(ReviewError, "Automatic review was disabled"):
            cli.reserve_automatic_attempt(args, HEAD)
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        with seams.seam("automatic_snapshot", automatic) as snapshot:
            with self.assertRaisesRegex(ReviewError, "Automatic review has been disabled"):
                cli.confirm_automatic_snapshot(args, (self.change(project), HEAD))
            snapshot.assert_not_called()

    def child_args(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.state), "-c", "user.name=Fixture",
                                            "-c", "user.email=test@example.invalid", *args], text=True).strip()

        git("init", "-q")
        for value in ("one", "two"):
            (self.state / "change.py").write_text(f"VALUE = {value!r}\n")
            git("add", "change.py")
            git("commit", "-qm", value)
        base, head = git("rev-parse", "HEAD~1"), git("rev-parse", "HEAD")
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        self.jobs.enqueue_automatic(project.key, 3, head, once=False)
        job = self.jobs.next()
        args = cli.parser().parse_args(["--repo", str(self.state), "--change", f"{project.slug}#3",
                                        "--expected-change-url", project.change_url(3), "--expected-head", head,
                                        "--queue", str(self.jobs.path), "--request", job[0], str(job[1]), str(job[2]),
                                        "--cache-dir", str(self.state / "cache"), "--post", "--max-input-tokens", "6000"])
        args.own_row, args.forge_project, args.forge_state = True, project, self.state
        return project, base, head, args

    def test_stop_written_during_checkout_is_discovered_before_claim(self):
        project, base, head, args = self.child_args()
        checked_out = False

        def checkout(*_, **__):
            nonlocal checked_out
            checked_out = True
            return nullcontext(self.state)

        def comments(*_, **__):
            self.assertTrue(checked_out)
            return {3: [self.note("/review unsubscribe", 2)]}, True

        with patch("cursor_pr.cli.scan_checkout", side_effect=checkout), \
                seams.seam("automatic_snapshot", automatic, return_value=(self.change(project, head), base)), \
                patch("cursor_pr.discovery.comment_threads", side_effect=comments), \
                patch("cursor_pr.cli.review") as model, patch("cursor_pr.cli.publish") as publish:
            with self.assertRaisesRegex(ReviewError, "Automatic review has been disabled"):
                cli.run_request(args)
            model.assert_not_called()
            publish.assert_not_called()
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))
        self.assertEqual((project.key, 3, 2), self.jobs.next(automatic=False))

    def test_stop_written_during_inference_suppresses_all_review_publication(self):
        project, base, head, args = self.child_args()
        notes = []

        def inference(*_, **__):
            notes.append(self.note("/review unsubscribe", 2))
            return dict(findings=[], dropped=[], cursor_usage={"input_tokens": 30})

        with seams.seam("automatic_snapshot", automatic, return_value=(self.change(project, head), base)), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: notes}, True)), \
                patch("cursor_pr.engine.invoke", side_effect=inference) as model, \
                patch("cursor_pr.cli.publish") as publish, patch("cursor_pr.cli.forge_status.outcome") as status, \
                patch("cursor_pr.cli.inline.outcome") as inline:
            report, code = cli.run_request(args)
            self.assertEqual(("failed", 2), (report["publication"], code))
            self.assertIn("Automatic review has been disabled", report["publication_error"])
            model.assert_called_once()
            publish.assert_not_called()
            inline.assert_not_called()
            status.assert_not_called()
        self.assertTrue(self.jobs.automatic_spent(project.key, 3))
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))

    def test_incomplete_child_command_read_defers_attempt(self):
        project, base, head, args = self.child_args()
        with seams.seam("automatic_snapshot", automatic, return_value=(self.change(project, head), base)), \
                patch("cursor_pr.discovery.comment_threads", return_value=({}, False)) as comments, \
                patch("cursor_pr.cli.review") as model, patch("cursor_pr.cli.publish") as publish:
            with self.assertRaisesRegex(ReviewError, "Could not verify automatic review commands"):
                cli.run_request(args)
            comments.assert_called_once_with(project, [3], timeout=15)
            model.assert_not_called()
            publish.assert_not_called()
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))

    def check_stop_during_snapshot(self, during_call, *, inferred):
        project, base, head, args = self.child_args()
        notes, reads = [], []

        def snapshot(*_, **__):
            reads.append(None)
            if len(reads) == during_call:
                notes.append(self.note("/review unsubscribe", 2))
            return self.change(project, head), base

        with seams.seam("automatic_snapshot", automatic, side_effect=snapshot), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: notes}, True)), \
                patch("cursor_pr.engine.invoke", return_value=dict(findings=[], dropped=[])) as model, \
                patch("cursor_pr.cli.publish") as publish:
            if inferred:
                report, code = cli.run_request(args)
                self.assertEqual(("failed", 2), (report["publication"], code))
                self.assertIn("Automatic review has been disabled", report["publication_error"])
                model.assert_called_once()
            else:
                with self.assertRaisesRegex(ReviewError, "Automatic review has been disabled"):
                    cli.run_request(args)
                model.assert_not_called()
            publish.assert_not_called()
        self.assertEqual(inferred, self.jobs.automatic_spent(project.key, 3))
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))

    def test_stop_created_during_preclaim_identity_read(self):
        self.check_stop_during_snapshot(2, inferred=False)

    def test_stop_created_during_prepublication_identity_read(self):
        self.check_stop_during_snapshot(4, inferred=True)

    def test_stop_created_during_inference_identity_read_prevents_the_model_call(self):
        project, base, head, args = self.child_args()
        notes, reads = [], []

        def snapshot(*_, **__):
            reads.append(None)
            if len(reads) == 3:  # The identity read just before the attempt is reserved.
                notes.append(self.note("/review unsubscribe", 2))
            return self.change(project, head), base

        with seams.seam("automatic_snapshot", automatic, side_effect=snapshot), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: notes}, True)), \
                patch("cursor_pr.engine.invoke") as model, patch("cursor_pr.cli.publish") as publish:
            report, code = cli.run_request(args)
        self.assertEqual(("failed", 2), (report["publication"], code))
        model.assert_not_called()
        publish.assert_not_called()
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))

    def test_unverifiable_gitlab_status_note_does_not_hold_back_automatic_review(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="on-push", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        status = self.note("/review status", 1, project=project)
        with patch("cursor_pr.discovery.comment_threads", return_value=({3: [status]}, True)), \
                patch("cursor_pr.discovery.exact_gitlab_time",
                      side_effect=ReviewError("Could not read the GitLab preference note")) as verify, \
                closing(sqlite3.connect(self.jobs.path)) as db:
            self.assertTrue(refresh_auto_preferences(project, 3, db, since))
            self.assertTrue(refresh_auto_preferences(project, 3, db, since))
        verify.assert_not_called()

    def test_setting_commands_under_forge_write_use_requester_ids_and_skip_the_writer_queue(self):
        project = replace(self.project, requester_policy="forge-write")
        with patch("cursor_pr.requester_access.allowed") as writer:
            reviews, posts = self.tick([self.note("/review subscribe", 1), self.note("/review status", 2, actor=8)],
                                       project=project)
        writer.assert_not_called()
        self.assertEqual(("subscribed", 9), self.jobs.auto_preference(project, 3))
        self.assertEqual(1, len(posts))
        self.assertIn("request 1", posts[0])
        self.assertEqual(9, self.jobs.requester((project.key, 3, 1)))

    def test_slow_conversation_listing_does_not_use_up_the_command_check(self):
        clock = [100.0]

        def listing(*_, **__):
            clock[0] += 6  # A long conversation takes longer to list than the verification budget.
            return {3: []}, True

        with patch("cursor_pr.discovery.comment_threads", side_effect=listing) as comments, \
                patch("cursor_pr.discovery.time.monotonic", side_effect=lambda: clock[0]), \
                closing(sqlite3.connect(self.jobs.path)) as db:
            self.assertTrue(refresh_auto_preferences(self.project, 3, db, self.since[self.project.key]))
        self.assertGreater(comments.call_args.kwargs["timeout"], 6)

    def test_setting_command_read_from_a_closed_change_is_undecided(self):
        subscribe = self.note("/review subscribe", 1)
        self.tick()
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        # A running automatic review lists the closed change's conversation before it reopens.
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preference_commands(self.project, 3, [subscribe], db, self.since[self.project.key])
        self.assertIsNone(self.jobs.auto_preference(self.project, 3))
        self.assertEqual("auto-retry-subscribe", self.jobs.tier((self.project.key, 3, 1)))

    def test_unverifiable_gitlab_status_note_does_not_keep_a_reopened_change_unsealed(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, project, {3}, True)
            auto_preferences.reconcile_open(db, project, set(), True)
            auto_preferences.reconcile_open(db, project, {3}, True)
            self.assertTrue(auto_preferences.boundary_pending(db, project, 3))
            status = self.note("/review status", 1, project=project)
            with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=ReviewError("note too large")), \
                    self.assertLogs("cursor_pr.discovery", level="ERROR"):
                _, verified = auto_preference_commands(project, 3, [status], db, since, deadline=time.monotonic() + 5)
            self.assertTrue(verified)
            self.assertFalse(auto_preferences.boundary_pending(db, project, 3))

    def test_deferred_note_token_wait_ends_with_the_shared_deadline(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        self.since[project.key] = self.jobs.activated(project.key)
        deadline = time.monotonic() + 1
        with patch("cursor_pr.discovery.gitlab_notes", return_value=("https://gitlab.com/api/v4/x", "t")) as notes, \
                patch("cursor_pr.discovery.bounded_gitlab_note", return_value=None):
            from cursor_pr.discovery import verified_gitlab_note
            verified_gitlab_note(project, 3, self.note("/review status", 1, project=project), deadline=deadline)
        self.assertLessEqual(notes.call_args.kwargs["deadline"], deadline)

    def test_real_preference_note_helper_runs_isolated(self):
        import http.server
        import threading
        from cursor_pr.discovery import bounded_gitlab_note

        class Missing(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Missing)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # Exit code 4 (not found) shows the isolated child imported the package and read the note.
        url = f"http://127.0.0.1:{server.server_port}/notes/1"
        self.assertIsNone(bounded_gitlab_note(url, "t", time.monotonic() + 20))

    def gitlab_reopened(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        with closing(sqlite3.connect(self.jobs.path)) as db:
            for numbers in ({3}, set(), {3}):
                auto_preferences.reconcile_open(db, project, numbers, True)
        return project, since

    def test_status_note_read_that_runs_out_of_time_does_not_keep_the_boundary_open(self):
        project, since = self.gitlab_reopened()
        clock = [100.0]

        def slow(*_, **__):
            clock[0] += 10  # The single-note read runs until the shared deadline and is cut off.
            raise TimeoutError("GitLab preference verification deadline expired")

        status = self.note("/review status", 1, project=project)
        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=slow), \
                patch("cursor_pr.discovery.time.monotonic", side_effect=lambda: clock[0]), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            auto_preference_commands(project, 3, [status], db, since, deadline=105.0)
            self.assertFalse(auto_preferences.boundary_pending(db, project, 3))

    def test_reopening_boundary_is_the_first_read_not_each_later_one(self):
        project, since = self.gitlab_reopened()
        stop = self.note("/review unsubscribe", 1, project=project)
        subscribe = self.note("/review subscribe", 5, project=project)

        def verify(_project, _number, note, _since, **_):
            if note["databaseId"] == 1:
                raise ReviewError("note read failed")  # Keeps the boundary open.
            return 50.0

        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=verify), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            auto_preference_commands(project, 3, [stop], db, since)
            # The subscribe is posted after the reopened conversation was first read.
            auto_preference_commands(project, 3, [stop, subscribe], db, since)
            self.assertTrue(auto_preferences.boundary_pending(db, project, 3))
        self.assertEqual("auto-subscribe", self.jobs.tier((project.key, 3, 5)))

    def test_child_command_check_records_an_acknowledgement(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        self.jobs.enqueue_automatic(project.key, 3, HEAD, once=False)
        job = self.jobs.next()
        args = SimpleNamespace(forge_project=project, own_row=True, queue=self.jobs.path, request=job)
        with patch("cursor_pr.discovery.comment_threads", return_value=({3: [self.note("/review unsubscribe", 2)]}, True)), \
                patch.dict(os.environ, CURSOR_REVIEW_ACKNOWLEDGE="1"):
            with self.assertRaisesRegex(ReviewError, "disabled"):
                cli.check_automatic_commands(args)
        self.assertIsNotNone(self.jobs.owed((project.key, 3, 2)))

    def test_reopened_change_waiting_on_its_idle_schedule_is_read_to_seal_its_boundary(self):
        self.tick()
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        with patch("cursor_pr.discovery.open_changes", return_value=([3], True)), \
                patch.object(self.jobs, "waiting", return_value={3}), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: []}, True)) as comments:
            poll_project(self.project, self.jobs, self.since[self.project.key], idle=(30, 600))
        comments.assert_called_once()
        with closing(sqlite3.connect(self.jobs.path)) as db:
            self.assertFalse(auto_preferences.boundary_pending(db, self.project, 3))

    def test_status_note_that_keeps_failing_verification_is_given_up(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        status = self.note("/review status", 1, project=project)
        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=ReviewError("note too large")) as verify, \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            for _ in range(5):
                auto_preference_commands(project, 3, [status], db, since)
        self.assertEqual(auto_preferences.STATUS_TRIES, verify.call_count)
        self.assertTrue(self.jobs.recorded(project.key, 3, 1))

    def test_status_note_cut_off_by_the_pass_deadline_keeps_its_tries(self):
        project, since = self.gitlab_reopened()
        status = self.note("/review status", 1, project=project)
        with patch("cursor_pr.discovery.exact_gitlab_time",
                   side_effect=TimeoutError("GitLab preference verification deadline expired")), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            for _ in range(auto_preferences.STATUS_TRIES + 1):
                auto_preference_commands(project, 3, [status], db, since)
        self.assertFalse(self.jobs.recorded(project.key, 3, 1))

    def test_a_note_read_that_completes_just_after_the_deadline_is_kept(self):
        from cursor_pr.discovery import bounded_gitlab_note
        clock = [100.0]

        def finished(command, **_):
            clock[0] = 106.0  # The child exited successfully, just after the shared deadline.
            return subprocess.CompletedProcess(command, 0, b'{"id": 1}')

        with patch("cursor_pr.discovery.subprocess.run", side_effect=finished), \
                patch("cursor_pr.discovery.time.monotonic", side_effect=lambda: clock[0]):
            self.assertEqual({"id": 1}, bounded_gitlab_note("https://gitlab.com/api/v4/n/1", "t", 105.0))

    def test_status_note_cut_off_by_the_deadline_keeps_the_rotation(self):
        project, since = self.gitlab_reopened()
        first, second = (self.note("/review status", comment, project=project) for comment in (1, 2))
        clock, cursors, visited = [100.0], {}, []

        def slow(_project, _number, note, _since, **_):
            visited.append(note["databaseId"])
            clock[0] += 10
            raise TimeoutError("GitLab preference verification deadline expired")

        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=slow), \
                patch("cursor_pr.discovery.time.monotonic", side_effect=lambda: clock[0]), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            auto_preference_commands(project, 3, [first, second], db, since, deadline=clock[0] + 5, note_cursors=cursors)
            auto_preference_commands(project, 3, [first, second], db, since, deadline=clock[0] + 5, note_cursors=cursors)
        self.assertEqual([1, 2], visited)

    def test_subscribe_on_a_manual_project_queues_an_automatic_review_on_the_next_poll(self):
        # Several open changes, so the subscribed set handed to discovery has more than one member.
        numbers = [12, 3, 7]
        subscribe = self.note("/review subscribe", 1)
        threads = {number: ([subscribe] if number == 3 else []) for number in numbers}

        def change(command, project, *, numbers, **_):
            return self.change(project) | dict(url=project.change_url(numbers[0]))

        with patch("cursor_pr.discovery.open_changes", return_value=(numbers, True)), \
                patch("cursor_pr.discovery.comment_threads",
                      side_effect=lambda _p, asked, **_: ({n: threads[n] for n in asked}, True)), \
                patch("cursor_pr.discovery.run_forge", side_effect=change), \
                patch("cursor_pr.poll.open_change", return_value=([3], self.change(self.project))), \
                patch("cursor_pr.poll.post_comment"), \
                patch("cursor_pr.poll.run_review", return_value="reviewed") as review:
            cycle({self.project.key: self.project}, self.state, self.jobs, self.since)
            self.assertEqual(("subscribed", 9), self.jobs.auto_preference(self.project, 3))
            self.jobs.subscribed_changes(self.project, numbers)
            cycle({self.project.key: self.project}, self.state, self.jobs, self.since)
        automatic = [call for call in review.call_args_list if call.args[4] == 0]
        self.assertTrue(automatic)
        self.assertTrue(all(call.args[1] == 3 for call in automatic))

    def test_github_command_in_the_activation_second_is_honoured(self):
        key = self.project.key
        activated = self.since[key].replace(microsecond=400_000)
        with closing(sqlite3.connect(self.jobs.path)) as db, db:
            db.execute("UPDATE activations SET since=? WHERE project=?", (activated.isoformat(), key))
        self.jobs = Jobs(self.state)
        self.since[key] = self.jobs.activated(key)
        same_second = activated.replace(microsecond=0).isoformat()
        subscribe = self.note("/review subscribe", 1, createdAt=same_second, updatedAt=same_second)
        before = (activated.replace(microsecond=0) - timedelta(seconds=1)).isoformat()
        old = self.note("/review unsubscribe", 2, createdAt=before, updatedAt=before)
        self.tick([old, subscribe])
        self.assertEqual(("subscribed", 9), self.jobs.auto_preference(self.project, 3))
        self.assertFalse(self.jobs.recorded(key, 3, 2))

    def test_retarget_during_the_pre_reservation_command_read_spends_no_tokens(self):
        project, base, head, args = self.child_args()
        branch, reads = "main", []

        def snapshot(*_, **__):
            reads.append(None)
            return self.change(project, head, baseRef=branch), base

        def comments(*_, **__):
            nonlocal branch
            if len(reads) == 3:  # The command read just before the attempt is reserved.
                branch = "release"
            return {3: []}, True

        with seams.seam("automatic_snapshot", automatic, side_effect=snapshot), \
                patch("cursor_pr.discovery.comment_threads", side_effect=comments), \
                patch("cursor_pr.engine.invoke") as model, patch("cursor_pr.cli.publish") as publish:
            report, code = cli.run_request(args)
        self.assertEqual(("failed", 2), (report["publication"], code))
        model.assert_not_called()
        publish.assert_not_called()
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))

    def test_listing_that_omits_a_still_open_change_keeps_its_stop(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        self.tick([self.note("/review unsubscribe", 1)], project=project)
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))
        for state in (False, None):  # The change's own read says open, or cannot be made.
            self.change_closed.reset_mock()
            self.change_closed.return_value = state
            self.jobs.confirmed_open.clear()  # Each case gets its own read, past the back-off.
            with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
                poll_project(project, self.jobs, self.since[project.key])
            self.change_closed.assert_called_once()
            self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))
            with closing(sqlite3.connect(self.jobs.path)) as db:
                self.assertFalse(auto_preferences.boundary_pending(db, project, 3))
        self.change_closed.return_value = True
        self.jobs.confirmed_open.clear()  # The recheck delay after the open read has passed.
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(project, self.jobs, self.since[project.key])
        self.assertIsNone(self.jobs.auto_preference(project, 3))

    def test_change_state_read_decides_closure(self):
        url = self.project.change_url(3)
        cases = [(dict(url=url, state="open"), False), (dict(url=url, state="opened"), False),
                 (dict(url=url, state="closed"), True), (dict(url=url, state="merged"), True),
                 (dict(url=url, state="locked"), None), (dict(url=url, state="OPEN"), None),
                 (dict(url=url), None), (dict(url=url + "0", state="closed"), None),
                 (dict(url=url, state={"name": "closed"}), None), (dict(url=url, state=["closed"]), None)]
        for answer, expected in cases:
            with self.subTest(answer=answer), patch("cursor_pr.discovery.run_forge", return_value=answer) as read:
                self.assertIs(expected, read_change_closed(self.project, 3))
                read.assert_called_once_with("change", self.project, numbers=[3], timeout=5)
        with patch("cursor_pr.discovery.run_forge", side_effect=ReviewError("gone")), \
                self.assertLogs("cursor_pr.discovery", level="WARNING"):
            self.assertIsNone(read_change_closed(self.project, 3))

    def test_stop_unverified_at_closure_is_undecided_after_reopening(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="on-push", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        stop = self.note("/review unsubscribe", 1, project=project)
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, project, {3}, True)
            with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=httpx.ConnectError("timed out")), \
                    self.assertLogs("cursor_pr.discovery", level="ERROR"):
                auto_preference_commands(project, 3, [stop], db, since)
            auto_preferences.reconcile_open(db, project, set(), True)  # Confirmed closed.
            auto_preferences.reconcile_open(db, project, {3}, True)    # Reopened.
            with patch("cursor_pr.discovery.exact_gitlab_time", return_value=since.timestamp() + 1):
                auto_preference_commands(project, 3, [stop], db, since)
        self.assertEqual("auto-retry-unsubscribe", self.jobs.tier((project.key, 3, 1)))
        self.assertEqual("undecided", self.jobs.auto_preference(project, 3)[0])
        self.assertEqual("manual", self.jobs.auto_mode(project, 3))

    def test_newer_confirmed_subscribe_is_not_blocked_by_an_older_unresolvable_command(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        old = self.note("/review unsubscribe", 1, project=project)
        fresh = self.note("/review subscribe", 5, project=project)
        same_second = self.note("/review unsubscribe", 6, project=project, at=5)

        def verify(_project, _number, note, _since, **_):
            if note["databaseId"] in (1, 6):
                raise ReviewError("note read failed")
            return since.timestamp() + 5.5

        with patch("cursor_pr.discovery.comment_threads", return_value=({3: [old, fresh]}, True)), \
                patch("cursor_pr.discovery.exact_gitlab_time", side_effect=verify), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            self.assertTrue(refresh_auto_preferences(project, 3, db, since))
        self.assertEqual(("subscribed", 9), self.jobs.auto_preference(project, 3))
        # A command that could be newer than the setting still holds the review back.
        with patch("cursor_pr.discovery.comment_threads", return_value=({3: [old, fresh, same_second]}, True)), \
                patch("cursor_pr.discovery.exact_gitlab_time", side_effect=verify), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            self.assertFalse(refresh_auto_preferences(project, 3, db, since))

    def test_child_records_acknowledgements_only_when_the_poller_does(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        self.jobs.enqueue_automatic(project.key, 3, HEAD, once=False)
        job = self.jobs.next()
        args = SimpleNamespace(forge_project=project, own_row=True, queue=self.jobs.path, request=job)
        with patch("cursor_pr.discovery.comment_threads", return_value=({3: [self.note("/review unsubscribe", 2)]}, True)), \
                patch.dict(os.environ, CURSOR_REVIEW_ACKNOWLEDGE="0"):
            with self.assertRaisesRegex(ReviewError, "disabled"):
                cli.check_automatic_commands(args)
        self.assertIsNone(self.jobs.owed((project.key, 3, 2)))
        from cursor_pr.poll import run_review
        result = json.dumps(dict(state="reviewed", publication="posted-or-already-present"))
        for acknowledge, flag in ((False, "0"), (True, "1")):
            with patch("cursor_pr.poll.history.interval", return_value=0), \
                    patch("cursor_pr.poll.supervised", return_value=result) as child:
                run_review(project, 3, self.state, "regular", 0, automatic_pin=HEAD, acknowledge=acknowledge)
            self.assertEqual(flag, child.call_args.kwargs["env"]["CURSOR_REVIEW_ACKNOWLEDGE"])

    def test_closure_reads_rotate_past_changes_that_cannot_be_confirmed(self):
        numbers = list(range(1, 13))
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, set(numbers), True)
            for number in numbers:
                auto_preferences.record(db, self.project, number, number, "auto-unsubscribe", 9, 1.0)
        read = []

        def unknown(number, **_):
            read.append(number)
            return None  # Every read fails, as for deleted changes.

        for _ in range(2):
            self.jobs.subscribed_changes(self.project, [], True, confirm=unknown)
        self.assertEqual(read, numbers)  # The second cycle reaches 9 to 12; 1 to 8 wait out their back-off.

    def test_closure_reads_share_one_time_budget(self):
        numbers = list(range(1, 9))
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, set(numbers), True)
            for number in numbers:
                auto_preferences.record(db, self.project, number, number, "auto-unsubscribe", 9, 1.0)
        clock, read = [100.0], []

        def slow(number, **_):
            read.append(number)
            clock[0] += 5  # Each read runs to its own time limit.
            return None

        with patch("cursor_pr.poll.time.monotonic", side_effect=lambda: clock[0]):
            self.jobs.subscribed_changes(self.project, [], True, confirm=slow)
        self.assertEqual(len(read), 2)

    def test_unresolved_setting_command_keeps_the_reopening_boundary_open(self):
        project, since = self.gitlab_reopened()
        stop = self.note("/review unsubscribe", 1, project=project)
        status = self.note("/review status", 2, project=project)

        def verify(_project, _number, note, _since, **_):
            if note["databaseId"] == 1:
                raise ReviewError("note read failed")
            return since.timestamp() + 2

        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=verify), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            _, verified = auto_preference_commands(project, 3, [stop, status], db, since)
            self.assertFalse(verified)
            self.assertTrue(auto_preferences.boundary_pending(db, project, 3))

    def test_a_change_confirmed_open_is_not_read_again_every_cycle(self):
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, {3}, True)
            for number in [3]:
                auto_preferences.record(db, self.project, number, number, "auto-unsubscribe", 9, 1.0)
        clock, read = [100.0], []

        def still_open(number, **_):
            read.append(number)
            return False

        with patch("cursor_pr.poll.time.monotonic", side_effect=lambda: clock[0]):
            for _ in range(3):
                self.jobs.subscribed_changes(self.project, [], True, confirm=still_open)
            clock[0] += self.jobs.CLOSURE_RECHECK_SECONDS
            self.jobs.subscribed_changes(self.project, [], True, confirm=still_open)
        self.assertEqual(read, [3, 3])

    def test_each_closure_read_gets_only_the_time_left(self):
        numbers = [1, 2]
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, set(numbers), True)
            for number in numbers:
                auto_preferences.record(db, self.project, number, number, "auto-unsubscribe", 9, 1.0)
        clock, limits = [100.0], []

        def slow(number, *, timeout):
            limits.append(timeout)
            clock[0] += 8
            return None

        with patch("cursor_pr.poll.time.monotonic", side_effect=lambda: clock[0]):
            self.jobs.subscribed_changes(self.project, [], True, confirm=slow)
        self.assertEqual(limits, [5, 2])

    def test_superseded_failure_does_not_hide_a_newer_stop_left_by_the_deadline(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.record(db, project, 3, 5, "auto-subscribe", 9, since.timestamp() + 5.5)
        old = self.note("/review unsubscribe", 1, project=project)
        newer = self.note("/review unsubscribe", 8, project=project)
        clock = [100.0]

        def verify(_project, _number, note, _since, **_):
            clock[0] += 10  # The superseded note fails and uses the rest of the pass.
            raise ReviewError("note read failed")

        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=verify), \
                patch("cursor_pr.discovery.time.monotonic", side_effect=lambda: clock[0]), \
                closing(sqlite3.connect(self.jobs.path)) as db, self.assertLogs("cursor_pr.discovery", level="ERROR"):
            _, verified = auto_preference_commands(project, 3, [old, newer], db, since, deadline=105.0)
        self.assertFalse(verified)

    def test_missing_change_without_a_setting_is_closed_without_a_read(self):
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, {3, 4}, True)
            auto_preferences.record(db, self.project, 4, 1, "auto-unsubscribe", 9, 1.0)
        read = []

        def closed(number, **_):
            read.append(number)
            return True

        self.jobs.subscribed_changes(self.project, [], True, confirm=closed)
        self.assertEqual(read, [4])
        with closing(sqlite3.connect(self.jobs.path)) as db:
            self.assertEqual(set(), auto_preferences.closure_candidates(db, self.project, []))

    def test_unreadable_missing_change_is_backed_off_and_forgotten_once_listed(self):
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, {3}, True)
            auto_preferences.record(db, self.project, 3, 1, "auto-unsubscribe", 9, 1.0)
        read = []

        def unknown(number, **_):
            read.append(number)
            return None

        for _ in range(2):
            self.jobs.subscribed_changes(self.project, [], True, confirm=unknown)
        self.assertEqual(read, [3])
        self.jobs.subscribed_changes(self.project, [3], True, confirm=unknown)
        self.assertEqual({}, self.jobs.confirmed_open)

    def test_unconfirmed_absence_keeps_a_subscription_when_the_change_returns(self):
        # By design: without a confirmed closure the requester's stated setting stands (README).
        self.tick([self.note("/review subscribe", 1)])
        self.change_closed.return_value = None  # The state read fails while the listing omits it.
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        with patch("cursor_pr.discovery.open_changes", return_value=([3], True)), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: []}, True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        self.assertEqual(("subscribed", 9), self.jobs.auto_preference(self.project, 3))

    def test_unconfirmed_absence_keeps_a_stop_when_the_change_returns(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        self.tick([self.note("/review unsubscribe", 1)], project=project)
        self.change_closed.return_value = None
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(project, self.jobs, self.since[project.key])
        with patch("cursor_pr.discovery.open_changes", return_value=([3], True)), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: []}, True)):
            poll_project(project, self.jobs, self.since[project.key])
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))

    def test_closure_reads_share_one_budget_across_the_projects_of_a_cycle(self):
        projects = {}
        for name in ("api", "web", "docs"):
            project = project_from(dict(provider="github", url=f"https://github.com/acme/{name}",
                checkout=str(self.state), requester_ids=[9],
                auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
            projects[project.key] = project
            with closing(sqlite3.connect(self.jobs.path)) as db:
                auto_preferences.reconcile_open(db, project, {1, 2}, True)
                for number in (1, 2):
                    auto_preferences.record(db, project, number, number, "auto-unsubscribe", 9, 1.0)
            self.jobs.subscribed_changes(project, [], True)  # Recorded for a later read, none made now.
        clock, read = [100.0], []

        def slow(project, number, *, timeout):  # A slow forge: every read runs to its limit.
            read.append((project.key, number))
            clock[0] += timeout
            return None

        with patch("cursor_pr.poll.time.monotonic", side_effect=lambda: clock[0]):
            self.jobs.confirm_closures(projects, slow)
            self.assertEqual(len(read), 2)  # 5 s each: two reads use the cycle's 10 s.
            self.jobs.confirm_closures(projects, slow)
        # The next cycle starts with the project after the last one read.
        self.assertEqual({key for key, _ in read[:2]}, {sorted(projects)[0]})
        self.assertEqual(read[2][0], sorted(projects)[1])

    def test_cycle_reads_closures_after_handling_the_requests(self):
        events = []
        self.tick([self.note("/review unsubscribe", 1)])
        self.change_closed.side_effect = lambda *_, **__: events.append("closure") or True
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)), \
                patch("cursor_pr.poll.dispatch_review", side_effect=lambda *_, **__: events.append("request")), \
                patch.object(self.jobs, "queued", return_value=[(self.project.key, 9, 2, 9)]):
            cycle({self.project.key: self.project}, self.state, self.jobs, self.since)
        self.assertEqual(events, ["request", "closure"])

    def test_superseded_unverified_stop_is_dropped_at_closure(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="on-push", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        old = self.note("/review unsubscribe", 1, project=project)
        fresh = self.note("/review subscribe", 5, project=project)

        def verify(_project, _number, note, _since, **_):
            if note["databaseId"] == 1:
                raise ReviewError("note read failed")
            return since.timestamp() + 5.5

        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, project, {3}, True)
            with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=verify), \
                    self.assertLogs("cursor_pr.discovery", level="ERROR"):
                auto_preference_commands(project, 3, [old, fresh], db, since)
            auto_preferences.reconcile_open(db, project, set(), True)  # Confirmed closed.
            auto_preferences.reconcile_open(db, project, {3}, True)    # Reopened.
            with patch("cursor_pr.discovery.exact_gitlab_time", return_value=since.timestamp() + 1):
                auto_preference_commands(project, 3, [old, fresh], db, since)
        self.assertIsNone(self.jobs.auto_preference(project, 3))
        self.assertEqual("on-push", self.jobs.auto_mode(project, 3))

    def test_unverified_table_gains_its_listed_time_column(self):
        with closing(sqlite3.connect(self.jobs.path)) as db, db:
            db.execute("DROP TABLE automatic_review_unverified")
            db.execute("""CREATE TABLE automatic_review_unverified (project TEXT NOT NULL, number INTEGER NOT NULL,
                comment INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(project, number, comment))""")
            db.execute("INSERT INTO automatic_review_unverified VALUES ('p', 3, 1, 0)")
        Jobs(self.state)
        with closing(sqlite3.connect(self.jobs.path)) as db:
            # A row from before the upgrade is legacy: no listed time and an unknown kind.
            self.assertEqual([("p", 3, 1, 0, None, None)], db.execute("SELECT * FROM automatic_review_unverified").fetchall())

    def test_pending_status_request_is_discarded_at_closure(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        status = self.note("/review status", 1, project=project)
        stop = self.note("/review unsubscribe", 2, project=project)
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, project, {3}, True)
            with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=ReviewError("note read failed")), \
                    self.assertLogs("cursor_pr.discovery", level="ERROR"):
                auto_preference_commands(project, 3, [status, stop], db, since)
            auto_preferences.reconcile_open(db, project, set(), True)  # Confirmed closed.
            pending = db.execute("""SELECT comment FROM automatic_review_unverified
                                    WHERE project=? AND number=3""", (project.key,)).fetchall()
        self.assertEqual([(2,)], pending)  # The unresolved stop stays; the status request is answered never.
        self.assertTrue(self.jobs.recorded(project.key, 3, 1))
        self.assertFalse(self.jobs.recorded(project.key, 3, 2))

    def test_rows_from_before_the_upgrade_are_discarded_at_closure(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="on-push", contributors=[7], target_branches=["main"])))
        with closing(sqlite3.connect(self.jobs.path)) as db, db:
            db.execute("DROP TABLE automatic_review_unverified")
            db.execute("""CREATE TABLE automatic_review_unverified (project TEXT NOT NULL, number INTEGER NOT NULL,
                comment INTEGER NOT NULL, PRIMARY KEY(project, number, comment))""")
            # A stop and a status request that the earlier version could not verify; their kinds are unknown.
            db.executemany("INSERT INTO automatic_review_unverified VALUES (?, 3, ?)", [(project.key, 1), (project.key, 2)])
        self.jobs = Jobs(self.state)
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, project, {3}, True)
            auto_preferences.reconcile_open(db, project, set(), True)  # Confirmed closed.
            self.assertEqual([], db.execute("SELECT * FROM automatic_review_unverified").fetchall())
        # As before the upgrade, both are settled as ignored: neither returns after a reopening.
        self.assertTrue(self.jobs.recorded(project.key, 3, 1))
        self.assertTrue(self.jobs.recorded(project.key, 3, 2))

    def test_no_closure_read_is_started_with_too_little_time_left(self):
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, {1, 2}, True)
            for number in (1, 2):
                auto_preferences.record(db, self.project, number, number, "auto-unsubscribe", 9, 1.0)
        self.jobs.subscribed_changes(self.project, [], True)
        clock, read = [100.0], []

        def slow(project, number, *, timeout):
            read.append(number)
            clock[0] += 9.9  # The first read leaves a tenth of a second of the cycle's budget.
            return None

        with patch("cursor_pr.poll.time.monotonic", side_effect=lambda: clock[0]):
            self.jobs.confirm_closures({self.project.key: self.project}, slow)
        self.assertEqual(read, [1])
        self.assertNotIn((self.project.key, 2), self.jobs.confirmed_open)  # Not backed off: read next cycle.

    def test_a_change_seen_in_a_partial_listing_starts_its_closure_check_afresh(self):
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, {3}, True)
            auto_preferences.record(db, self.project, 3, 1, "auto-unsubscribe", 9, 1.0)
        answers, read = [False, True], []

        def state(number, **_):
            read.append(number)
            return answers.pop(0)

        self.jobs.subscribed_changes(self.project, [], True, confirm=state)    # Missing, but its read says open.
        self.jobs.subscribed_changes(self.project, [3], False, confirm=state)  # Seen again in a partial listing.
        self.assertEqual({}, self.jobs.confirmed_open)
        self.jobs.subscribed_changes(self.project, [], True, confirm=state)    # Missing again, within the back-off.
        self.assertEqual(read, [3, 3])
        self.assertIsNone(self.jobs.auto_preference(self.project, 3))

    def test_a_read_cut_short_by_the_budget_is_not_backed_off(self):
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, self.project, {1, 2}, True)
            for number in (1, 2):
                auto_preferences.record(db, self.project, number, number, "auto-unsubscribe", 9, 1.0)
        self.jobs.subscribed_changes(self.project, [], True)
        clock, limits = [100.0], []

        def slow(project, number, *, timeout):
            limits.append(timeout)
            clock[0] += 8.5 if number == 1 else timeout  # The second read gets 1.5 s and times out.
            return None

        with patch("cursor_pr.poll.time.monotonic", side_effect=lambda: clock[0]):
            self.jobs.confirm_closures({self.project.key: self.project}, slow)
        self.assertEqual(limits, [5, 1.5])
        self.assertIn((self.project.key, 1), self.jobs.confirmed_open)    # A full read: backed off.
        self.assertNotIn((self.project.key, 2), self.jobs.confirmed_open)  # Cut short: tried next cycle.

    def closed_and_reopened_with_an_unverifiable(self, kind):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="on-push", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        note = self.note(kind, 1, project=project)
        failing = patch("cursor_pr.discovery.exact_gitlab_time", side_effect=ReviewError("note read failed"))
        with closing(sqlite3.connect(self.jobs.path)) as db:
            auto_preferences.reconcile_open(db, project, {3}, True)
            with failing, self.assertLogs("cursor_pr.discovery", level="ERROR"):
                for _ in range(auto_preferences.STATUS_TRIES):  # Its tries before the closure do not count after it.
                    auto_preference_commands(project, 3, [note], db, since)
            auto_preferences.reconcile_open(db, project, set(), True)  # Confirmed closed.
            auto_preferences.reconcile_open(db, project, {3}, True)    # Reopened.
        return project, since, note, failing

    def test_kept_subscribe_that_never_verifies_does_not_hold_the_reopened_change(self):
        project, since, note, failing = self.closed_and_reopened_with_an_unverifiable("/review subscribe")
        with failing, closing(sqlite3.connect(self.jobs.path)) as db, \
                self.assertLogs("cursor_pr.discovery", level="ERROR"):
            for _ in range(auto_preferences.STATUS_TRIES):  # Also after the boundary has sealed.
                _, verified = auto_preference_commands(project, 3, [note], db, since)
                self.assertTrue(verified)  # It could only ever be undecided, which changes no setting.
                self.assertFalse(auto_preferences.boundary_pending(db, project, 3))
        self.assertEqual("on-push", self.jobs.auto_mode(project, 3))
        self.assertTrue(self.jobs.recorded(project.key, 3, 1))  # Given up after its tries.

    def test_kept_stop_that_never_verifies_is_dropped_after_its_tries(self):
        project, since, note, failing = self.closed_and_reopened_with_an_unverifiable("/review unsubscribe")
        with failing, closing(sqlite3.connect(self.jobs.path)) as db, \
                self.assertLogs("cursor_pr.discovery", level="ERROR"):
            for attempt in range(1, auto_preferences.STATUS_TRIES + 1):
                _, verified = auto_preference_commands(project, 3, [note], db, since)
                self.assertEqual(attempt == auto_preferences.STATUS_TRIES, verified)
            self.assertFalse(auto_preferences.boundary_pending(db, project, 3))
        self.assertTrue(self.jobs.recorded(project.key, 3, 1))
        self.assertEqual("on-push", self.jobs.auto_mode(project, 3))  # The project default applies.

    def test_retarget_during_prepublication_command_refresh(self):
        # A later commit on the same target branch is no reason to refuse (the review stays bound to the
        # target commit it compared), but a retarget during the command read is.
        project, base, head, args = self.child_args()
        branch, reads = "main", []

        def snapshot(*_, **__):
            reads.append(None)
            return self.change(project, head, baseRef=branch), base

        def comments(*_, **__):
            nonlocal branch
            if len(reads) == 5:  # The command read between the publication identity checks.
                branch = "release"
            return {3: []}, True

        with seams.seam("automatic_snapshot", automatic, side_effect=snapshot), \
                patch("cursor_pr.discovery.comment_threads", side_effect=comments), \
                patch("cursor_pr.engine.invoke", return_value=dict(findings=[], dropped=[])) as model, \
                patch("cursor_pr.cli.publish") as publish:
            report, code = cli.run_request(args)
        self.assertEqual(("failed", 2), (report["publication"], code))
        self.assertIn("Automatic review eligibility changed", report["publication_error"])
        self.assertTrue(self.jobs.automatic_spent(project.key, 3))
        model.assert_called_once()
        publish.assert_not_called()

    def test_stop_committed_during_inference_snapshot_prevents_monthly_debit(self):
        project, base, head, args = self.child_args()
        args.forge_project = replace(project, monthly_input_tokens=5000)
        reads = []

        def snapshot(*_, **__):
            reads.append(None)
            if len(reads) == 3:
                with closing(sqlite3.connect(self.jobs.path)) as db:
                    auto_preferences.record(db, project, 3, 2, "auto-unsubscribe", 9, 20)
            return self.change(project, head), base

        with seams.seam("automatic_snapshot", automatic, side_effect=snapshot), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: []}, True)), \
                patch("cursor_pr.cli.monthly_budget.reserve_project") as monthly, \
                patch("cursor_pr.engine.invoke") as model, patch("cursor_pr.cli.publish") as publish:
            report, code = cli.run_request(args)
        self.assertEqual(("failed", 2), (report["publication"], code))
        self.assertIn("eligibility changed before inference", report["publication_error"])
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))
        monthly.assert_not_called()
        model.assert_not_called()
        publish.assert_not_called()

    def test_stop_created_after_status_suppresses_inline_publication(self):
        project, base, head, args = self.child_args()
        notes = []

        def status(options, report, *, before_post):
            before_post()
            notes.append(self.note("/review unsubscribe", 2))
            return "posted"

        def inline(options, report, *, before_post):
            with self.assertRaisesRegex(ReviewError, "Automatic review has been disabled"):
                before_post()
            return {"inline_publication": "stale"}

        with seams.seam("automatic_snapshot", automatic, return_value=(self.change(project, head), base)), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: notes}, True)), \
                patch("cursor_pr.engine.invoke", return_value=dict(findings=[], dropped=[])), \
                patch("cursor_pr.cli.publish") as summary, \
                patch("cursor_pr.cli.forge_status.outcome", side_effect=status) as check, \
                patch("cursor_pr.cli.inline.outcome", side_effect=inline) as comments:
            report, code = cli.run_request(args)
        self.assertEqual((0, "posted-or-already-present", "posted", "stale"),
                         (code, report["publication"], report["forge_status"], report["inline_publication"]))
        summary.assert_called_once()
        check.assert_called_once()
        comments.assert_called_once()
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))

    def test_subscription_does_not_override_project_or_change_boundaries(self):
        subscribe = self.note("/review subscribe", 1)
        for changes in ({"draft": True}, {"sourceRepoId": 99}, {"baseRef": "other"}, {"authorId": 99}):
            with self.subTest(changes=changes):
                self.assertEqual(0, self.tick([subscribe], live_changes=changes)[0])
        once = replace(self.project, auto_review=replace(self.project.auto_review, mode="once-when-ready"))
        self.assertEqual(1, self.tick([subscribe], project=once)[0])
        self.assertEqual(0, self.tick([subscribe], project=once, head=NEXT)[0])
        revoked = replace(self.project, requesters=frozenset())
        self.assertEqual("manual", auto_preferences.effective(revoked, self.jobs.auto_preference(revoked, 3)))

    def test_unauthorized_inexact_and_disallowed_commands_leave_default(self):
        no_policy = replace(self.project, auto_review=AutoReview())
        for changes in ({"actor": 11}, {"authorType": "Bot"}, {"updatedAt": "edited"},
                        {"url": "https://github.com/another/repo/pull/3#issuecomment-1"}):
            with self.subTest(changes=changes):
                self.assertEqual((0, []), self.tick([self.note("/review subscribe", 1, **changes)]))
        self.assertEqual((0, []), self.tick([self.note("/review subscribe please", 1)]))
        self.assertEqual((0, []), self.tick([self.note("Please run:\n/review subscribe", 1)]))
        called, receipts = self.tick([self.note("/review subscribe", 1)], project=no_policy)
        self.assertEqual(0, called)
        self.assertIn("needs explicit contributor and target branch allowlists", receipts[0])
        self.assertIsNone(self.jobs.auto_preference(no_policy, 3))

    def test_older_subscribe_cannot_resurrect_stop_discovered_earlier(self):
        self.assertEqual(0, self.tick([self.note("/review unsubscribe", 3)])[0])
        self.assertEqual(0, self.tick([self.note("/review subscribe", 2)])[0])
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(self.project, 3))

    def test_confirmed_close_cleans_preferences_and_does_not_replay_old_comment(self):
        subscribe = self.note("/review subscribe", 1)
        self.assertEqual(1, self.tick([subscribe])[0])
        for complete in (False, True):
            with patch("cursor_pr.discovery.open_changes", return_value=([], complete)):
                poll_project(self.project, self.jobs, self.since[self.project.key])
            self.assertEqual(None if complete else ("subscribed", 9), self.jobs.auto_preference(self.project, 3))
        self.assertEqual((0, []), self.tick([subscribe], head=NEXT))
        self.assertTrue(self.jobs.automatic_spent(self.project.key, 3))

    def test_gitlab_preferences_require_verified_public_notes(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        self.since[project.key] = self.jobs.activated(project.key)
        subscribe, stop = self.note("/review subscribe", 1, project=project), self.note("/review unsubscribe", 2, project=project)
        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=[None, 7]):
            self.assertEqual(0, self.tick([subscribe, stop], project=project)[0])
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))

    def test_unverified_gitlab_subscribe_does_not_replay_after_confirmed_closure(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        self.since[project.key] = self.jobs.activated(project.key)
        activated = self.since[project.key].timestamp()
        old = self.note("/review subscribe", 1, project=project)
        with patch("cursor_pr.discovery.exact_gitlab_time", side_effect=httpx.ConnectError("fixture")):
            self.assertEqual((0, []), self.tick([old], project=project))
        self.assertFalse(self.jobs.recorded(project.key, 3, 1))
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(project, self.jobs, self.since[project.key])
        self.jobs = Jobs(self.state)
        with patch("cursor_pr.discovery.exact_gitlab_time", return_value=activated + 1):
            self.assertEqual((0, []), self.tick([old], project=project))
        self.assertIsNone(self.jobs.auto_preference(project, 3))
        fresh = self.note("/review subscribe", 20, project=project)
        with patch("cursor_pr.discovery.exact_gitlab_time", return_value=activated + 20):
            self.assertEqual(1, self.tick([old, fresh], project=project)[0])

    def test_close_same_second_command_remains_undecided_and_can_be_retried(self):
        self.assertEqual((0, []), self.tick())
        activation = self.since[self.project.key].replace(microsecond=0)
        second = activation + timedelta(seconds=10)
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        timestamp = second.isoformat()
        subscribe = self.note("/review subscribe", 1, createdAt=timestamp, updatedAt=timestamp)
        called, receipts = self.tick([subscribe])
        self.assertEqual(0, called)
        self.assertIn("undecided after closure. Post `/review subscribe` again", receipts[0])
        with closing(sqlite3.connect(self.jobs.path)) as db:
            self.assertEqual("undecided", db.execute(
                """SELECT status FROM requests WHERE project=? AND number=3 AND comment=1""",
                (self.project.key,)).fetchone()[0])
        self.assertEqual((0, []), self.tick([subscribe]))
        fresh = self.note("/review subscribe", 2, at=30)
        self.assertEqual(1, self.tick([subscribe, fresh])[0])

    def test_uncertain_unsubscribe_pauses_automatic_project_until_a_newer_command(self):
        self.tick()
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        stop = self.note("/review unsubscribe", 1, at=3600)
        called, receipts = self.tick([stop], project=project)
        self.assertEqual(0, called)
        self.assertIn("Effective scheduling is `manual`.", receipts[0])
        self.assertIn("Post `/review unsubscribe` again", receipts[0])
        self.assertEqual(0, self.tick([stop, self.note("/review unsubscribe", 2, at=10)], project=project)[0])
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(project, 3))

    def test_unseen_stale_subscription_with_fast_forge_clock_is_undecided(self):
        self.tick()
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        stale = self.note("/review subscribe", 1, at=3600)
        called, receipts = self.tick([stale])
        self.assertEqual(0, called)
        self.assertIsNone(self.jobs.auto_preference(self.project, 3))
        self.assertIn("undecided after closure", receipts[0])
        fresh = self.note("/review subscribe", 2, at=10)
        self.assertEqual(1, self.tick([stale, fresh])[0])

    def test_automatic_waits_for_an_established_reopen_boundary(self):
        self.tick()
        with patch("cursor_pr.discovery.open_changes", return_value=([], True)):
            poll_project(self.project, self.jobs, self.since[self.project.key])
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        self.assertEqual((0, []), self.tick(False, project=project))
        self.assertEqual("manual", self.jobs.auto_mode(project, 3))
        self.jobs = Jobs(self.state)
        self.assertEqual(1, self.tick(project=project)[0])

    def test_manual_review_dispatch_completes_before_deferred_gitlab_verification(self):
        gitlab = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        self.since[gitlab.key] = self.jobs.activated(gitlab.key)
        projects = {project.key: project for project in (gitlab, self.project)}
        notes = {
            gitlab.key: [self.note("/review unsubscribe", 1, project=gitlab),
                         self.note("/review", 2, project=gitlab)],
            self.project.key: [self.note("/review", 1)],
        }
        dispatch = []

        def manual(project, *args):
            dispatch.append(project.key)
            return "reviewed"

        def verify(project, number, note, since, *, deadline):
            self.assertEqual([gitlab.key, self.project.key], dispatch)
            remaining = deadline - time.monotonic()
            self.assertGreater(remaining, 0)
            self.assertLessEqual(remaining, 5)
            return since.timestamp() + 1

        with patch("cursor_pr.discovery.open_changes", return_value=([3], True)), \
                patch("cursor_pr.discovery.comment_threads", side_effect=lambda project, *_: ({3: notes[project.key]}, True)), \
                patch("cursor_pr.discovery.public_gitlab_request", return_value=True), \
                patch("cursor_pr.discovery.exact_gitlab_time", side_effect=verify) as captured:
            cycle(projects, self.state, self.jobs, self.since, runner=manual)
        captured.assert_called_once()
        self.assertEqual(("stopped", 9), self.jobs.auto_preference(gitlab, 3))

    def test_deferred_verification_rotates_after_a_thread_consumes_the_budget(self):
        projects = {
            project.key: project
            for project in (
                project_from(dict(provider="gitlab", url=f"https://gitlab.com/acme/{name}",
                                  checkout=str(self.state), requester_ids=[9]))
                for name in ("first", "second")
            )
        }
        first, second = projects
        since = {key: self.jobs.activated(key) for key in projects}
        deferred = [(first, 3, []), (first, 4, []), (second, 3, [])]
        now = 0
        visited = []

        def verify(project, number, notes, db, active_since, *, deadline, **_):
            nonlocal now
            visited.append((project.key, number))
            if (project.key, number) == (first, 3):
                now = deadline

        with patch("cursor_pr.poll.time.monotonic", side_effect=lambda: now), \
                patch("cursor_pr.poll.auto_preference_commands", side_effect=verify):
            verify_deferred_preferences(projects, self.jobs, since, deferred, lambda: False)
            self.assertEqual([(first, 3)], visited)
            verify_deferred_preferences(projects, self.jobs, since, list(reversed(deferred)), lambda: False)
        self.assertEqual([(first, 3), (first, 4), (second, 3), (first, 3)], visited)

    def test_deferred_verification_reaches_later_note_after_a_timeout_in_the_same_thread(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        key = project.key
        since = self.since[key] = self.jobs.activated(key)
        stop = self.note("/review unsubscribe", 1, project=project)
        subscribe = self.note("/review subscribe", 2, project=project)
        notes = [stop, subscribe]
        visited, now = [], 0

        def detail(command, *, input, timeout, **_):
            nonlocal now
            payload = json.loads(input)
            self.assertEqual(payload["token"], "test")
            comment = int(payload["url"].rpartition("/")[2])
            visited.append(comment)
            if comment == 1:
                now += timeout
                raise subprocess.TimeoutExpired(command, timeout)
            body = json.dumps(dict(
                id=comment, author={"id": 9}, body=subscribe["body"],
                created_at=subscribe["createdAt"], updated_at=subscribe["updatedAt"],
                internal=False, confidential=False, system=False, noteable_type="MergeRequest", noteable_iid=3)).encode()
            return subprocess.CompletedProcess(command, 0, body)

        with patch.dict("os.environ", GITLAB_API_BASE="https://gitlab.com/api/v4"), \
                patch("cursor_pr.discovery.reviewer_token", return_value="test"), \
                patch("cursor_pr.discovery.subprocess.run", side_effect=detail), \
                patch("cursor_pr.discovery.comment_threads", return_value=({3: notes}, True)), \
                patch("cursor_pr.poll.time.monotonic", side_effect=lambda: now), \
                self.assertLogs("cursor_pr.discovery", level="ERROR"):
            work = [(key, 3, notes)]
            verify_deferred_preferences({key: project}, self.jobs, self.since, work, lambda: False)
            self.assertEqual([1], visited)
            self.assertIsNone(self.jobs.auto_preference(project, 3))
            verify_deferred_preferences({key: project}, self.jobs, self.since, work, lambda: False)
            self.assertEqual([1, 2, 1], visited)
            self.assertEqual(("subscribed", 9), self.jobs.auto_preference(project, 3))
            receipt = self.jobs.next(automatic=False)
            self.assertEqual((key, 3, 2), receipt)
            self.assertEqual("auto-subscribe", self.jobs.tier(receipt))
            with closing(sqlite3.connect(self.jobs.path)) as db:
                self.assertFalse(refresh_auto_preferences(project, 3, db, since))

    def test_gitlab_preference_timeout_reaps_a_child_stuck_in_resolution(self):
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/api", checkout=str(self.state),
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        since = self.since[project.key] = self.jobs.activated(project.key)
        stop = self.note("/review unsubscribe", 1, project=project)
        helper = self.state / "stuck_note_reader.py"
        started = self.state / "lookup.pid"
        helper.write_text(f"""
import json
import os
from pathlib import Path
import socket
import sys
import time

assert json.load(sys.stdin)["token"] == "test-token"
assert "test-token" not in sys.argv
assert "test-token" not in os.environ.values()

def stuck_resolver(*_):
    Path({str(started)!r}).write_text(str(os.getpid()))
    print("private-partial-response", flush=True)
    time.sleep(20)

socket.getaddrinfo = stuck_resolver
socket.getaddrinfo("fixture.invalid", 443)
""")
        before = time.monotonic()
        with patch.dict("os.environ", GITLAB_API_BASE="https://gitlab.com/api/v4", REVIEW_GITLAB_TOKEN="test-token"), \
                patch("cursor_pr.discovery.reviewer_token", return_value="test-token"), \
                patch("cursor_pr.discovery.PREFERENCE_NOTE_HELPER", helper), \
                self.assertLogs("cursor_pr.discovery", level="ERROR") as log, \
                closing(sqlite3.connect(self.jobs.path)) as db:
            self.assertEqual((False, False), auto_preference_commands(
                project, 3, [stop], db, since, deadline=before + 0.5))
        self.assertLess(time.monotonic() - before, 2)
        pid = int(started.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertNotIn("private-partial-response", "\n".join(log.output))
        self.assertNotIn("test-token", "\n".join(log.output))
        self.assertIsNone(self.jobs.auto_preference(project, 3))
        self.assertIsNone(self.jobs.next(automatic=False))

    def test_gitlab_preference_reader_caps_the_raw_body(self):
        def response(request):
            self.assertEqual(request.headers["private-token"], "test")
            self.assertEqual(request.headers["accept-encoding"], "identity")
            return httpx.Response(200, stream=httpx.ByteStream(b"x" * (gitlab_note.NOTE_BYTES + 1)))

        client = httpx.Client
        with patch("cursor_pr.gitlab_note.httpx.Client",
                   side_effect=lambda **options: client(transport=httpx.MockTransport(response), **options)):
            with self.assertRaisesRegex(ValueError, "response exceeds its size limit"):
                gitlab_note.read_note("https://gitlab.example.invalid/notes/1", "test")

    def test_earlier_comments_keep_discussion_that_uses_a_receipt_heading(self):
        receipt = auto_preferences.receipt(12, "subscribed", "on-push", True)
        retry = auto_preferences.receipt(13, "undecided", "manual", True, retry="/review unsubscribe")
        quoted = receipt + "How will this change the retry path?"
        prefixed = f"{auto_preferences.RECEIPT_HEADING}14\nCan the review use a different fixture?"
        notes = [dict(body=text) for text in (receipt, retry, quoted, prefixed)]
        self.assertEqual(f"## Comment 1\n{quoted}\n\n## Comment 2\n{prefixed}", context.earlier_comments(notes))
