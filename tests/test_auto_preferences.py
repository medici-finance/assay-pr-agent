from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cursor_pr import auto_preferences, cli
from cursor_pr.config import AutoReview, project_from
from cursor_pr.discovery import poll_project
from cursor_pr.poll import Jobs, cycle
from cursor_pr.source import ReviewError


HEAD = "a" * 40
NEXT = "b" * 40


class AutomaticPreferenceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.project = project_from(dict(provider="github", url="https://github.com/acme/api", checkout=temp.name,
            requester_ids=[9], auto_review=dict(mode="manual", contributors=[7], target_branches=["main"])))
        self.jobs = Jobs(self.state)
        self.since = {self.project.key: self.jobs.activated(self.project.key)}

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

    def test_unsubscribe_overrides_project_and_status_does_not_run_model(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="on-push"))
        stop, status = self.note("/review unsubscribe", 2), self.note("/review status", 3)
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
        self.jobs.record_auto_preference(project, 3, 2, "auto-unsubscribe", 9, 20)
        args = SimpleNamespace(forge_project=project, own_row=True, queue=self.jobs.path, request=job,
                               change=f"{project.slug}#3", expected_change_url=project.change_url(3), expected_head=HEAD)
        with self.assertRaisesRegex(ReviewError, "Automatic review was disabled"):
            cli.claim_head(args, HEAD)
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        with patch("cursor_pr.cli.automatic_snapshot") as snapshot:
            with self.assertRaisesRegex(ReviewError, "Automatic review has been disabled"):
                cli.confirm_automatic_snapshot(args, (self.change(project), HEAD))
            snapshot.assert_not_called()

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
