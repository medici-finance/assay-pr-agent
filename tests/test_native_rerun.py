from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from cursor_pr import cli, native_rerun, queue
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402
from cursor_pr.config import project_from
from cursor_pr.poll import Jobs, cycle


class NativeRerunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.project = project_from(dict(provider="github", url="https://github.com/acme/repo",
                                         requester_ids=[42], checkout=temp.name))
        self.projects = {self.project.key: self.project}
        self.job = self.project.key, 3, -82
        self.head = "a"*40
        self.jobs = Jobs(self.state)

    def payload(self):
        return dict(action="rerequested", repository={"full_name": self.project.slug, "id": 43}, installation={"id": 17},
                    sender={"id": 42, "type": "User", "login": "writer"},
                    check_run=dict(id=82, name=native_rerun.CHECK_NAME, head_sha=self.head,
                                   details_url=self.project.change_url(3), app={"id": 16}))

    def request(self, payload=None):
        return native_rerun.request(payload or self.payload(), self.projects, 16, 17)

    def test_signed_delivery_queues_once_and_stale_head_cannot_reach_model(self):
        payload = self.payload()
        body = json.dumps(payload).encode()
        secret = b"fixture webhook secret"
        signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        with self.assertRaises(ValueError):
            native_rerun.authenticate(body + b" ", signature, secret)
        request = self.request(native_rerun.authenticate(body, signature, secret))
        self.assertEqual(native_rerun.enqueue(self.state, request), "queued")
        self.assertIn("recorded rerun", native_rerun.enqueue(self.state, request))
        self.assertEqual(self.jobs.next(), self.job)
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--queue", str(self.jobs.path), "--request",
                                        self.project.key, "3", "-82"])
        args.own_row = True
        with self.assertRaisesRegex(cli.ReviewError, "interrupted start"):
            cli.claim_head(args, "b"*40)
        self.assertIsNone(cli.claim_head(args, self.head))

    def test_rejects_ghost_unlisted_sender_wrong_check_and_wrong_installation(self):
        for fields in (dict(sender={"id": 42, "type": "User", "login": "ghost"}),
                       dict(sender={"id": 17, "type": "User", "login": "outsider"}),
                       dict(installation={"id": 18}),
                       dict(check_run=dict(self.payload()["check_run"], details_url="https://github.com/other/repo/pull/3"))):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.request(dict(self.payload(), **fields))

    def test_forge_write_project_neither_accepts_nor_dispatches_a_native_rerun(self):
        # Reruns are authorized by the numeric requester list, which forge write access does not use.
        native_rerun.enqueue(self.state, self.request())
        writer = replace(self.project, requester_policy="forge-write")
        with self.assertRaises(ValueError):
            native_rerun.request(self.payload(), {writer.key: writer}, 16, 17)
        with patch.dict(os.environ, {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}), \
             patch.object(native_rerun, "current_repository_id", return_value=43):
            self.assertFalse(native_rerun.still_authorized(self.jobs.path, writer, self.job))
        since = {writer.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.run_review") as review, \
             patch("cursor_pr.poll.writer_reads") as reads:
            cycle({writer.key: writer}, self.state, self.jobs, since)
        review.assert_not_called()
        reads.assert_not_called()
        self.assertIn("use /review", native_rerun.enqueue(self.state, self.request()))

    def test_a_published_summary_alone_does_not_settle_a_native_rerun(self):
        # A summary kept for recovery stands for a comment request, but a native rerun also needs its check.
        import sqlite3
        item = self.request()

        def started_with_summary():
            native_rerun.enqueue(self.state, item)
            self.assertEqual(self.jobs.next(), self.job)
            with sqlite3.connect(self.jobs.path) as db:
                db.execute("""UPDATE requests SET head=?, fallback_head=?, fallback_status='reviewed'
                    WHERE project=? AND number=? AND comment=?""", (self.head, self.head, *self.job))

        started_with_summary()
        self.assertEqual(self.jobs.finish(self.job, "failed"), "failed")
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("DELETE FROM requests")
            db.execute("DELETE FROM native_reruns")
        started_with_summary()
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE requests SET attempts=2")
        Jobs(self.state)  # A restart finds the row still started.
        self.assertIn("use /review", native_rerun.enqueue(self.state, item))

    def test_a_row_awaiting_revalidation_is_queued_again_when_a_later_dispatch_raises(self):
        import sqlite3
        native_rerun.enqueue(self.state, self.request())
        later = dict(self.payload(), check_run=dict(self.payload()["check_run"], id=83))
        native_rerun.enqueue(self.state, self.request(later))
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}

        def dispatch(project, state, jobs, job, *args, **kwargs):
            if job == self.job:
                jobs.next(job)
                return "revalidate"
            raise sqlite3.OperationalError("database is locked")

        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.dispatch_review", side_effect=dispatch), \
             self.assertRaises(sqlite3.OperationalError):
            cycle(self.projects, self.state, self.jobs, since)
        with sqlite3.connect(self.jobs.path) as db:
            status = db.execute("SELECT status FROM requests WHERE comment=?", (self.job[2],)).fetchone()[0]
        self.assertEqual(status, "queued")

    def test_dispatch_rechecks_sender_and_does_not_mark_a_forge_comment(self):
        native_rerun.enqueue(self.state, self.request())
        project = replace(self.project, requesters=frozenset({27}))
        runner, ack = Mock(), Mock()
        since = {project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.run_review") as review:
            cycle({project.key: project}, self.state, self.jobs, since, runner, ack)
        runner.assert_not_called()
        review.assert_not_called()
        ack.starting.assert_not_called()
        ack.finished.assert_not_called()

    def test_failed_check_rerun_dispatches_through_the_normal_head_bound_runner(self):
        item = self.request(dict(self.payload(), check_run=dict(self.payload()["check_run"], conclusion="failure")))
        self.assertEqual(native_rerun.enqueue(self.state, item), "queued")
        ack = Mock()
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        outcome = json.dumps(dict(state="reviewed", publication="posted-or-already-present", forge_status="posted")).encode()

        runner = Mock()
        with patch.dict(os.environ, {native_rerun.APP_ID: "016", native_rerun.INSTALL_ID: " 17 "}), \
             patch("cursor_pr.poll.poll_project"), patch.object(native_rerun, "current_repository_id", return_value=43), \
             patch("cursor_pr.poll.supervised", return_value=outcome) as child:
            self.assertTrue(native_rerun.still_authorized(self.jobs.path, self.project, self.job))
            cycle(self.projects, self.state, self.jobs, since, runner=runner, ack=ack)
        runner.assert_not_called()
        child.assert_called_once()
        argv = child.call_args.args[0]
        self.assertIn("--forge-status", argv)
        self.assertIn("-82", argv)
        ack.starting.assert_not_called()
        ack.finished.assert_not_called()
        self.assertIn("recorded rerun", native_rerun.enqueue(self.state, item))

    def test_native_rerun_is_pinned_to_its_signed_head_without_a_new_head_retry(self):
        # Review of 61f53cb (medium, Head drift): with inline comments on, a moved head could get a second
        # review of the new SHA and a check for it. The rerun reviews only the signed head or ends failed.
        native_rerun.enqueue(self.state, self.request())
        self.jobs.enqueue(self.project.key, 3, 91)
        report = dict(state="reviewed", publication="posted-or-already-present", forge_status="posted",
                      head=self.head)
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch.object(native_rerun, "still_authorized", return_value=True), \
             patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()) as child:
            cycle(self.projects, self.state, self.jobs, since)
        calls = {call.args[0][call.args[0].index("--request") + 3]: call.args[0] for call in child.call_args_list}
        native, comment = calls["-82"], calls["91"]
        self.assertEqual(native[native.index("--expected-head") + 1], self.head)
        self.assertNotIn("--expected-head", comment)
        with patch.dict(os.environ, {"REVIEW_INLINE_COMMENTS": "1"}):
            self.assertFalse(cli.replacement_allowed(cli.parser().parse_args(native[4:])))
            self.assertTrue(cli.replacement_allowed(cli.parser().parse_args(comment[4:])))

    def test_signed_head_read_of_a_busy_queue_is_retried_not_failed(self):
        import sqlite3
        native_rerun.enqueue(self.state, self.request())
        with patch.object(native_rerun.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")), \
             self.assertRaises(native_rerun.RevalidationUnavailable):
            native_rerun.signed_head(self.jobs.path, self.job)

    def test_a_pending_rerun_is_not_answered_as_consumed(self):
        item = self.request()
        native_rerun.enqueue(self.state, item)
        message = native_rerun.enqueue(self.state, item)
        self.assertIn("pending", message)
        self.assertNotIn("/review", message)

    def test_a_comment_request_keeps_the_published_head_whatever_its_state(self):
        from cursor_pr import poll
        report = dict(state="failed", publication="posted-or-already-present", head=self.head)
        with patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()):
            self.assertEqual(poll.run_review(self.project, 3, self.state, "regular", 91, with_head=True),
                             ("failed", self.head))

    def test_child_carries_the_signed_repository_id_and_refuses_another(self):
        # Review of f37afba (medium, Repository binding): a same-named replacement repository with the same
        # pull request number and head must not be reviewed or published to.
        native_rerun.enqueue(self.state, self.request())
        report = dict(state="reviewed", publication="posted-or-already-present", forge_status="posted",
                      head=self.head)
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch.object(native_rerun, "still_authorized", return_value=True), \
             patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()) as child:
            cycle(self.projects, self.state, self.jobs, since)
        argv = child.call_args.args[0]
        self.assertEqual(argv[argv.index("--expected-repository-id") + 1], "43")
        args = cli.parser().parse_args(argv[4:])
        args.forge_project = self.project
        with patch.object(native_rerun, "pull_binding", return_value=(43, self.head)):
            cli.confirm_repository(args, self.head)
        for binding, message in (((44, self.head), "repository"), ((43, "b"*40), "moved")):
            with self.subTest(binding=binding), patch.object(native_rerun, "pull_binding", return_value=binding), \
                 self.assertRaisesRegex(cli.ReviewError, message):
                cli.confirm_repository(args, self.head)

    def test_child_checks_the_repository_again_before_publishing(self):
        import sqlite3
        item = self.request()
        native_rerun.enqueue(self.state, item)
        project = dict(provider="github", url=self.project.url, requester_ids=[42], checkout=str(self.state))
        env = dict(CURSOR_REVIEW_POLLER_CHILD="1", REVIEW_STATE_DIR=str(self.state),
                   REVIEW_FORGE_PROJECT=json.dumps(project), REVIEW_FORGE_STATUS="0")
        argv = ["cursor-review", "--repo", str(self.state), "--change", "acme/repo#3", "--post",
                "--forge-status", "--expected-head", self.head, "--expected-repository-id", "43",
                "--max-input-tokens", "6000", "--queue", str(self.jobs.path), "--request", self.project.key, "3", "-82"]
        report = dict(state="reviewed", head=self.head, provider="cursor", cursor_invocations=1, cursor_usage=None)
        for repository, published in ((43, True), (44, False)):
            with self.subTest(repository=repository):
                with sqlite3.connect(self.jobs.path) as db:
                    db.execute("UPDATE requests SET status='queued', attempts=0, prepared=NULL")
                self.assertEqual(self.jobs.next(), self.job)
                with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), \
                     patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO), \
                     patch.object(cli, "execute", return_value=(report, 0)), patch.object(cli, "publish") as publish, \
                     patch.object(cli.receipt, "build", return_value={}), \
                     patch.object(cli.inline, "outcome", return_value={}), patch.object(cli.forge_status, "post"), \
                     patch.object(native_rerun, "pull_binding", return_value=(repository, self.head)):
                    cli.main()
                self.assertEqual(publish.called, published)

    def test_publication_check_reads_no_head_without_an_expected_repository(self):
        # A /help answer or map report has no head; only a pinned rerun is checked before publication.
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--post"])
        args.forge_project = self.project
        cli.confirm_publication(args, {}, 0)
        args.expected_repository_id = 43
        with patch.object(native_rerun, "pull_binding", return_value=(44, self.head)), \
             self.assertRaisesRegex(cli.ReviewError, "repository"):
            cli.confirm_publication(args, {"head": self.head}, 0)
        # A report without a head publishes nothing, so its own failure is not replaced by a mismatch.
        with patch.object(native_rerun, "pull_binding", return_value=(43, self.head)) as binding:
            cli.confirm_publication(args, {}, 0)
        binding.assert_not_called()

    def test_notifying_a_failed_rerun_never_raises(self):
        native_rerun.enqueue(self.state, self.request())
        with patch.object(native_rerun, "current_repository_id", side_effect=TypeError("unexpected shape")), \
             self.assertLogs(native_rerun.log, "WARNING"):
            self.assertFalse(native_rerun.notify_failure(self.jobs.path, self.project, self.job))

    def test_once_the_repository_id_is_known_no_call_addresses_the_repository_by_name(self):
        # Review of 4f67142 (high, Repository race): a slug-addressed call can reach a same-named replacement.
        from cursor_pr import forge_status
        native_rerun.enqueue(self.state, self.request())
        urls = []

        def answer(url, **kwargs):
            urls.append(url)
            request = httpx.Request("GET", url)
            if url.endswith("/repositories/43"):
                return httpx.Response(200, json={"id": 43, "full_name": self.project.slug}, request=request)
            if url.endswith("/pulls/3"):
                return httpx.Response(200, json={"base": {"repo": {"id": 43, "full_name": self.project.slug}},
                                                 "head": {"sha": self.head}},
                                      request=request)
            return httpx.Response(201, json={}, request=request)

        scope = {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}
        with patch.dict(os.environ, scope), patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
             patch.object(native_rerun.httpx, "get", side_effect=answer), \
             patch.object(native_rerun.httpx, "post", side_effect=answer):
            self.assertTrue(native_rerun.still_authorized(self.jobs.path, self.project, self.job))
            self.assertEqual(native_rerun.pull_binding(self.project, 3, 43), (43, self.head))
            self.assertTrue(native_rerun.notify_failure(self.jobs.path, self.project, self.job))
        self.assertIn("https://api.github.com/repositories/43/issues/3/comments", urls)
        self.assertTrue(all(url.startswith("https://api.github.com/repositories/43") for url in urls), urls)
        # A renamed or replaced repository's ID now has another name: it is not the configured one.
        with patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
             patch.object(native_rerun.httpx, "get", return_value=httpx.Response(
                 200, json={"id": 43, "full_name": "acme/renamed"}, request=httpx.Request("GET", "https://x"))):
            self.assertIsNone(native_rerun.current_repository_id(self.project, 43))
        # The child's own check is published by ID as well.
        self.assertEqual(forge_status.check_runs_endpoint(self.project.slug, 43),
                         "https://api.github.com/repositories/43/check-runs")
        self.assertEqual(forge_status.check_runs_endpoint(self.project.slug, None),
                         f"https://api.github.com/repos/{self.project.slug}/check-runs")

    def test_usage_is_recorded_when_the_publication_check_refuses(self):
        # Review of 4f67142 (medium, Usage accounting): the spend of a finished review must count even if a
        # moved head or a lookup failure stops its publication.
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--post", "--queue", str(self.jobs.path),
                                        "--request", self.project.key, "3", "-82", "--expected-repository-id", "43"])
        args.forge_project, args.usage_attempt = self.project, object()
        report = {"head": self.head}
        for failure in (dict(return_value=(43, "b"*40)), dict(side_effect=httpx.ReadTimeout("slow"))):
            with self.subTest(failure=failure), patch.object(native_rerun, "pull_binding", **failure), \
                 seams.seam("prepare_publication", queue) as prepare, self.assertRaises(cli.ReviewError):
                cli.confirm_publication(args, report, 0)
            prepare.assert_called_once_with(args, report, 0, publication=False)
        with patch.object(native_rerun, "pull_binding", return_value=(43, self.head)), \
             seams.seam("prepare_publication", queue) as prepare:
            cli.confirm_publication(args, report, 0)
        prepare.assert_not_called()  # The ordinary publication records it once.

    def test_the_pull_request_read_by_id_also_requires_the_configured_name(self):
        # A repository renamed during the review keeps its ID; the name-addressed reads then reach another.
        request = httpx.Request("GET", "https://api.github.com/repositories/43/pulls/3")
        for name, expected in ((self.project.slug, 43), ("acme/renamed", None)):
            pull = {"base": {"repo": {"id": 43, "full_name": name}}, "head": {"sha": self.head}}
            with self.subTest(name=name), patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
                 patch.object(native_rerun.httpx, "get", return_value=httpx.Response(200, json=pull, request=request)):
                self.assertEqual(native_rerun.pull_binding(self.project, 3, 43), (expected, self.head))

    def test_a_usage_queue_fault_does_not_hide_the_refusal(self):
        import sqlite3
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--post", "--queue", str(self.jobs.path),
                                        "--request", self.project.key, "3", "-82", "--expected-repository-id", "43"])
        args.forge_project, args.usage_attempt = self.project, object()
        with patch.object(native_rerun, "pull_binding", return_value=(44, self.head)), \
             patch.object(cli, "prepare_publication", side_effect=sqlite3.OperationalError("database is locked")), \
             patch("sys.stderr", new_callable=io.StringIO), self.assertRaisesRegex(cli.ReviewError, "repository"):
            cli.confirm_publication(args, {"head": self.head}, 0)

    def test_a_failure_after_the_check_posted_keeps_the_published_summary(self):
        import sqlite3
        item = self.request()
        native_rerun.enqueue(self.state, item)
        self.assertEqual(self.jobs.next(), self.job)
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE requests SET head=?, fallback_head=?, fallback_status='reviewed'", (self.head, self.head))
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--queue", str(self.jobs.path),
                                        "--request", self.project.key, "3", "-82"])
        args.own_row, args.check_posted = True, True
        cli.settle_failure(args)
        # Settled to its published summary at once, so a poller that gets no report cannot mark it failed.
        with sqlite3.connect(self.jobs.path) as db:
            self.assertEqual(db.execute("SELECT status FROM requests").fetchone(), ("reviewed",))
        self.assertEqual(self.jobs.finish(self.job, "failed"), "reviewed")

    def test_a_head_moved_before_publication_is_reported_as_moved(self):
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--post", "--expected-repository-id", "43"])
        args.forge_project = self.project
        with patch.object(native_rerun, "pull_binding", return_value=(43, "b"*40)), \
             self.assertRaisesRegex(cli.ReviewError, cli.MOVED):
            cli.confirm_repository(args, self.head)
        with patch.object(native_rerun, "pull_binding", return_value=(None, self.head)), \
             self.assertRaisesRegex(cli.ReviewError, "repository"):
            cli.confirm_repository(args, self.head)

    def test_a_skipped_check_is_not_blamed_on_check_publication(self):
        native_rerun.enqueue(self.state, self.request())
        report = dict(state="reviewed", publication="posted-or-already-present", forge_status="skipped",
                      head=self.head)
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch.object(native_rerun, "still_authorized", return_value=True), \
             patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()), \
             patch.object(native_rerun, "notify_failure") as notify:
            cycle(self.projects, self.state, self.jobs, since)
        self.assertEqual(notify.call_args.args[3], "review")

    def test_a_failed_claim_release_keeps_the_post_error(self):
        native_rerun.enqueue(self.state, self.request())
        with patch.object(native_rerun, "current_repository_id", return_value=43), \
             patch.object(native_rerun, "post_comment", side_effect=httpx.ReadTimeout("slow")), \
             patch.object(native_rerun, "release_notice", side_effect=OSError("read-only")), \
             self.assertLogs(native_rerun.log, "WARNING") as logs:
            self.assertFalse(native_rerun.notify_failure(self.jobs.path, self.project, self.job))
        self.assertTrue(any("ReadTimeout" in line for line in logs.output), logs.output)

    def test_a_failed_rerun_posts_one_comment_naming_its_head(self):
        # Revision 3 step-back: the notice is a comment, which cannot satisfy or block a required check.
        native_rerun.enqueue(self.state, self.request())
        report = dict(state="reviewed", publication="posted-or-already-present", forge_status="failed",
                      forge_status_certain=True, head=self.head)
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch.object(native_rerun, "still_authorized", return_value=True), \
             patch.object(native_rerun, "current_repository_id", return_value=43), \
             patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()), \
             patch.object(native_rerun, "post_comment") as post:
            cycle(self.projects, self.state, self.jobs, since)
            # The child and the poller may both try; the queue records one notice per request and head.
            self.assertFalse(native_rerun.notify_failure(self.jobs.path, self.project, self.job, "review"))
        post.assert_called_once()
        project, number, body, repository = post.call_args.args
        self.assertEqual((project, number, repository), (self.project, 3, 43))
        self.assertEqual(body, f"The re-run requested from the check for {self.head[:7]} could not start: its "
                               "replacement check could not be published. Comment `/review` to review this head.")

    def test_a_notice_that_could_not_be_posted_can_be_posted_later(self):
        native_rerun.enqueue(self.state, self.request())
        with patch.object(native_rerun, "current_repository_id", return_value=43), \
             patch.object(native_rerun, "post_comment", side_effect=[httpx.ReadTimeout("slow"), None]) as post, \
             self.assertLogs(native_rerun.log, "WARNING"):
            self.assertFalse(native_rerun.notify_failure(self.jobs.path, self.project, self.job))
        with patch.object(native_rerun, "current_repository_id", return_value=43), \
             patch.object(native_rerun, "post_comment") as post:
            self.assertTrue(native_rerun.notify_failure(self.jobs.path, self.project, self.job))
        post.assert_called_once()

    def test_no_notice_goes_to_a_repository_that_is_not_the_signed_one(self):
        native_rerun.enqueue(self.state, self.request())
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        for identity in (44, None, native_rerun.RevalidationUnavailable()):
            with self.subTest(identity=identity):
                import sqlite3
                with sqlite3.connect(self.jobs.path) as db:
                    db.execute("UPDATE requests SET status='queued', attempts=0")
                lookup = dict(side_effect=identity) if isinstance(identity, Exception) else dict(return_value=identity)
                with patch("cursor_pr.poll.poll_project"), patch.dict(os.environ, {native_rerun.APP_ID: "16",
                                                                                     native_rerun.INSTALL_ID: "17"}), \
                     patch.object(native_rerun, "current_repository_id", **lookup), \
                     patch("cursor_pr.poll.supervised") as child, patch.object(native_rerun, "post_comment") as post:
                    cycle(self.projects, self.state, self.jobs, since)
                child.assert_not_called()
                post.assert_not_called()

    def test_no_notice_without_knowing_the_child_did_not_post_one(self):
        # A child that ended without a report may already have posted its passing check; a rerun refused at
        # dispatch was not authorized to change the check at all.
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        for case in ("no report", "refused"):
            with self.subTest(case=case):
                import sqlite3
                with sqlite3.connect(self.jobs.path) as db:
                    db.execute("DELETE FROM requests")
                    db.execute("DELETE FROM native_reruns") if case == "refused" else None
                native_rerun.enqueue(self.state, self.request()) if case == "no report" else None
                if case == "refused":
                    native_rerun.enqueue(self.state, self.request())
                authorized = case == "no report"
                with patch("cursor_pr.poll.poll_project"), \
                     patch.object(native_rerun, "still_authorized", return_value=authorized), \
                     patch.object(native_rerun, "current_repository_id", return_value=43), \
                     patch("cursor_pr.poll.supervised", return_value=b"not a report"), \
                     patch.object(native_rerun, "post_comment") as post:
                    cycle(self.projects, self.state, self.jobs, since)
                post.assert_not_called()

    def test_a_child_that_fails_before_its_check_reports_the_failed_rerun(self):
        item = self.request()
        native_rerun.enqueue(self.state, item)
        self.assertEqual(self.jobs.next(), self.job)
        project = dict(provider="github", url=self.project.url, requester_ids=[42], checkout=str(self.state))
        env = dict(CURSOR_REVIEW_POLLER_CHILD="1", REVIEW_STATE_DIR=str(self.state),
                   REVIEW_FORGE_PROJECT=json.dumps(project), REVIEW_FORGE_STATUS="0")
        argv = ["cursor-review", "--repo", str(self.state), "--change", "acme/repo#3", "--post", "--forge-status",
                "--expected-head", self.head, "--max-input-tokens", "6000", "--queue", str(self.jobs.path),
                "--request", self.project.key, "3", "-82"]
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), patch("sys.stderr", new_callable=io.StringIO), \
             patch.object(cli, "run_request", side_effect=cli.ReviewError("Forge change moved from the requested head")), \
             patch.object(native_rerun, "notify_failure") as notify:
            self.assertEqual(cli.main(), 2)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[2:], (self.job, "moved"))

    def test_the_child_failure_path_settles_a_native_row_and_clears_its_receipt(self):
        import sqlite3
        from cursor_pr.source import replacement_receipt
        item = self.request()
        native_rerun.enqueue(self.state, item)
        self.assertEqual(self.jobs.next(), self.job)
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE requests SET head=?, fallback_head=?, fallback_status='reviewed'", (self.head, self.head))
        receipt = replacement_receipt(self.state, self.job, self.head)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text("reviewed")
        project = dict(provider="github", url=self.project.url, requester_ids=[42], checkout=str(self.state))
        env = dict(CURSOR_REVIEW_POLLER_CHILD="1", REVIEW_STATE_DIR=str(self.state),
                   REVIEW_FORGE_PROJECT=json.dumps(project), REVIEW_FORGE_STATUS="0")
        argv = ["cursor-review", "--repo", str(self.state), "--change", "acme/repo#3", "--post", "--forge-status",
                "--max-input-tokens", "6000", "--queue", str(self.jobs.path), "--request", self.project.key, "3", "-82"]
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), patch("sys.stderr", new_callable=io.StringIO), \
             patch.object(cli, "run_request", side_effect=cli.ReviewError("forge unavailable")), \
             patch.object(cli, "claim_head", return_value=None):
            self.assertEqual(cli.main(), 2)
        self.assertIn("use /review", native_rerun.enqueue(self.state, item))
        self.assertFalse(receipt.exists())
        # The poller clears it as well when it settles a native rerun itself.
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE requests SET status='started', fallback_head=?, fallback_status='reviewed'",
                       (self.head,))
        receipt.write_text("reviewed")
        self.assertEqual(self.jobs.finish(self.job, "failed"), "failed")
        self.assertFalse(receipt.exists())

    def test_a_failing_requeue_after_a_clean_loop_is_raised(self):
        import sqlite3
        native_rerun.enqueue(self.state, self.request())
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.dispatch_review", return_value="revalidate"), \
             patch.object(self.jobs, "retry_native_validation", side_effect=sqlite3.OperationalError("requeue failure")), \
             self.assertRaisesRegex(sqlite3.OperationalError, "requeue failure"):
            cycle(self.projects, self.state, self.jobs, since)

    def test_a_failing_requeue_does_not_hide_the_dispatch_error(self):
        import sqlite3
        native_rerun.enqueue(self.state, self.request())
        later = dict(self.payload(), check_run=dict(self.payload()["check_run"], id=83))
        native_rerun.enqueue(self.state, self.request(later))
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}

        def dispatch(project, state, jobs, job, *args, **kwargs):
            if job == self.job:
                return "revalidate"
            raise sqlite3.OperationalError("original dispatch failure")

        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.dispatch_review", side_effect=dispatch), \
             patch.object(self.jobs, "retry_native_validation", side_effect=OSError("requeue failure")), \
             self.assertLogs("cursor_pr.poll", "ERROR"), \
             self.assertRaisesRegex(sqlite3.OperationalError, "original dispatch failure"):
            cycle(self.projects, self.state, self.jobs, since)

    def test_a_check_post_failure_is_certain_only_for_a_rejection(self):
        # Review of 3a81fa9 (medium, False notice): a timed-out POST may have created the check.
        from cursor_pr import forge_status
        request = httpx.Request("POST", "https://api.github.com/repositories/43/check-runs")
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--post", "--forge-status"])
        args.forge_project = self.project
        for error, certain in ((httpx.HTTPStatusError("bad", request=request,
                                                      response=httpx.Response(422, request=request)), True),
                               (cli.ReviewError("withheld by the publication policy"), True),
                               (httpx.HTTPStatusError("busy", request=request,
                                                      response=httpx.Response(502, request=request)), False),
                               (httpx.ReadTimeout("slow"), False),
                               # Review of 45f95f3 (medium, Missing notice): no request was sent.
                               (httpx.ConnectTimeout("no route"), True), (httpx.ConnectError("refused"), True)):
            with self.subTest(error=type(error).__name__), patch.object(forge_status, "post", side_effect=error), \
                 self.assertLogs(forge_status.log, "WARNING"):
                self.assertEqual(forge_status.outcome(args, {"source": self.project.change_url(3)}), "failed")
                self.assertEqual(args.forge_status_certain, certain)

    def test_an_ambiguous_check_failure_posts_no_notice_when_the_check_exists(self):
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        for certain, exists, posted in ((True, None, True), (False, True, False), (False, False, True)):
            with self.subTest(certain=certain, exists=exists):
                import sqlite3
                with sqlite3.connect(self.jobs.path) as db:
                    db.execute("DELETE FROM requests")
                    for table in ("native_reruns", "native_notices"):
                        db.execute(f"DROP TABLE IF EXISTS {table}")
                native_rerun.enqueue(self.state, self.request())
                report = dict(state="reviewed", publication="posted-or-already-present", forge_status="failed",
                              forge_status_certain=certain, head=self.head)
                lookup = dict(return_value=exists) if exists is not None else dict(side_effect=AssertionError)
                with patch("cursor_pr.poll.poll_project"), \
                     patch.object(native_rerun, "still_authorized", return_value=True), \
                     patch.object(native_rerun, "current_repository_id", return_value=43), \
                     patch.object(native_rerun, "our_check_exists", **lookup), \
                     patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()), \
                     patch.object(native_rerun, "post_comment") as post:
                    cycle(self.projects, self.state, self.jobs, since)
                self.assertEqual(post.called, posted)

    def test_our_check_lookup_matches_only_this_reruns_external_id(self):
        # Review of d5193ac (medium, Unrelated check): a separate /review run of the same check on the head
        # is not this rerun's replacement, so the notice is still posted.
        from cursor_pr import forge_status
        ours = forge_status.rerun_external_id(82, self.head)
        self.assertEqual(ours, forge_status.rerun_external_id(82, self.head))
        self.assertNotEqual(ours, forge_status.rerun_external_id(83, self.head))
        self.assertNotEqual(ours, forge_status.rerun_external_id(82, "b"*40))
        review = {"id": 90, "app": {"id": 16}, "external_id": None}
        runs = {"check_runs": [review, {"id": 91, "app": {"id": 99}, "external_id": ours}]}
        scope = {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}
        urls = []

        def answer(request):
            urls.append(str(request.url))
            return httpx.Response(200, json=runs)

        lookups = lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer))
        with patch.dict(os.environ, scope), patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
             patch.object(native_rerun, "lookup_client", lookups):
            # A /review run and another App's run with our ID do not count.
            self.assertFalse(native_rerun.our_check_exists(self.project, self.head, 43, 82))
            runs["check_runs"].append({"id": 92, "app": {"id": 16}, "external_id": ours})
            self.assertTrue(native_rerun.our_check_exists(self.project, self.head, 43, 82))
        self.assertTrue(all(url.startswith("https://api.github.com/repositories/43/commits/") for url in urls), urls)
        # The notice is posted when the only newer run is the /review one.
        native_rerun.enqueue(self.state, self.request())
        runs["check_runs"] = [review]
        with patch.dict(os.environ, scope), patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
             patch.object(native_rerun, "lookup_client", lookups), \
             patch.object(native_rerun, "current_repository_id", return_value=43), \
             patch.object(native_rerun, "post_comment") as post:
            self.assertTrue(native_rerun.notify_failure(self.jobs.path, self.project, self.job, "check", verify=True))
        post.assert_called_once()

    def test_a_trickling_check_lookup_cannot_stall_the_poller(self):
        # Review of bc2888e (medium, Poller stall): the lookup had only httpx's per-step timeout.
        import asyncio, time as clock

        class Trickle(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    await asyncio.sleep(0.05)
                    yield b" "

        lookups = lambda: httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Trickle())))
        native_rerun.enqueue(self.state, self.request())
        scope = {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}
        started = clock.monotonic()
        with patch.dict(os.environ, scope), patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
             patch.object(native_rerun, "lookup_client", lookups), patch.object(native_rerun, "LOOKUP_SECONDS", 0.3), \
             patch.object(native_rerun, "current_repository_id", return_value=43), \
             patch.object(native_rerun, "post_comment") as post, self.assertLogs(native_rerun.log, "WARNING"):
            # A lookup that runs out of time counts as a failed read: nothing is posted.
            self.assertFalse(native_rerun.notify_failure(self.jobs.path, self.project, self.job, "check", verify=True))
        self.assertLess(clock.monotonic() - started, 1.5)
        post.assert_not_called()

    def test_a_rerun_check_carries_its_external_id(self):
        from cursor_pr import forge_status
        value = dict(state="reviewed", source=self.project.change_url(3), head=self.head, findings=[])
        body = forge_status.github(value, value["source"], "t", "d", self.head, external_id="x")
        self.assertEqual(body["external_id"], "x")
        self.assertNotIn("external_id", forge_status.github(value, value["source"], "t", "d", self.head))
        args = cli.parser().parse_args(["--change", "acme/repo#3", "--post", "--forge-status", "--request",
                                        self.project.key, "3", "-82"])
        self.assertEqual(forge_status.request_external_id(args, self.head), forge_status.rerun_external_id(82, self.head))
        comment = cli.parser().parse_args(["--change", "acme/repo#3", "--post", "--request", self.project.key, "3", "91"])
        self.assertIsNone(forge_status.request_external_id(comment, self.head))

    def test_a_repository_pin_requires_a_change(self):
        # Review of 3a81fa9 (low, Ignored pin): a local review would ignore it.
        with patch("sys.argv", ["cursor-review", "--base", "main", "--expected-repository-id", "43"]), \
             patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            cli.main()

    def test_parent_requires_the_replacement_check_even_if_the_summary_posted(self):
        item = self.request()
        native_rerun.enqueue(self.state, item)
        report = dict(state="reviewed", publication="posted-or-already-present", forge_status="failed")
        since = {self.project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"), patch.object(native_rerun, "still_authorized", return_value=True), \
             patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()):
            cycle(self.projects, self.state, self.jobs, since)
        self.assertIn("use /review", native_rerun.enqueue(self.state, item))

    def test_child_keeps_failed_check_outcome_before_returning_its_report(self):
        item = self.request()
        native_rerun.enqueue(self.state, item)
        self.assertEqual(self.jobs.next(), self.job)
        project = dict(provider="github", url=self.project.url, requester_ids=[42], checkout=str(self.state))
        env = dict(CURSOR_REVIEW_POLLER_CHILD="1", REVIEW_STATE_DIR=str(self.state),
                   REVIEW_FORGE_PROJECT=json.dumps(project), REVIEW_FORGE_STATUS="0")
        argv = ["cursor-review", "--repo", str(self.state), "--change", "acme/repo#3", "--post",
                "--forge-status", "--max-input-tokens", "6000", "--queue", str(self.jobs.path),
                "--request", self.project.key, "3", "-82"]
        report = dict(state="reviewed", head=self.head, provider="cursor", cursor_invocations=1, cursor_usage=None)
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), \
             patch("sys.stdout", new_callable=io.StringIO) as output, \
             patch.object(cli, "execute", return_value=(report, 0)), patch.object(cli, "publish") as publish, \
             patch.object(cli.receipt, "build", return_value={}), patch.object(cli.inline, "outcome", return_value={}), \
             patch.object(cli.forge_status, "post", side_effect=OSError), self.assertLogs(cli.forge_status.log):
            self.assertEqual(cli.main(), 2)
        publish.assert_called_once()
        self.assertEqual(json.loads(output.getvalue())["forge_status"], "failed")
        self.assertIn("use /review", native_rerun.enqueue(self.state, item))
        self.assertIsNone(self.jobs.next())

    def test_repo_identity_and_configured_check_url_allow_forge_equivalent_case(self):
        payload = self.payload()
        payload["repository"]["full_name"] = "Acme/Repo"
        payload["check_run"]["details_url"] = "https://github.com/Acme/Repo/pull/3"
        self.assertEqual(self.request(payload)[:2], (self.project.key, 3))

    def test_failed_rerun_is_distinguished_without_reopening_a_signed_delivery(self):
        item = self.request()
        self.assertEqual(native_rerun.enqueue(self.state, item), "queued")
        self.assertEqual(self.jobs.next(), self.job)
        self.jobs.finish(self.job, "failed")
        self.assertIn("use /review", native_rerun.enqueue(self.state, item))
        self.assertIsNone(self.jobs.next())

    def test_transient_lookup_and_queue_faults_are_retried_not_denied(self):
        import sqlite3
        native_rerun.enqueue(self.state, self.request())
        request = httpx.Request("GET", "https://api.github.com/repos/acme/repo")
        secondary = httpx.Response(403, request=request,
                                   json={"message": "You have exceeded a secondary rate limit. Please wait."})
        proxy_page = httpx.Response(200, text="<html>Bad gateway</html>", request=request)
        scope = {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}
        with patch.dict(os.environ, scope), patch.object(native_rerun, "reviewer_token", return_value="fixture"):
            for response in (secondary, proxy_page):
                with self.subTest(status=response.status_code), \
                     patch.object(native_rerun.httpx, "get", return_value=response), \
                     self.assertRaises(native_rerun.RevalidationUnavailable):
                    native_rerun.still_authorized(self.jobs.path, self.project, self.job)
            # A plain refusal is still a denial.
            denied = httpx.Response(403, request=request, json={"message": "Resource not accessible by integration"})
            with patch.object(native_rerun.httpx, "get", return_value=denied):
                self.assertFalse(native_rerun.still_authorized(self.jobs.path, self.project, self.job))
            with patch.object(native_rerun.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")), \
                 self.assertRaises(native_rerun.RevalidationUnavailable):
                native_rerun.still_authorized(self.jobs.path, self.project, self.job)

    def test_a_consumed_rerun_points_the_caller_at_review(self):
        import sqlite3
        item = self.request()
        native_rerun.enqueue(self.state, item)
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE requests SET status='reviewed'")
        message = native_rerun.enqueue(self.state, item)
        self.assertIn("recorded rerun", message)
        self.assertIn("/review", message)

    def test_temporary_repository_lookup_waits_for_next_cycle_without_starving_comments(self):
        item = self.request()
        native_rerun.enqueue(self.state, item)
        self.jobs.enqueue(self.project.key, 3, 91)
        runner = Mock(return_value="reviewed")
        request = httpx.Request("GET", "https://api.github.com/repos/acme/repo")
        unavailable = httpx.Response(503, request=request)
        restored = httpx.Response(200, json={"id": 43, "full_name": self.project.slug}, request=request)
        scope = {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}
        report = dict(state="reviewed", publication="posted-or-already-present", forge_status="posted")
        with patch.dict(os.environ, scope), patch("cursor_pr.poll.poll_project"), \
             patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
             patch.object(native_rerun.httpx, "get", side_effect=[unavailable, restored]) as lookup, \
             patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()) as child:
            cycle(self.projects, self.state, self.jobs, {self.project.key: None}, runner=runner)
            self.assertEqual(lookup.call_count, 1)
            self.assertIn("recorded rerun", native_rerun.enqueue(self.state, item))
            runner.assert_called_once()
            child.assert_not_called()
            cycle(self.projects, self.state, self.jobs, {self.project.key: None}, runner=runner)
        child.assert_called_once()
        self.assertEqual(lookup.call_count, 2)
        self.assertIsNone(self.jobs.next())

    def test_repeated_lookup_timeout_offers_fallback_after_a_bounded_retry(self):
        item = self.request()
        native_rerun.enqueue(self.state, item)
        scope = {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}
        with patch.dict(os.environ, scope), patch("cursor_pr.poll.poll_project"), \
             patch.object(native_rerun, "reviewer_token", return_value="fixture"), \
             patch.object(native_rerun.httpx, "get", side_effect=httpx.ReadTimeout("fixture")) as lookup, \
             patch("cursor_pr.poll.supervised") as child, self.assertLogs("cursor_pr.poll", "WARNING") as logs:
            for _ in range(3):
                cycle(self.projects, self.state, self.jobs, {self.project.key: None})
        child.assert_not_called()
        self.assertEqual(lookup.call_count, 2)
        # The operator can tell the rerun was abandoned, not only that a lookup failed.
        self.assertTrue(any("gave up" in line and "/review" in line for line in logs.output), logs.output)
        self.assertIn("use /review", native_rerun.enqueue(self.state, item))

    def test_replacement_repository_cannot_dispatch_the_original_signed_request(self):
        self.assertEqual(native_rerun.enqueue(self.state, self.request()), "queued")
        with patch.dict(os.environ, {native_rerun.APP_ID: "16", native_rerun.INSTALL_ID: "17"}), \
             patch.object(native_rerun, "current_repository_id", return_value=44):
            self.assertFalse(native_rerun.still_authorized(self.jobs.path, self.project, self.job))
