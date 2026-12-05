import asyncio
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from cursor_pr import acknowledge, cli, discovery, requester_access
from cursor_pr.config import project_from
from cursor_pr.poll import Jobs, cycle, run_review


class RequesterAccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.github = project_from(dict(provider="github", url="https://github.com/acme/app", checkout=tmp.name,
                                        requester_ids=[], requester_policy="forge-write"))
        self.gitlab = project_from(dict(provider="gitlab", url="https://gitlab.example/acme/app", checkout=tmp.name,
                                        requester_ids=[], requester_policy="forge-write"))

    def allowed(self, project, responses):
        return self.forge(project, responses, lambda: requester_access.allowed(project, 3, 42))

    def author(self, project, responses):
        return self.forge(project, responses, lambda: requester_access.comment_author(project, 3, 81))

    def forge(self, project, responses, call):
        original = httpx.AsyncClient

        def response(request):
            key = request.url.raw_path.decode()
            self.assertIn(key, responses)
            status, body = responses[key]
            return httpx.Response(status, json=body)

        def client(**kwargs):
            self.assertIs(kwargs["follow_redirects"], False)
            return original(transport=httpx.MockTransport(response), **kwargs)

        with patch.object(requester_access.httpx, "AsyncClient", side_effect=client), \
             patch.object(requester_access, "reviewer_token", return_value="test-token"), \
             patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.example/api/v4"}):
            return call()

    def test_default_policy_uses_only_numeric_allowlist(self):
        project = project_from(dict(provider="github", url=self.github.url, checkout=str(self.state),
                                    requester_ids=[42]))
        with patch.object(requester_access.httpx, "AsyncClient") as client:
            self.assertIs(requester_access.allowed(project, 3, 42), True)
            self.assertIs(requester_access.allowed(project, 3, 43), False)
        client.assert_not_called()

    def test_github_uses_target_role_and_the_same_immutable_account(self):
        repo = {"id": 17, "full_name": "acme/app"}
        pr = {"state": "open", "html_url": self.github.change_url(3), "base": {"repo": repo}, "head": {"repo": repo}}
        user = {"id": 42, "type": "User", "login": "writer"}
        paths = {
            "/repos/acme/app/pulls/3": (200, pr),
            "/user/42": (200, user),
            "/repos/acme/app/collaborators/writer/permission": (200, {"permission": "write", "user": user}),
        }
        self.assertTrue(self.allowed(self.github, paths))
        # An unreliable read withholds authorization for a later poll; only a real denial is False.
        for result in ((404, {}), (301, {}), (403, {}), (200, {})):
            with self.subTest(result=result):
                self.assertIsNone(self.allowed(self.github, {**paths, "/repos/acme/app/collaborators/writer/permission": result}))
        for result in ((200, {"permission": "read", "user": user}),
                       (200, {"permission": "write", "user": dict(user, id=16)}),
                       (200, {"permission": "write", "user": dict(user, type="Bot")})):
            with self.subTest(result=result):
                self.assertIs(self.allowed(self.github, {**paths, "/repos/acme/app/collaborators/writer/permission": result}), False)
        fork = dict(pr, head={"repo": {"id": 18, "full_name": "writer/app"}})
        self.assertIs(self.allowed(self.github, {"/repos/acme/app/pulls/3": (200, fork)}), False)

    def test_gitlab_requires_active_human_and_effective_write_membership(self):
        root = "/api/v4/projects/acme%2Fapp"
        mr = {"state": "opened", "web_url": self.gitlab.change_url(3), "iid": 3,
              "source_project_id": 17, "target_project_id": 17}
        user = {"id": 42, "state": "active", "locked": False, "bot": False}
        member = {"id": 42, "state": "active", "access_level": 30, "expires_at": None}
        paths = {f"{root}/merge_requests/3": (200, mr), "/api/v4/users/42": (200, user),
                 f"{root}/members/all/42": (200, member)}
        self.assertTrue(self.allowed(self.gitlab, paths))
        large_mr = dict(mr, description="x" * 1_048_576)
        self.assertTrue(self.allowed(self.gitlab, {**paths, f"{root}/merge_requests/3": (200, large_mr)}))
        with patch.object(requester_access, "MAX_GITLAB_MR_BYTES", 256):
            self.assertIsNone(self.allowed(self.gitlab, {**paths, f"{root}/merge_requests/3": (200, large_mr)}))
        cases = {
            f"{root}/merge_requests/3": dict(mr, source_project_id=18),
            "/api/v4/users/42": dict(user, bot=True),
            f"{root}/members/all/42": dict(member, expires_at="2020-01-01"),
        }
        for path, value in cases.items():
            self.assertIs(self.allowed(self.gitlab, {**paths, path: (200, value)}), False)
        # A merge in progress may still fail, so a locked merge request is unknown, not a denial.
        self.assertIsNone(self.allowed(self.gitlab, {**paths, f"{root}/merge_requests/3": (200, dict(mr, state="locked"))}))
        for level in (20, 25, "30", None):
            self.assertIs(self.allowed(self.gitlab, {**paths, f"{root}/members/all/42": (200, dict(member, access_level=level))}), False)
        awaiting = dict(member, membership_state="awaiting")
        missing_expiry = {key: value for key, value in member.items() if key != "expires_at"}
        for value in (awaiting, missing_expiry):
            self.assertIs(self.allowed(self.gitlab, {**paths, f"{root}/members/all/42": (200, value)}), False)

    def test_a_missing_account_or_membership_is_a_denial_and_other_failures_stay_unknown(self):
        repo = {"id": 17, "full_name": "acme/app"}
        pr = {"state": "open", "html_url": self.github.change_url(3), "base": {"repo": repo}, "head": {"repo": repo}}
        github = {"/repos/acme/app/pulls/3": (200, pr)}
        self.assertIs(self.allowed(self.github, {**github, "/user/42": (404, {})}), False)
        self.assertIsNone(self.allowed(self.github, {**github, "/user/42": (500, {})}))
        root = "/api/v4/projects/acme%2Fapp"
        mr = {"state": "opened", "web_url": self.gitlab.change_url(3), "iid": 3,
              "source_project_id": 17, "target_project_id": 17}
        user = {"id": 42, "state": "active", "locked": False, "bot": False}
        gitlab = {f"{root}/merge_requests/3": (200, mr), "/api/v4/users/42": (200, user)}
        self.assertIs(self.allowed(self.gitlab, {**gitlab, "/api/v4/users/42": (404, {})}), False)
        self.assertIs(self.allowed(self.gitlab, {**gitlab, f"{root}/members/all/42": (404, {})}), False)
        for status in (403, 500):
            with self.subTest(status=status):
                self.assertIsNone(self.allowed(self.gitlab, {**gitlab, f"{root}/members/all/42": (status, {})}))
        # A missing change is gone only while the same token can still read the project.
        self.assertIs(self.allowed(self.gitlab, {f"{root}/merge_requests/3": (404, {}), root: (200, {"id": 17})}), False)
        for status in (404, 403, 500):
            with self.subTest(project=status):
                self.assertIsNone(self.allowed(self.gitlab, {f"{root}/merge_requests/3": (404, {}), root: (status, {})}))
        self.assertIs(self.allowed(self.github, {"/repos/acme/app/pulls/3": (404, {}),
                                                 "/repos/acme/app": (200, {"id": 17})}), False)
        self.assertIsNone(self.allowed(self.github, {"/repos/acme/app/pulls/3": (404, {}), "/repos/acme/app": (404, {})}))

    def test_a_dispatched_writer_review_does_not_use_up_the_lookup_deadline(self):
        jobs = Jobs(self.state)
        for number in (3, 4):
            jobs.enqueue(self.github.key, number, 80 + number, author=42)
        current = 100
        dispatched = []

        def run(project, number, state):
            nonlocal current
            current += 600  # A review takes minutes; it must not affect the checks of the requests after it.
            dispatched.append(number)
            return "reviewed"

        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(discovery.time, "monotonic", side_effect=lambda: current), \
             patch("cursor_pr.poll.time.monotonic", side_effect=lambda: current), \
             patch.object(requester_access, "allowed", return_value=True) as lookup:
            cycle({self.github.key: self.github}, self.state, jobs,
                  {self.github.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}, run)
        self.assertEqual(dispatched, [3, 4])
        self.assertEqual(lookup.call_count, 2)

    def test_a_writer_intake_failure_does_not_stop_queued_reviews(self):
        numeric = project_from(dict(provider="github", url="https://github.com/acme/numeric",
                                    checkout=str(self.state), requester_ids=[7]))
        projects = {project.key: project for project in (self.github, numeric)}
        since = {key: datetime(2026, 1, 1, tzinfo=timezone.utc) for key in projects}
        jobs = Jobs(self.state)
        jobs.enqueue(numeric.key, 5, 90, author=7)
        runner = Mock(return_value="reviewed")
        threads = {3: [self.review_note(self.github, 3, 42, 81)]}
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=(threads, True)), \
             patch("cursor_pr.poll.writer_reads", side_effect=sqlite3.OperationalError("locked")), \
             self.assertLogs("cursor_pr.poll", level="ERROR"):
            cycle(projects, self.state, jobs, since, runner)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[:2], (numeric, 5))
        self.assertFalse(jobs.recorded(self.github.key, 3, 81))

    def test_revoked_queued_role_is_rechecked_before_invoking_runner(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        note = dict(authorId=42, databaseId=81, authorType="User", body="/review",
                    createdAt="2026-07-01T00:00:00+00:00", updatedAt="2026-07-01T00:00:00+00:00",
                    url=project.change_url(3) + "#issuecomment-81")
        jobs = Jobs(self.state)
        jobs.enqueue(project.key, 3, 81, author=42)  # Queued while the author could still write.
        runner = Mock()
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: [note]}, True)), \
             patch.object(requester_access, "allowed", return_value=False) as access, \
             self.assertLogs("cursor_pr.poll", level="WARNING"):
            cycle({project.key: project}, self.state, jobs, {project.key: since}, runner)
        self.assertEqual(jobs.requester((project.key, 3, 81)), 42)
        access.assert_called_once_with(project, 3, 42)
        runner.assert_not_called()
        with sqlite3.connect(jobs.path) as db:
            self.assertEqual(db.execute("SELECT status FROM requests").fetchall(), [("failed",)])
        self.assertFalse(discovery.is_request(project, 3, dict(note, body="/shepherd"), since,
                                              discovery.SHEPHERD_COMMANDS))

    def test_temporary_authorization_failure_preserves_the_request_for_a_later_poll(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        note = dict(authorId=42, databaseId=81, authorType="User", body="/review",
                    createdAt="2026-07-01T00:00:00+00:00", updatedAt="2026-07-01T00:00:00+00:00",
                    url=project.change_url(3) + "#issuecomment-81")
        jobs = Jobs(self.state)
        runner = Mock(return_value="reviewed")
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: [note]}, True)), \
             patch.object(requester_access, "allowed", side_effect=[None, True, True]):
            cycle({project.key: project}, self.state, jobs, {project.key: since}, runner)
            self.assertFalse(jobs.recorded(project.key, 3, 81))
            runner.assert_not_called()
            cycle({project.key: project}, self.state, jobs, {project.key: since}, runner)
        runner.assert_called_once()

    def test_child_checks_the_queued_author_again_after_input_preparation(self):
        project = self.github
        jobs = Jobs(self.state)
        jobs.enqueue(project.key, 3, 81, author=42)
        self.assertEqual(jobs.next(), (project.key, 3, 81))
        args = cli.parser().parse_args(["--change", "acme/app#3", "--queue", str(jobs.path),
                                        "--request", project.key, "3", "81"])
        args.forge_project = project
        args.own_row = True
        cli.claim_head(args, "a" * 40)
        with patch.object(requester_access, "allowed", return_value=False) as check:
            with self.assertRaisesRegex(cli.ReviewError, "before inference") as refused:
                cli.confirm_queued_writer(args)
        self.assertNotIsInstance(refused.exception, cli.WriterRecheckDeferred)
        self.assertEqual(jobs.queued(), [])
        check.assert_called_once_with(project, 3, 42)

    def test_first_unavailable_child_gate_queues_once_and_leaves_the_marker(self):
        project = project_from(dict(provider="github", url=self.github.url, checkout=str(self.state),
                                    requester_ids=[], requester_policy="forge-write", monthly_input_tokens=10))
        jobs = Jobs(self.state)
        jobs.enqueue(project.key, 3, 81, author=42, acknowledge=True)
        head = "a" * 40
        ack = Mock()
        errors = []

        def execute(args, _resources):
            cli.claim_head(args, head)
            cli.run_pass({"estimated_input_tokens": 1}, "fixture prompt", {}, args,
                         project.url, cap=3, timeout=5)
            self.fail("No pass should be authorized")

        def supervise(argv, **kwargs):
            with patch("sys.argv", argv[argv.index("cursor_pr.cli"):]), patch.dict(os.environ, kwargs["env"], clear=True), \
                 contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(), 2)
            errors.append(err.getvalue())
            return out.getvalue().encode()

        def request_state():
            with sqlite3.connect(jobs.path) as db:
                return db.execute("SELECT status, attempts, writer_recheck_deferred, head, prepared FROM requests").fetchone()

        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(cli, "execute_review", side_effect=execute), patch("cursor_pr.poll.supervised", side_effect=supervise) as child, \
             patch.object(requester_access, "allowed", side_effect=[True, None, True, None]), \
             patch.object(cli.engine, "invoke") as inference:
            since = {project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
            cycle({project.key: project}, self.state, jobs, since, ack=ack)
            self.assertEqual(request_state(), ("queued", 0, 1, head, None))
            self.assertEqual(child.call_count, 1)
            ack.finished.assert_not_called()
            cycle({project.key: project}, self.state, Jobs(self.state), since, ack=ack)
        self.assertEqual(request_state(), ("failed", 1, 1, head, None))
        self.assertIn("queued again", errors[0])
        self.assertIn("before inference", errors[1])
        self.assertEqual(child.call_count, 2)
        self.assertFalse((self.state / cli.monthly_budget.NAME).exists())
        ack.finished.assert_called_once_with(project, 3, 81, "failed")
        inference.assert_not_called()

    def test_later_unavailable_child_gate_cannot_defer_after_a_reservation(self):
        project = project_from(dict(provider="github", url=self.github.url, checkout=str(self.state),
                                    requester_ids=[], requester_policy="forge-write", monthly_input_tokens=10))
        jobs = Jobs(self.state)
        jobs.enqueue(project.key, 3, 81, author=42)
        self.assertEqual(jobs.next(), (project.key, 3, 81))
        args = cli.parser().parse_args(["--change", "acme/app#3", "--queue", str(jobs.path),
                                        "--request", project.key, "3", "81", "--cache-dir", str(self.state / "cache")])
        args.forge_project, args.forge_state, args.own_row = project, self.state, True
        cli.claim_head(args, "a" * 40)
        with patch.object(requester_access, "allowed", side_effect=[True, None]), \
             patch.object(cli.engine, "invoke", return_value={"findings": []}) as inference:
            answer, _ = cli.run_pass({"estimated_input_tokens": 3}, "fixture prompt", {}, args,
                                     project.url, cap=3, timeout=5)
            self.assertEqual(answer, {"findings": []})
            with self.assertRaisesRegex(cli.ReviewError, "before inference") as refused:
                cli.run_pass({"estimated_input_tokens": 3}, "later prompt", {}, args,
                             project.url, cap=3, timeout=5)
        self.assertNotIsInstance(refused.exception, cli.WriterRecheckDeferred)
        self.assertEqual(jobs.queued(), [])
        with sqlite3.connect(self.state / cli.monthly_budget.NAME) as db:
            self.assertEqual(db.execute("SELECT reserved FROM allowances").fetchall(), [(3,)])
        inference.assert_called_once()

    def test_interrupted_start_cannot_be_claimed_as_an_unpaid_first_start(self):
        project = self.github
        jobs = Jobs(self.state)
        job = project.key, 3, 81
        jobs.enqueue(*job, author=42)
        self.assertEqual(jobs.next(), job)
        args = cli.parser().parse_args(["--change", "acme/app#3", "--queue", str(jobs.path),
                                        "--request", project.key, "3", "81"])
        args.forge_project, args.own_row = project, True
        cli.claim_head(args, "a" * 40)
        with self.assertLogs("cursor_pr.poll", level="WARNING"):
            jobs = Jobs(self.state)
        self.assertEqual(jobs.next(), job)
        with patch.object(requester_access, "allowed", return_value=None), \
             self.assertRaisesRegex(cli.ReviewError, "before inference") as refused:
            cli.confirm_queued_writer(args)
        self.assertNotIsInstance(refused.exception, cli.WriterRecheckDeferred)
        self.assertEqual(jobs.queued(), [])

    def test_child_preserves_writer_authorization_and_the_monthly_allowance(self):
        project = project_from(dict(provider="github", url=self.github.url, checkout=str(self.state),
                                    requester_ids=[], requester_policy="forge-write", monthly_input_tokens=10))
        jobs = Jobs(self.state)
        jobs.enqueue(project.key, 3, 81, author=42)
        self.assertEqual(jobs.next(), (project.key, 3, 81))
        report = json.dumps({"state": "reviewed", "publication": "posted-or-already-present"}).encode()
        with patch("cursor_pr.poll.supervised", return_value=report) as child:
            run_review(project, 3, self.state, comment=81)
        args = cli.parser().parse_args(["--change", "acme/app#3", "--queue", str(jobs.path),
                                        "--request", project.key, "3", "81", "--cache-dir", str(self.state / "cache")])
        args.forge_project = project_from(json.loads(child.call_args.kwargs["env"]["REVIEW_FORGE_PROJECT"]))
        args.forge_state = self.state
        self.assertEqual(args.forge_project, project)
        row = {"estimated_input_tokens": 11}
        with patch.object(requester_access, "allowed", side_effect=[False, True]), \
             patch.object(cli.engine, "invoke") as inference:
            with self.assertRaisesRegex(cli.ReviewError, "before inference"):
                cli.run_pass(row, "test prompt", {}, args, project.url, cap=3, timeout=5)
            self.assertFalse((self.state / cli.monthly_budget.NAME).exists())
            reply, reason = cli.run_pass(row, "test prompt", {}, args, project.url, cap=3, timeout=5)
        self.assertIsNone(reply)
        self.assertIn("monthly review input allowance exhausted", reason)
        self.assertEqual(row["state"], "monthly-budget-skipped")
        inference.assert_not_called()

    def test_poll_bounds_role_lookups_and_leaves_other_comments_for_later(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        notes = [dict(authorId=author, databaseId=comment, authorType="User", body="/review",
                      createdAt="2026-07-01T00:00:00+00:00", updatedAt="2026-07-01T00:00:00+00:00",
                      url=project.change_url(3) + f"#issuecomment-{comment}")
                 for author, comment in [(41, 80), (41, 81), (42, 82)]]
        jobs = Jobs(self.state)
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(discovery, "REQUESTS_PER_CYCLE", discovery.ROLE_REQUESTS), \
             patch.object(requester_access, "allowed", return_value=False) as access:
            discovery.poll_project(project, jobs, since)
            self.assertEqual(access.call_count, 1)
            self.assertTrue(jobs.recorded(project.key, 3, 80))
            self.assertTrue(jobs.recorded(project.key, 3, 81))
            self.assertFalse(jobs.recorded(project.key, 3, 82))
            discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 82))

    def test_expired_permission_deadline_cancels_a_continuously_streaming_body(self):
        events = []

        class SlowBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"{"
                while True:
                    await asyncio.sleep(0.001)
                    events.append("chunk")
                    yield b" "

            async def aclose(self):
                events.append("closed")

        client = httpx.AsyncClient(base_url="https://api.github.com",
                                   transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=SlowBody())))
        with patch.object(requester_access.httpx, "AsyncClient", return_value=client), \
             patch.object(requester_access, "reviewer_token", return_value="test-token"), \
             patch.object(requester_access, "REQUEST_SECONDS", 0.05):
            self.assertIsNone(requester_access.allowed(self.github, 3, 42))
        self.assertIn("chunk", events)
        self.assertEqual(events[-1], "closed")

    def test_duplicate_identity_evidence_is_indeterminate(self):
        response = httpx.Response(200, content=b'{"state":"open","state":"closed"}')
        client = httpx.AsyncClient(base_url="https://api.github.com",
                                   transport=httpx.MockTransport(lambda _: response))
        with patch.object(requester_access.httpx, "AsyncClient", return_value=client), \
             patch.object(requester_access, "reviewer_token", return_value="test-token"):
            self.assertIsNone(requester_access.allowed(self.github, 3, 42))

    def test_new_conversations_cannot_displace_deferred_requests(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        notes = [self.review_note(project, 3, author, comment) for author, comment in [(41, 81), (42, 82), (43, 83)]]
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", side_effect=[({3: notes[:2]}, True),
                                                                    ({3: [notes[2], *notes[:2]]}, True)]), \
             patch.object(discovery, "REQUESTS_PER_CYCLE", discovery.ROLE_REQUESTS), \
             patch.object(requester_access, "allowed", side_effect=[None, True]) as lookup:
            discovery.poll_project(project, jobs, since)
            discovery.poll_project(project, jobs, since)
        self.assertEqual([call.args[2] for call in lookup.call_args_list], [41, 42])
        self.assertTrue(jobs.recorded(project.key, 3, 82))
        self.assertFalse(jobs.recorded(project.key, 3, 83))

    def test_each_writer_lookup_has_its_own_time_limit_across_projects(self):
        second = project_from(dict(provider="github", url="https://github.com/acme/other", checkout=str(self.state),
                                   requester_ids=[], requester_policy="forge-write"))
        projects = {project.key: project for project in (self.github, second)}
        since = {key: datetime(2026, 1, 1, tzinfo=timezone.utc) for key in projects}
        jobs = Jobs(self.state)
        current = 100

        def lookup(project, number, author):
            nonlocal current
            current += 4  # Each lookup is slow but within its own limit.
            return None

        def threads(project, numbers):
            return {3: [self.review_note(project, 3, 42, 81)]}, True

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", side_effect=threads), \
             patch.object(discovery.time, "monotonic", side_effect=lambda: current), \
             patch.object(requester_access, "allowed", side_effect=lookup) as allowed:
            cycle(projects, self.state, jobs, since)
        self.assertEqual([call.args[0].key for call in allowed.call_args_list], list(projects))
        for project in projects.values():
            self.assertFalse(jobs.recorded(project.key, 3, 81))

    def test_queued_writer_checks_do_not_delay_numeric_requests_or_count_attempts(self):
        numeric = project_from(dict(provider="github", url="https://github.com/acme/numeric",
                                    checkout=str(self.state), requester_ids=[7]))
        projects = {project.key: project for project in (self.github, numeric)}
        since = {key: datetime(2026, 1, 1, tzinfo=timezone.utc) for key in projects}
        jobs = Jobs(self.state)
        jobs.enqueue(self.github.key, 3, 81, author=41)
        self.assertEqual(jobs.next(), (self.github.key, 3, 81))
        with sqlite3.connect(jobs.path) as db:
            db.execute("UPDATE requests SET head=?, prepared=?", ("a" * 40, "prior report"))
        with self.assertLogs("cursor_pr.poll", level="WARNING"):
            jobs = Jobs(self.state)
        for number in range(4, 31):
            jobs.enqueue(self.github.key, number, 80 + number, author=number + 38)
        jobs.enqueue(numeric.key, 31, 111)  # A legacy allowlist row has no stored author.
        jobs.enqueue(numeric.key, 32, 112, author=7)
        events = []

        def lookup(project, number, author):
            self.assertEqual(project, self.github)
            events.append(("verify", number))
            return None

        def run(project, number, state):
            self.assertEqual(project, numeric)
            events.append(("run", number))
            return "reviewed"

        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(requester_access, "allowed", side_effect=lookup):
            cycle(projects, self.state, jobs, since, run)
            cycle(projects, self.state, jobs, since, run)
        # One cap of forge reads per cycle; the backlog rotates in the order it was last attempted.
        verified = [("verify", number) for number in range(3, 31)]
        cap = discovery.REQUESTS_PER_CYCLE // discovery.ROLE_REQUESTS  # Role checks per cycle.
        self.assertEqual(events, [("run", 31), ("run", 32), *verified[:cap], *verified[cap:], *verified[:2 * cap - 28]])
        with sqlite3.connect(jobs.path) as db:
            rows = db.execute("""SELECT number, status, attempts, head, prepared FROM requests
                WHERE project=? ORDER BY rowid""", (self.github.key,)).fetchall()
        self.assertEqual(rows, [(3, "queued", 1, "a" * 40, "prior report"),
                                *((number, "queued", 0, "", None) for number in range(4, 31))])

    def test_a_slow_role_lookup_leaves_gitlab_note_verification_its_own_time(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        current = 100

        def lookup(project, number, author):
            nonlocal current
            current += 4
            return True

        def note_read(project, number, note, *, seconds):
            nonlocal current
            self.assertEqual(seconds, discovery.NOTE_SECONDS)
            current += 4
            return dict(id=note["databaseId"])

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: [self.review_note(project, 3, 42, 81)]}, True)), \
             patch.object(discovery.time, "monotonic", side_effect=lambda: current), \
             patch.object(discovery, "verified_gitlab_note", side_effect=note_read), \
             patch.object(requester_access, "allowed", side_effect=lookup):
            discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 81))
        self.assertEqual(jobs.requester((project.key, 3, 81)), 42)

    def test_every_intake_reads_the_role_again_so_a_revoked_writer_is_not_queued(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        notes = [self.review_note(project, 3, 42, 81)]
        polls = iter([({3: notes}, True), ({}, True), ({}, True), ({3: notes}, True)])
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", side_effect=lambda *_: next(polls)), \
             patch.object(discovery, "verified_gitlab_note", side_effect=httpx.ConnectError("note read failed")), \
             patch.object(requester_access, "allowed", side_effect=[True, False]) as lookup, \
             self.assertLogs("cursor_pr.discovery", level="ERROR"):
            for _ in range(4):  # Polls without candidates in between change nothing.
                discovery.poll_project(project, jobs, since)
        self.assertEqual(lookup.call_count, 2)
        with sqlite3.connect(jobs.path) as db:
            self.assertEqual(db.execute("SELECT status FROM requests").fetchall(), [("ignored",)])

    def test_pending_checks_that_stay_unavailable_cannot_starve_one_that_was_tried_once(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        cap = discovery.REQUESTS_PER_CYCLE // discovery.ROLE_REQUESTS  # Role checks per cycle.
        notes = [self.review_note(project, 3, author, 100 + author) for author in range(1, cap + 2)]
        target = cap  # Its first check was unavailable; it is placed where the old order starved it.
        tries = {}

        def lookup(project, number, author):
            tries[author] = tries.get(author, 0) + 1
            return True if author == target and tries[author] > 1 else None

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(requester_access, "allowed", side_effect=lookup):
            for _ in range(3):
                discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 100 + target))

    def test_a_new_request_is_queued_behind_many_checks_that_stay_unavailable(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        cap = discovery.REQUESTS_PER_CYCLE // discovery.ROLE_REQUESTS  # Role checks per cycle.
        stuck = [self.review_note(project, 3, author, 100 + author) for author in range(1, 2 * cap + 5)]
        new = self.review_note(project, 4, 99, 999)
        threads = [({3: stuck}, True)] * 3 + [({3: stuck, 4: [new]}, True)] * 3
        with patch.object(discovery, "open_changes", return_value=([3, 4], True)), \
             patch.object(discovery, "comment_threads", side_effect=threads), \
             patch.object(requester_access, "allowed",
                          side_effect=lambda project, number, author: True if author == 99 else None):
            for poll in range(6):
                discovery.poll_project(project, jobs, since)
        # It waits only for the requests attempted before it arrived: ceil((36 + 1) / 16) polls.
        self.assertTrue(jobs.recorded(project.key, 4, 999))
        self.assertFalse(any(jobs.recorded(project.key, 3, 100 + author) for author in range(1, 2 * cap + 5)))

    def test_gitlab_note_reads_per_poll_are_bounded_and_the_rest_wait_in_order(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        notes = [self.review_note(project, 3, 42, comment) for comment in (81, 82, 83)]
        read = []

        def note_read(project, number, note, *, seconds):
            read.append(note["databaseId"])
            return dict(id=note["databaseId"])

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(discovery, "REQUESTS_PER_CYCLE", discovery.ROLE_REQUESTS + 2 * discovery.NOTE_REQUESTS), \
             patch.object(discovery, "verified_gitlab_note", side_effect=note_read), \
             patch.object(requester_access, "allowed", return_value=True) as lookup:
            discovery.poll_project(project, jobs, since)
            self.assertEqual(read, [81, 82])
            self.assertFalse(jobs.recorded(project.key, 3, 83))
            discovery.poll_project(project, jobs, since)
        self.assertEqual(read, [81, 82, 83])
        self.assertTrue(jobs.recorded(project.key, 3, 83))
        self.assertEqual(lookup.call_count, 2)  # Each intake reads the role again; it counts as a read.

    def test_a_new_request_waits_only_for_requests_attempted_before_it_arrived(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        first = [self.review_note(project, 3, 41, 81)]
        later = [*first, self.review_note(project, 3, 43, 83)]
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", side_effect=[({3: first}, True), ({3: later}, True),
                                                                    ({3: later}, True)]), \
             patch.object(discovery, "REQUESTS_PER_CYCLE", discovery.ROLE_REQUESTS), \
             patch.object(requester_access, "allowed",
                          side_effect=lambda project, number, author: None if author == 41 else True) as lookup:
            discovery.poll_project(project, jobs, since)
            discovery.poll_project(project, jobs, since)  # 41 was attempted before 43 arrived.
            self.assertFalse(jobs.recorded(project.key, 3, 83))
            discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 83))
        self.assertEqual([call.args[2] for call in lookup.call_args_list], [41, 41, 43])
        self.assertFalse(jobs.recorded(project.key, 3, 81))

    def test_a_token_refresh_does_not_use_up_the_permission_read_time(self):
        repo = {"id": 17, "full_name": "acme/app"}
        pr = {"state": "open", "html_url": self.github.change_url(3), "base": {"repo": repo}, "head": {"repo": repo}}
        user = {"id": 42, "type": "User", "login": "writer"}
        paths = {"/repos/acme/app/pulls/3": (200, pr), "/user/42": (200, user),
                 "/repos/acme/app/collaborators/writer/permission": (200, {"permission": "write", "user": user})}
        current = 100.0

        def refresh(*args, deadline):
            nonlocal current
            self.assertEqual(deadline, current + requester_access.TOKEN_SECONDS)
            current += requester_access.REQUEST_SECONDS + 1  # A mint that waited on another process's lock.
            return "test-token"

        original = httpx.AsyncClient
        with patch.object(requester_access.httpx, "AsyncClient",
                          side_effect=lambda **kwargs: original(transport=httpx.MockTransport(
                              lambda request: httpx.Response(*paths[request.url.raw_path.decode()][:1],
                                                             json=paths[request.url.raw_path.decode()][1])), **kwargs)), \
             patch.object(requester_access, "reviewer_token", side_effect=refresh), \
             patch.object(requester_access.time, "monotonic", side_effect=lambda: current):
            self.assertIs(requester_access.allowed(self.github, 3, 42), True)

    def test_a_gitlab_credential_wait_does_not_use_up_the_note_read_time(self):
        project = self.gitlab
        note = self.review_note(project, 3, 42, 81)
        current = 100.0

        def notes(project, number, *, deadline):
            nonlocal current
            self.assertEqual(deadline, current + requester_access.TOKEN_SECONDS)  # The token wait is bounded too.
            current += discovery.NOTE_SECONDS + 1  # The token read waited on another process's lock.
            return "https://gitlab.example/api/v4/projects/acme%2Fapp/merge_requests/3/notes", "test-token"

        async def read(url, token, deadline):
            self.assertEqual(deadline, current + discovery.NOTE_SECONDS)
            return None

        with patch.object(discovery, "gitlab_notes", side_effect=notes), \
             patch.object(discovery.time, "monotonic", side_effect=lambda: current), \
             patch.object(requester_access, "gitlab_note", side_effect=read) as reader:
            self.assertIsNone(discovery.verified_gitlab_note(project, 3, note, seconds=discovery.NOTE_SECONDS))
        reader.assert_called_once()

    def test_canonical_url_case_matches_a_configured_project_with_other_case(self):
        project = project_from(dict(provider="github", url="https://github.com/Acme/App", checkout=str(self.state),
                                    requester_ids=[], requester_policy="forge-write"))
        repo = {"id": 17, "full_name": "acme/app"}
        user = {"id": 42, "type": "User", "login": "writer"}
        pr = {"state": "open", "html_url": "https://github.com/acme/app/pull/3", "base": {"repo": repo},
              "head": {"repo": repo}}
        paths = {"/repos/Acme/App/pulls/3": (200, pr), "/user/42": (200, user),
                 "/repos/Acme/App/collaborators/writer/permission": (200, {"permission": "write", "user": user})}
        self.assertIs(self.allowed(project, paths), True)
        # The change number itself must match exactly.
        for url in ("https://github.com/acme/app/pull/4", "https://github.com/acme/app/pull/03",
                    "https://github.com/acme/other/pull/3"):
            with self.subTest(url=url):
                self.assertIs(self.allowed(project, {**paths, "/repos/Acme/App/pulls/3": (200, dict(pr, html_url=url))}),
                              False)
        gitlab = project_from(dict(provider="gitlab", url="https://gitlab.example/Acme/App", checkout=str(self.state),
                                   requester_ids=[], requester_policy="forge-write"))
        root = "/api/v4/projects/Acme%2FApp"
        mr = {"state": "opened", "web_url": "https://gitlab.example/acme/app/-/merge_requests/3", "iid": 3,
              "source_project_id": 17, "target_project_id": 17}
        member = {"id": 42, "state": "active", "access_level": 30, "expires_at": None}
        self.assertIs(self.allowed(gitlab, {f"{root}/merge_requests/3": (200, mr),
                                            "/api/v4/users/42": (200, {"id": 42, "state": "active", "locked": False,
                                                                       "bot": False}),
                                            f"{root}/members/all/42": (200, member)}), True)

    def test_gitlab_web_url_from_another_external_host_names_the_same_merge_request(self):
        root = "/api/v4/projects/acme%2Fapp"
        user = {"id": 42, "state": "active", "locked": False, "bot": False}
        member = {"id": 42, "state": "active", "access_level": 30, "expires_at": None}
        mr = {"state": "opened", "iid": 3, "source_project_id": 17, "target_project_id": 17}
        paths = {"/api/v4/users/42": (200, user), f"{root}/members/all/42": (200, member)}
        for url in ("https://gitlab.example/acme/app/-/merge_requests/3",
                    "https://git.internal:8443/gitlab/Acme/App/-/merge_requests/3"):
            with self.subTest(url=url):
                self.assertIs(self.allowed(self.gitlab, {**paths, f"{root}/merge_requests/3": (200, dict(mr, web_url=url))}),
                              True)
        for url in ("https://gitlab.example/acme/app/-/merge_requests/4", "https://gitlab.example/evilacme/app/-/merge_requests/3",
                    "https://gitlab.example/acme/app-2/-/merge_requests/3", None):
            with self.subTest(url=url):
                self.assertIs(self.allowed(self.gitlab, {**paths, f"{root}/merge_requests/3": (200, dict(mr, web_url=url))}),
                              False)

    def test_a_failed_token_mint_for_a_note_read_leaves_the_other_requests_to_be_checked(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        # 42's first note has an unexpected shape; its next note must still be read.
        notes = [self.review_note(project, 3, 41, 81), self.review_note(project, 3, 42, 83),
                 self.review_note(project, 3, 42, 82)]

        def note_read(project, number, note, *, seconds):
            if note["authorId"] == 41:
                raise subprocess.TimeoutExpired("pr-agent-forge", seconds)
            if note["databaseId"] == 83:
                raise TypeError("unexpected note shape")
            return dict(id=note["databaseId"])

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(discovery, "verified_gitlab_note", side_effect=note_read), \
             patch.object(requester_access, "allowed", return_value=True), \
             self.assertLogs("cursor_pr.discovery", level="ERROR") as logs:
            discovery.poll_project(project, jobs, since)
        self.assertFalse(jobs.recorded(project.key, 3, 81))
        self.assertFalse(jobs.recorded(project.key, 3, 83))
        self.assertTrue(jobs.recorded(project.key, 3, 82))
        # Each failure stays with its own note instead of abandoning the rest of the author's group.
        self.assertFalse([line for line in logs.output if "Writer authorization failed" in line])

    def test_a_deleted_change_settles_its_queued_writer_request(self):
        since = {self.github.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        jobs = Jobs(self.state)
        jobs.enqueue(self.github.key, 3, 81, author=42)
        runner = Mock(return_value="reviewed")
        ack = Mock()
        forge = {"/repos/acme/app/pulls/3": (404, {}), "/repos/acme/app": (200, {"id": 17})}
        with patch.object(discovery, "open_changes", return_value=([], True)), \
             self.assertLogs("cursor_pr.poll", level="WARNING"):
            self.forge(self.github, forge, lambda: cycle({self.github.key: self.github}, self.state, jobs, since,
                                                         runner, ack))
        runner.assert_not_called()
        with sqlite3.connect(jobs.path) as db:
            self.assertEqual(db.execute("SELECT status FROM requests").fetchall(), [("failed",)])
        ack.finished.assert_called_once_with(self.github, 3, 81, "failed")

    def test_new_github_writer_requests_are_marked_before_the_first_review_starts(self):
        project = self.github
        jobs = Jobs(self.state)
        ack = acknowledge.Acknowledgement(jobs, self.state)
        since = {project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        notes = [self.review_note(project, 3, 42, comment) for comment in (81, 82)]
        events = []

        def mark(project, number, comment, deadline):
            events.append(("mark", comment, jobs.acknowledgement((project.key, number, comment))))

        def review(project, number, state):
            events.append(("review", [comment for _, _, comment, _ in jobs.queued()]))
            return "reviewed"

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(requester_access, "allowed", return_value=True) as role, \
             patch.object(acknowledge, "add", side_effect=mark), \
             patch.object(acknowledge, "remove"), patch.object(acknowledge, "thank"):
            cycle({project.key: project}, self.state, jobs, since, review, ack)

        role.assert_called_once_with(project, 3, 42)
        self.assertEqual(events, [("mark", 81, (0, 0)), ("mark", 82, (0, 0)), ("review", [82])])
        self.assertEqual(jobs.queued(), [(project.key, 3, 82, 42)])

    def test_writer_markers_share_the_remaining_cycle_budget(self):
        project = self.github
        jobs = Jobs(self.state)
        jobs.enqueue(project.key, 2, 80, acknowledge=True, author=41)
        ack = acknowledge.Acknowledgement(jobs, self.state)
        since = {project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        notes = [self.review_note(project, 3, 42, comment) for comment in (81, 82)]
        clock = 100.0
        marked = []

        def role(project, number, author):
            nonlocal clock
            if number == 2:
                return None
            clock += 600  # Time outside the marker passes does not use their budget.
            return True

        def mark(project, number, comment, deadline):
            nonlocal clock
            marked.append((comment, deadline - clock))
            clock += 12 if comment == 80 else deadline - clock

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(requester_access, "allowed", side_effect=role), \
             patch.object(acknowledge.time, "monotonic", side_effect=lambda: clock), \
             patch.object(acknowledge, "add", side_effect=mark), \
             patch.object(acknowledge, "remove"), patch.object(acknowledge, "thank"):
            cycle({project.key: project}, self.state, jobs, since, Mock(return_value="reviewed"), ack)

        self.assertEqual(marked, [(80, acknowledge.BUDGET_SECONDS), (81, acknowledge.BUDGET_SECONDS - 12)])
        self.assertEqual([comment for _, _, comment, _ in jobs.queued()], [80, 82])

    def test_new_gitlab_writer_request_is_marked_before_its_next_cycle_review(self):
        project = self.gitlab
        jobs = Jobs(self.state)
        ack = acknowledge.Acknowledgement(jobs, self.state)
        since = {project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        notes = [self.review_note(project, 3, 42, 81)]
        review = Mock(return_value="reviewed")

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(discovery, "verified_gitlab_note", return_value={"id": 81}) as note_read, \
             patch.object(requester_access, "allowed", return_value=True) as role, \
             patch.object(acknowledge, "add") as mark, \
             patch.object(acknowledge, "remove"), patch.object(acknowledge, "thank"):
            cycle({project.key: project}, self.state, jobs, since, review, ack)
            review.assert_not_called()
            self.assertEqual([call.args[:3] for call in mark.call_args_list], [(project, 3, 81)])
            self.assertEqual(jobs.queued(), [(project.key, 3, 81, 42)])

            cycle({project.key: project}, self.state, jobs, since, review, ack)

        mark.assert_called_once()
        review.assert_called_once_with(project, 3, self.state)
        self.assertEqual(role.call_count, 2)
        note_read.assert_called_once()

    def test_slow_writer_intake_checks_wait_until_queued_reviews_have_run(self):
        numeric = project_from(dict(provider="github", url="https://github.com/acme/numeric",
                                    checkout=str(self.state), requester_ids=[7]))
        projects = {project.key: project for project in (self.github, numeric)}
        since = {key: datetime(2026, 1, 1, tzinfo=timezone.utc) for key in projects}
        jobs = Jobs(self.state)
        jobs.enqueue(numeric.key, 5, 90, author=7)
        events = []
        new = {number: [self.review_note(self.github, number, 40 + number, 100 + number)] for number in range(1, 17)}

        def threads(project, numbers):
            return ({number: new[number] for number in numbers} if project == self.github else {}), True

        def lookup(project, number, author):
            events.append("check")  # Each one slow, but all of them after the queued review.
            return None

        def run(project, number, state):
            events.append(("run", project.key, number))
            return "reviewed"

        with patch.object(discovery, "open_changes",
                          side_effect=lambda project: (list(new) if project == self.github else [], True)), \
             patch.object(discovery, "comment_threads", side_effect=threads), \
             patch.object(requester_access, "allowed", side_effect=lookup):
            cycle(projects, self.state, jobs, since, run)
        self.assertEqual(events, [("run", numeric.key, 5), *["check"] * 16])

    def test_a_timed_out_request_is_tried_again_despite_new_arrivals_every_poll(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        cap = discovery.REQUESTS_PER_CYCLE // discovery.ROLE_REQUESTS  # Role checks per cycle.
        target = self.review_note(project, 3, 41, 81)
        polls = 6
        # Each poll, cap new change-and-author pairs arrive whose checks also stay unavailable.
        arrivals = [[self.review_note(project, 3, 1000 + poll * cap + index, 10_000 + poll * cap + index)
                     for index in range(cap)] for poll in range(polls)]
        tries = []

        def threads(project, numbers):
            return {3: [target] + [note for batch in arrivals[:len(tries_by_poll)] for note in batch]}, True

        tries_by_poll = []

        def lookup(project, number, author):
            if author == 41:
                tries.append(len(tries_by_poll))
            return None

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", side_effect=threads), \
             patch.object(requester_access, "allowed", side_effect=lookup):
            for poll in range(polls):
                tries_by_poll.append(poll)
                discovery.poll_project(project, jobs, since)
        self.assertEqual(tries[0], 1)  # Its first check timed out.
        self.assertGreater(len(tries), 1)
        self.assertLessEqual(tries[1] - tries[0], 2)  # Tried again within two polls, ahead of newer arrivals.

    def test_a_slow_forge_costs_at_most_the_cap_per_cycle_and_the_backlog_rotates(self):
        since = {self.github.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        jobs = Jobs(self.state)
        for number in range(1, 101):
            jobs.enqueue(self.github.key, number, 1000 + number, author=42)
        cap = discovery.REQUESTS_PER_CYCLE // discovery.ROLE_REQUESTS  # Role checks per cycle.
        current = 100.0
        checked = []

        def slow(project, number, author):
            nonlocal current
            current += requester_access.REQUEST_SECONDS  # Every read times out.
            checked.append(number)
            return None

        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(requester_access, "allowed", side_effect=slow):
            for _ in range(-(-100 // cap)):
                started = current
                cycle({self.github.key: self.github}, self.state, jobs, since, Mock())
                self.assertLessEqual(current - started, cap * requester_access.REQUEST_SECONDS)
        self.assertEqual(sorted(set(checked)), list(range(1, 101)))

    def test_failing_gitlab_notes_cannot_starve_a_later_note_from_the_same_author(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        cap = discovery.REQUESTS_PER_CYCLE // discovery.ROLE_REQUESTS
        failing = [self.review_note(project, 3, 42, 100 + index) for index in range(cap - 1)]
        valid = self.review_note(project, 3, 42, 999)

        def note_read(project, number, note, *, seconds):
            if note["databaseId"] != 999:
                raise httpx.ConnectError("note read failed")
            return dict(id=999)

        polls = 0
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", side_effect=lambda *_: ({3: [*failing, valid]}, True)), \
             patch.object(discovery, "verified_gitlab_note", side_effect=note_read), \
             patch.object(requester_access, "allowed", return_value=True), \
             self.assertLogs("cursor_pr.discovery", level="ERROR"):
            # The failing notes fill each turn's NOTES_PER_TURN reads; the later one must still come once
            # they rotate. (The request cap binding first is covered by the bounded-note-reads test.)
            while not jobs.recorded(project.key, 3, 999) and polls < 10:
                discovery.poll_project(project, jobs, since)
                polls += 1
        self.assertTrue(jobs.recorded(project.key, 3, 999))
        self.assertLessEqual(polls, -(-cap // discovery.NOTES_PER_TURN))  # cap notes, a few per turn.

    def test_a_gitlab_group_is_not_started_on_the_last_read_of_a_cycle(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        cap = discovery.REQUESTS_PER_CYCLE // discovery.ROLE_REQUESTS  # Role checks per cycle.
        # cap - 1 groups whose role reads stay unknown are always served first; the writer comes last.
        notes = [self.review_note(project, 3, author, 100 + author) for author in range(1, cap)]
        notes.append(self.review_note(project, 3, 99, 999))
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", side_effect=lambda *_: ({3: notes}, True)), \
             patch.object(discovery, "verified_gitlab_note", side_effect=lambda *_, seconds: dict(id=999)), \
             patch.object(requester_access, "allowed",
                          side_effect=lambda project, number, author: True if author == 99 else None):
            for _ in range(2):
                discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 999))

    def test_a_gitlab_note_read_has_the_note_time_limit_for_each_http_read(self):
        seen = {}

        class Stop(Exception):
            pass

        def client(**kwargs):
            seen.update(kwargs)
            raise Stop

        with patch.object(requester_access.httpx, "AsyncClient", side_effect=client), \
             patch.object(requester_access.time, "monotonic", return_value=100.0), \
             self.assertRaises(Stop):
            asyncio.run(requester_access.gitlab_note("https://gitlab.example/api/v4/x", "token",
                                                     100.0 + discovery.NOTE_SECONDS))
        self.assertEqual(seen["timeout"], discovery.NOTE_SECONDS)

    def test_the_cycle_cap_counts_forge_api_requests(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        notes = [self.review_note(project, 3, author, 100 + author) for author in range(1, 6)]
        repo = {"id": 17, "full_name": "acme/app"}
        pr = {"state": "open", "html_url": project.change_url(3), "base": {"repo": repo}, "head": {"repo": repo}}
        responses = {"/repos/acme/app/pulls/3": (200, pr)}
        for author in range(1, 6):
            user = {"id": author, "type": "User", "login": f"user{author}"}
            responses[f"/user/{author}"] = (200, user)
            responses[f"/repos/acme/app/collaborators/user{author}/permission"] = (200, {"permission": "read",
                                                                                         "user": user})
        sent = []
        original = httpx.AsyncClient

        def client(**kwargs):
            def response(request):
                sent.append(request.url.raw_path.decode())
                return httpx.Response(responses[sent[-1]][0], json=responses[sent[-1]][1])
            return original(transport=httpx.MockTransport(response), **kwargs)

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(discovery, "REQUESTS_PER_CYCLE", 2 * discovery.ROLE_REQUESTS + 1), \
             patch.object(requester_access.httpx, "AsyncClient", side_effect=client), \
             patch.object(requester_access, "reviewer_token", return_value="test-token"):
            discovery.poll_project(project, jobs, since)
        self.assertLessEqual(len(sent), 2 * discovery.ROLE_REQUESTS + 1)
        self.assertEqual(len(sent), 2 * discovery.ROLE_REQUESTS)  # Two role checks of three requests each.

    def test_each_further_queued_request_of_an_author_gets_its_own_read(self):
        since = {self.github.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        jobs = Jobs(self.state)
        jobs.enqueue(self.github.key, 3, 81, author=42)
        jobs.enqueue(self.github.key, 3, 82, author=42)
        runner = Mock(return_value="reviewed")
        # Write access is revoked while the first review runs.
        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(requester_access, "allowed", side_effect=[True, False]) as access, \
             self.assertLogs("cursor_pr.poll", level="WARNING"):
            cycle({self.github.key: self.github}, self.state, jobs, since, runner)
            runner.assert_called_once()  # One review per turn; the next one waits for its own read.
            cycle({self.github.key: self.github}, self.state, jobs, since, runner)
        self.assertEqual(access.call_count, 2)
        runner.assert_called_once()
        with sqlite3.connect(jobs.path) as db:
            states = dict(db.execute("SELECT comment, status FROM requests").fetchall())
        self.assertEqual(states, {81: "reviewed", 82: "failed"})

    def test_a_gitlab_note_after_a_review_is_recorded_on_a_later_read(self):
        project = self.gitlab
        since = {project.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        jobs = Jobs(self.state)
        jobs.enqueue(project.key, 3, 81, author=42)
        runner = Mock(return_value="reviewed")
        reads = []

        def note_read(project, number, note, *, seconds):
            reads.append(("note", runner.call_count))
            return dict(id=82)

        # Write access is revoked while the first review runs.
        note = self.review_note(project, 3, 42, 82)
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: [note]}, True)), \
             patch.object(discovery, "verified_gitlab_note", side_effect=note_read), \
             patch.object(requester_access, "allowed", side_effect=[True, False]) as access:
            cycle({project.key: project}, self.state, jobs, since, runner)
            # The queued request ran on the role read; the new note waits for a read taken after it.
            self.assertEqual(reads, [])
            self.assertFalse(jobs.recorded(project.key, 3, 82))
            cycle({project.key: project}, self.state, jobs, since, runner)
        self.assertEqual(access.call_count, 2)
        runner.assert_called_once()
        self.assertEqual(reads, [])
        with sqlite3.connect(jobs.path) as db:
            states = dict(db.execute("SELECT comment, status FROM requests").fetchall())
        self.assertEqual(states, {81: "reviewed", 82: "ignored"})

    def test_one_author_with_many_queued_reviews_cannot_monopolize_a_cycle(self):
        since = {self.github.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        jobs = Jobs(self.state)
        for comment in range(16):
            jobs.enqueue(self.github.key, 3, 100 + comment, author=41)  # Group A, first in line.
        jobs.enqueue(self.github.key, 4, 200, author=42)  # Group B.
        jobs.enqueue(self.github.key, 5, 300, author=43)  # Group C.
        runner = Mock(return_value="reviewed")
        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(requester_access, "allowed", return_value=True):
            cycle({self.github.key: self.github}, self.state, jobs, since, runner)
        self.assertEqual([call.args[1] for call in runner.call_args_list], [3, 4, 5])
        with sqlite3.connect(jobs.path) as db:
            left = db.execute("SELECT count(*) FROM requests WHERE status='queued' AND number=3").fetchone()[0]
        self.assertEqual(left, 15)

    def test_one_gitlab_author_with_many_notes_gets_a_few_note_reads_per_turn(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        many = [self.review_note(project, 3, 41, 1000 + index) for index in range(50)]  # Each read is slow.
        other = self.review_note(project, 4, 42, 2000)
        read = []

        def note_read(project, number, note, *, seconds):
            read.append(note["authorId"])
            return dict(id=note["databaseId"])

        with patch.object(discovery, "open_changes", return_value=([3, 4], True)), \
             patch.object(discovery, "comment_threads", side_effect=lambda project, numbers: (
                 {number: {3: many, 4: [other]}[number] for number in numbers}, True)), \
             patch.object(discovery, "verified_gitlab_note", side_effect=note_read), \
             patch.object(requester_access, "allowed", return_value=True):
            discovery.poll_project(project, jobs, since)
        self.assertEqual(read.count(41), discovery.NOTES_PER_TURN)
        self.assertTrue(jobs.recorded(project.key, 4, 2000))  # The other author is read in the first cycle.

    def test_a_review_a_gitlab_note_queued_keeps_its_turn_ahead_of_new_arrivals(self):
        projects = {project.key: project for project in (self.gitlab, self.github)}
        since = {key: datetime(2026, 1, 1, tzinfo=timezone.utc) for key in projects}
        jobs = Jobs(self.state)
        runner = Mock(return_value="reviewed")
        gitlab = {3: [self.review_note(self.gitlab, 3, 41, 81)]}
        # Next cycle, 16 new intake groups arrive, enough to use the whole cycle's requests.
        arrivals = {number: [self.review_note(self.github, number, 100 + number, 1000 + number)] for number in range(4, 20)}
        listings = {self.gitlab.key: gitlab, self.github.key: {}}

        def listed(project, numbers):
            return {number: listings[project.key][number] for number in numbers}, True

        with patch.object(discovery, "open_changes", side_effect=lambda project: (sorted(listings[project.key]), True)), \
             patch.object(discovery, "comment_threads", side_effect=listed), \
             patch.object(discovery, "verified_gitlab_note", side_effect=lambda *_, seconds: dict(id=81)), \
             patch.object(requester_access, "allowed",
                          side_effect=lambda project, number, author: None if author > 100 else True):
            cycle(projects, self.state, jobs, since, runner)
            self.assertTrue(jobs.recorded(self.gitlab.key, 3, 81))
            runner.assert_not_called()  # Queued by the note read; it waits for its own read.
            listings[self.github.key] = arrivals
            cycle(projects, self.state, jobs, since, runner)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[:2], (self.gitlab, 3))

    def test_a_further_queued_request_waits_when_its_read_is_unavailable(self):
        since = {self.github.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        jobs = Jobs(self.state)
        jobs.enqueue(self.github.key, 3, 81, author=42)
        jobs.enqueue(self.github.key, 3, 82, author=42)
        runner = Mock(return_value="reviewed")
        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(requester_access, "allowed", side_effect=[True, None]) as access:
            cycle({self.github.key: self.github}, self.state, jobs, since, runner)
            cycle({self.github.key: self.github}, self.state, jobs, since, runner)  # Its own read is unavailable.
        self.assertEqual(access.call_count, 2)
        runner.assert_called_once()
        with sqlite3.connect(jobs.path) as db:
            states = dict(db.execute("SELECT comment, status FROM requests").fetchall())
        self.assertEqual(states, {81: "reviewed", 82: "queued"})
        self.assertIn((self.github.key, 3, 42), jobs.read_order)

    def test_a_closed_change_leaves_the_intake_order(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        with patch.object(discovery, "open_changes", side_effect=[([3], True), ([], False), ([], True)]), \
             patch.object(discovery, "comment_threads", return_value=({3: [self.review_note(project, 3, 42, 81)]}, True)), \
             patch.object(requester_access, "allowed", return_value=None):
            discovery.poll_project(project, jobs, since)
            discovery.poll_project(project, jobs, since)
            self.assertEqual(list(jobs.read_order), [(project.key, 3, 42)])  # An incomplete listing proves nothing.
            discovery.poll_project(project, jobs, since)
        self.assertEqual(jobs.read_order, {})

    def test_allowlist_intake_keeps_the_author_for_a_later_switch_to_forge_write(self):
        allowlist = project_from(dict(provider="github", url=self.github.url, checkout=str(self.state),
                                      requester_ids=[42]))
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        jobs = Jobs(self.state)
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: [self.review_note(allowlist, 3, 42, 81)]}, True)):
            discovery.poll_project(allowlist, jobs, since)
        self.assertEqual(jobs.requester((allowlist.key, 3, 81)), 42)
        runner = Mock(return_value="reviewed")
        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(requester_access, "allowed", return_value=True) as access:
            cycle({self.github.key: self.github}, self.state, jobs, {self.github.key: since}, runner)
        access.assert_called_once_with(self.github, 3, 42)
        runner.assert_called_once()

    def test_a_queued_row_without_an_author_recovers_it_from_its_comment_or_fails_closed(self):
        since = {self.github.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        jobs = Jobs(self.state)
        for number in (3, 4, 5):
            jobs.enqueue(self.github.key, number, 80 + number)  # Queued before authors were stored.
        runner = Mock(return_value="reviewed")
        ack = Mock()
        authors = {83: 42, 84: False, 85: None}
        with patch.object(discovery, "open_changes", return_value=([], True)), \
             patch.object(requester_access, "comment_author",
                          side_effect=lambda project, number, comment: authors[comment]) as recover, \
             patch.object(requester_access, "allowed", return_value=True) as access, \
             self.assertLogs("cursor_pr.poll", level="WARNING"):
            cycle({self.github.key: self.github}, self.state, jobs, since, runner)
            access.assert_not_called()  # A recovered author is checked as its own item next cycle.
            cycle({self.github.key: self.github}, self.state, jobs, since, runner)
        self.assertEqual([call.args[2] for call in recover.call_args_list], [83, 84, 85, 85])
        access.assert_called_once_with(self.github, 3, 42)
        self.assertEqual(jobs.requester((self.github.key, 3, 83)), 42)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[1], 3)
        with sqlite3.connect(jobs.path) as db:
            states = dict(db.execute("SELECT number, status FROM requests").fetchall())
        self.assertEqual(states[4], "failed")
        self.assertEqual(states[5], "queued")
        self.assertIsNone(jobs.requester((self.github.key, 5, 85)))

    def test_comment_author_reads_the_request_comment_on_the_same_change(self):
        comment = {"id": 81, "issue_url": "https://api.github.com/repos/acme/app/issues/3",
                   "user": {"id": 42, "type": "User"}}
        change = {"/repos/acme/app/pulls/3": (200, {"state": "open"})}
        path = "/repos/acme/app/issues/comments/81"
        self.assertEqual(self.author(self.github, {**change, path: (200, comment)}), 42)
        for result in ((404, {}), (200, dict(comment, issue_url="https://api.github.com/repos/acme/app/issues/4")),
                       (200, dict(comment, user={"id": 42, "type": "Bot"}))):
            with self.subTest(result=result):
                self.assertIs(self.author(self.github, {**change, path: result}), False)
        self.assertIsNone(self.author(self.github, {**change, path: (500, {})}))
        # Without a visible change, a missing comment proves nothing: the token may not see the target.
        self.assertIsNone(self.author(self.github, {"/repos/acme/app/pulls/3": (404, {}), "/repos/acme/app": (404, {}),
                                                    path: (404, {})}))
        self.assertIs(self.author(self.github, {"/repos/acme/app/pulls/3": (404, {}), "/repos/acme/app": (200, {})}), False)
        note = {"id": 81, "noteable_iid": 3, "system": False, "author": {"id": 42, "bot": False}}
        root = "/api/v4/projects/acme%2Fapp/merge_requests/3"
        change = {root: (200, {"iid": 3})}
        path = root + "/notes/81"
        self.assertEqual(self.author(self.gitlab, {**change, path: (200, note)}), 42)
        for result in ((404, {}), (200, dict(note, system=True)), (200, dict(note, author={"id": 42, "bot": True}))):
            with self.subTest(result=result):
                self.assertIs(self.author(self.gitlab, {**change, path: result}), False)
        self.assertIsNone(self.author(self.gitlab, {**change, path: (503, {})}))
        project = "/api/v4/projects/acme%2Fapp"
        self.assertIsNone(self.author(self.gitlab, {root: (404, {}), project: (404, {}), path: (404, {})}))
        self.assertIs(self.author(self.gitlab, {root: (404, {}), project: (200, {})}), False)

    @staticmethod
    def review_note(project, number, author, comment):
        return dict(authorId=author, databaseId=comment, authorType="User", body="/review",
                    createdAt="2026-07-01T00:00:00+00:00", updatedAt="2026-07-01T00:00:00+00:00",
                    url=project.change_url(number) + f"#issuecomment-{comment}")

    def test_failing_gitlab_note_reads_after_a_passed_role_check_do_not_starve_later_authors(self):
        project = self.gitlab
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        notes = [self.review_note(project, 3, author, comment) for author, comment in [(41, 81), (42, 82)]]
        jobs = Jobs(self.state)

        def note_read(project, number, note, *, seconds=None):
            if note["authorId"] == 41:
                raise httpx.ConnectError("note read failed")
            return dict(id=note["databaseId"])

        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(discovery, "REQUESTS_PER_CYCLE", discovery.ROLE_REQUESTS + discovery.NOTE_REQUESTS), \
             patch.object(discovery, "verified_gitlab_note", side_effect=note_read), \
             patch.object(requester_access, "allowed", return_value=True) as lookup, \
             self.assertLogs("cursor_pr.discovery", level="ERROR"):
            discovery.poll_project(project, jobs, since)
            self.assertFalse(jobs.recorded(project.key, 3, 81))
            self.assertFalse(jobs.recorded(project.key, 3, 82))
            discovery.poll_project(project, jobs, since)
        self.assertEqual([call.args[2] for call in lookup.call_args_list], [41, 42])
        self.assertTrue(jobs.recorded(project.key, 3, 82))
        self.assertFalse(jobs.recorded(project.key, 3, 81))
        # 41's group and note wait for a read; 42's group keeps its turn for the review its note queued.
        self.assertEqual(set(jobs.read_order), {(project.key, 3, 41), (project.key, 3, 41, 81), (project.key, 3, 42)})

    def test_unresolved_permission_reads_do_not_starve_other_authors(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        notes = [dict(authorId=author, databaseId=comment, authorType="User", body="/review",
                      createdAt="2026-07-01T00:00:00+00:00", updatedAt="2026-07-01T00:00:00+00:00",
                      url=project.change_url(3) + f"#issuecomment-{comment}")
                 for author, comment in [(41, 81), (42, 82)]]
        jobs = Jobs(self.state)
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: notes}, True)), \
             patch.object(discovery, "REQUESTS_PER_CYCLE", discovery.ROLE_REQUESTS), \
             patch.object(requester_access, "allowed", side_effect=[None, True]):
            discovery.poll_project(project, jobs, since)
            self.assertFalse(jobs.recorded(project.key, 3, 81))
            self.assertFalse(jobs.recorded(project.key, 3, 82))
            discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 82))
