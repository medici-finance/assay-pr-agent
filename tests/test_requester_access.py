from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from cursor_pr import cli, discovery, requester_access
from cursor_pr.config import project_from
from cursor_pr.poll import Jobs, cycle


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
        original = httpx.Client

        def response(request):
            key = request.url.raw_path.decode()
            self.assertIn(key, responses)
            status, body = responses[key]
            return httpx.Response(status, json=body)

        def client(**kwargs):
            self.assertIs(kwargs["follow_redirects"], False)
            return original(transport=httpx.MockTransport(response), **kwargs)

        with patch.object(requester_access.httpx, "Client", side_effect=client), \
             patch.object(requester_access, "reviewer_token", return_value="test-token"), \
             patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.example/api/v4"}):
            return requester_access.allowed(project, 3, 42)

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
        for result in ((404, {}), (200, {})):
            self.assertIsNone(self.allowed(self.github, {**paths, "/repos/acme/app/collaborators/writer/permission": result}))
        for result in ((200, {"permission": "read", "user": user}),
                       (200, {"permission": "write", "user": dict(user, id=16)}),
                       (200, {"permission": "write", "user": dict(user, type="Bot")}),
                       (301, {}), (403, {}), (200, {})):
            with self.subTest(result=result):
                self.assertFalse(self.allowed(self.github, {**paths, "/repos/acme/app/collaborators/writer/permission": result}))
        fork = dict(pr, head={"repo": {"id": 18, "full_name": "writer/app"}})
        self.assertFalse(self.allowed(self.github, {"/repos/acme/app/pulls/3": (200, fork)}))

    def test_gitlab_requires_active_human_and_effective_write_membership(self):
        root = "/api/v4/projects/acme%2Fapp"
        mr = {"state": "opened", "web_url": self.gitlab.change_url(3), "iid": 3,
              "source_project_id": 17, "target_project_id": 17}
        user = {"id": 42, "state": "active", "locked": False, "bot": False}
        member = {"id": 42, "state": "active", "access_level": 30, "expires_at": None}
        paths = {f"{root}/merge_requests/3": (200, mr), "/api/v4/users/42": (200, user),
                 f"{root}/members/all/42": (200, member)}
        self.assertTrue(self.allowed(self.gitlab, paths))
        cases = {
            f"{root}/merge_requests/3": dict(mr, source_project_id=18),
            "/api/v4/users/42": dict(user, bot=True),
            f"{root}/members/all/42": dict(member, expires_at="2020-01-01"),
        }
        for path, value in cases.items():
            self.assertFalse(self.allowed(self.gitlab, {**paths, path: (200, value)}))
        for level in (20, 25, "30", None):
            self.assertFalse(self.allowed(self.gitlab, {**paths, f"{root}/members/all/42": (200, dict(member, access_level=level))}))
        awaiting = dict(member, membership_state="awaiting")
        missing_expiry = {key: value for key, value in member.items() if key != "expires_at"}
        for value in (awaiting, missing_expiry):
            self.assertFalse(self.allowed(self.gitlab, {**paths, f"{root}/members/all/42": (200, value)}))

    def test_revoked_queued_role_is_rechecked_before_invoking_runner(self):
        project = self.github
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        note = dict(authorId=42, databaseId=81, authorType="User", body="/review",
                    createdAt="2026-07-01T00:00:00+00:00", updatedAt="2026-07-01T00:00:00+00:00",
                    url=project.change_url(3) + "#issuecomment-81")
        jobs = Jobs(self.state)
        runner = Mock()
        with patch.object(discovery, "open_changes", return_value=([3], True)), \
             patch.object(discovery, "comment_threads", return_value=({3: [note]}, True)), \
             patch.object(requester_access, "allowed", side_effect=[True, False]) as access:
            cycle({project.key: project}, self.state, jobs, {project.key: since}, runner)
        self.assertEqual(jobs.requester((project.key, 3, 81)), 42)
        self.assertEqual(access.call_count, 2)
        runner.assert_not_called()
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
        with patch.object(requester_access, "allowed", return_value=False) as check:
            with self.assertRaisesRegex(cli.ReviewError, "before inference"):
                cli.confirm_queued_writer(args)
        check.assert_called_once_with(project, 3, 42)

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
             patch.object(discovery, "ROLE_LOOKUPS_PER_PROJECT", 1), \
             patch.object(requester_access, "allowed", return_value=False) as access:
            discovery.poll_project(project, jobs, since)
            self.assertEqual(access.call_count, 1)
            self.assertTrue(jobs.recorded(project.key, 3, 80))
            self.assertTrue(jobs.recorded(project.key, 3, 81))
            self.assertFalse(jobs.recorded(project.key, 3, 82))
            discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 82))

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
             patch.object(discovery, "ROLE_LOOKUPS_PER_PROJECT", 1), \
             patch.object(requester_access, "allowed", side_effect=[None, True]):
            discovery.poll_project(project, jobs, since)
            self.assertFalse(jobs.recorded(project.key, 3, 81))
            self.assertFalse(jobs.recorded(project.key, 3, 82))
            discovery.poll_project(project, jobs, since)
        self.assertTrue(jobs.recorded(project.key, 3, 82))
