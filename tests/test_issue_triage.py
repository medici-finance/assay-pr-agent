import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import issue_triage, source
from cursor_pr.config import Project, project_from
from cursor_pr.poll import Jobs, cycle


STAMP = "2026-12-04T08:00:00Z"
SINCE = datetime.fromisoformat(STAMP)
PROJECT = Project("github", "https://github.com/org/repo", "org/repo", Path("/repo"), frozenset({7}),
                  issue_triage=True)
ROOT = "/repos/org/repo"


def note(**updates):
    return {
        "id": 42,
        "body": "/triage",
        "created_at": STAMP,
        "updated_at": STAMP,
        "issue_url": "https://api.github.com/repos/org/repo/issues/12",
        "html_url": "https://github.com/org/repo/issues/12#issuecomment-42",
        "user": {"id": 7, "type": "User"},
        **updates,
    }


def operations(requests, **updates):
    def respond(request):
        requests.append((request.method, request.url.path))
        resources = {
            ROOT: {"full_name": "org/repo", "visibility": "private"},
            f"{ROOT}/issues/12": {"number": 12, "state": "open", "locked": False,
                                  "html_url": "https://github.com/org/repo/issues/12"},
            f"{ROOT}/issues/comments/42": note(),
            **updates,
        }
        return httpx.Response(201) if request.method == "POST" else httpx.Response(200, json=resources[request.url.path])
    return httpx.MockTransport(respond)


class IssueTriageTests(unittest.TestCase):
    def test_accepts_only_matching_unedited_human_issue_comments(self):
        self.assertEqual(issue_triage.request(PROJECT, note(body=" /triage "), SINCE), (12, 42, 7, STAMP))
        for unexpected in (
            {"body": "/triage\nexplain this"}, {"body": "Here is an example: `/triage`"},
            {"updated_at": "2026-12-04T08:01:00Z"},
            {"user": {"id": 7, "type": "Bot"}}, {"user": {"id": 8, "type": "User"}},
            {"html_url": "https://github.com/org/repo/pull/12#issuecomment-42"},
            {"issue_url": "https://api.github.com/repos/elsewhere/repo/issues/12"},
            {"html_url": "https://github.com/org/repo/issues/12#issuecomment-99"},
        ):
            with self.subTest(unexpected=unexpected):
                self.assertIsNone(issue_triage.request(PROJECT, note(**unexpected), SINCE))

    def test_config_requires_explicit_github_opt_in_and_human_ids(self):
        row = {"url": PROJECT.url, "checkout": str(Path.cwd()), "provider": "github", "requester_ids": [7]}
        self.assertFalse(project_from(row).issue_triage)
        self.assertTrue(project_from({**row, "issue_triage": True}).issue_triage)
        for updates in ({"issue_triage": "false"},
                        {"issue_triage": True, "requester_policy": "forge-write", "requester_ids": []}):
            with self.subTest(updates=updates), self.assertRaisesRegex(ValueError, "issue_triage"):
                project_from({**row, **updates})

    def test_discovery_reads_repository_comment_pages_and_overlaps_the_cut(self):
        requests = []
        one = note()
        next_note = note(id=43, html_url="https://github.com/org/repo/issues/12#issuecomment-43",
                         created_at="2026-12-04T08:00:05Z", updated_at="2026-12-04T08:00:05Z")

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=[one, next_note])

        async def discover():
            async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                return await issue_triage.discover(client, PROJECT, SINCE)

        end = datetime(2026, 12, 4, 8, 1, tzinfo=timezone.utc)
        with patch.object(issue_triage, "PAGE_SIZE", 2), patch.object(issue_triage, "PAGES_PER_TURN", 2), \
             patch.object(issue_triage, "now", return_value=end):
            candidates, checkpoint = asyncio.run(discover())
        self.assertEqual([r.url.params["page"] for r in requests], ["1", "2"])
        self.assertTrue(all(r.url.path == f"{ROOT}/issues/comments" for r in requests))
        self.assertEqual(candidates[:2], [(12, 42, 7, STAMP), (12, 43, 7, next_note["created_at"])])
        self.assertEqual(checkpoint.isoformat(), "2026-12-04T08:00:04+00:00")

    def test_publication_rechecks_issue_note_metadata_and_setup_before_claim(self):
        job = (12, 42, 7, STAMP)
        for updates, changed, posted in (
            ({}, False, True),
            ({}, True, False),
            ({ROOT: {"full_name": "org/repo", "visibility": "public"}}, False, False),
            ({ROOT: {"full_name": "other/repo", "visibility": "private"}}, False, False),
            ({f"{ROOT}/issues/comments/42": note(body="/review")}, False, False),
            ({f"{ROOT}/issues/12": {"number": 12, "state": "closed"}}, False, False),
            ({f"{ROOT}/issues/12": {"number": 12, "state": "open", "pull_request": {}}}, False, False),
        ):
            requests, claims = [], []

            async def publish():
                async with httpx.AsyncClient(base_url=issue_triage.API, transport=operations(requests, **updates)) as client:
                    await issue_triage.publish(client, PROJECT, job, "summary",
                                               lambda: claims.append(True) or True, lambda: changed)

            with self.subTest(updates=updates, changed=changed):
                asyncio.run(publish())
                self.assertEqual(bool(claims), posted)
                self.assertEqual(("POST", f"{ROOT}/issues/12/comments") in requests, posted)

    def test_summary_does_not_echo_report_text(self):
        report = {"title": "@untrusted", "delivered": True, "commits_total": 2,
                  "linked_changes": [{"title": "@untrusted"}], "incomplete": ["private/path"]}
        summary = issue_triage.summary(12, report)
        self.assertIn("Found evidence", summary)
        self.assertIn("Some checks were incomplete.", summary)
        self.assertNotIn("untrusted", summary)
        self.assertNotIn("private/path", summary)

    def test_poll_cycle_answers_an_opted_in_request_once(self):
        requests = []
        publish_transport = operations(requests)

        def respond(request):
            if request.url.path == f"{ROOT}/issues/comments":
                self.assertTrue(request.url.params["since"].endswith("Z"))
                return httpx.Response(200, json=[note()])
            return publish_transport.handle_request(request)

        def github(project, operation, *args, seconds):
            async def run():
                async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                    return await operation(client, project, *args)
            return asyncio.run(run())

        report = {"delivered": True, "commits_total": 2, "linked_changes": [], "incomplete": []}
        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "github", side_effect=github), \
             patch.object(issue_triage, "now", return_value=SINCE - timedelta(seconds=2)), \
             patch.object(issue_triage.triage, "report_issue", return_value=report) as triage_report, \
             patch("cursor_pr.poll.poll_project", return_value=(0, 0)):
            state = Path(tmp)
            jobs = Jobs(state)
            cycle({PROJECT.key: replace(PROJECT, issue_triage=False)}, state, jobs, {PROJECT.key: SINCE})
            self.assertEqual(requests, [])
            for _ in range(2):
                cycle({PROJECT.key: PROJECT}, state, jobs, {PROJECT.key: SINCE})
        self.assertEqual(requests.count(("POST", f"{ROOT}/issues/12/comments")), 1)
        triage_report.assert_called_once()

    def test_report_credential_exchange_cannot_spend_the_forge_call_budget(self):
        with patch.object(source, "reviewer_token", return_value="fixture") as credentials, \
             patch.object(source.time, "monotonic", return_value=25), patch.object(source, "run") as helper:
            with self.assertRaises(TimeoutError):
                source.run_forge("issues", PROJECT, numbers=[12], deadline=20)
        credentials.assert_called_once_with("github", PROJECT.slug, PROJECT.checkout, deadline=20)
        helper.assert_not_called()

    def test_disabling_discards_pending_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            issue_triage.reconcile(jobs.path, {PROJECT.key: "policy"})
            with sqlite3.connect(jobs.path) as db:
                db.execute("""INSERT INTO issue_triage_requests (project, number, comment, author, created)
                    VALUES (?, ?, ?, ?, ?)""", (PROJECT.key, 12, 42, 7, STAMP))
            issue_triage.run({PROJECT.key: replace(PROJECT, issue_triage=False)}, jobs, lambda: False)
            issue_triage.reconcile(jobs.path, {PROJECT.key: "policy"})
            with sqlite3.connect(jobs.path) as db:
                self.assertEqual(db.execute("SELECT consumed FROM issue_triage_requests").fetchall(), [(1,)])

    def test_lost_post_response_is_never_replayed_after_restart(self):
        sends = []
        row = (12, 42, 7, STAMP)

        def github(project, operation, *args, seconds):
            if operation is issue_triage.discover:
                return [row], SINCE
            job, body, claim, _ = args
            self.assertTrue(claim())
            sends.append((job, body))
            raise httpx.ReadTimeout("lost response")

        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "github", side_effect=github), \
             patch.object(issue_triage.triage, "report_issue", side_effect=issue_triage.triage.TriageError("private text")):
            jobs = Jobs(Path(tmp))
            with self.assertLogs("cursor_pr.issue_triage") as logs:
                issue_triage.run({PROJECT.key: PROJECT}, jobs, lambda: False)
            issue_triage.run({PROJECT.key: PROJECT}, Jobs(Path(tmp)), lambda: False)
            issue_triage.run({PROJECT.key: replace(PROJECT, issue_triage=False)}, Jobs(Path(tmp)), lambda: False)
        self.assertEqual(len(sends), 1)
        self.assertIn("report was unavailable", sends[0][1])
        self.assertNotIn("private text", "\n".join(logs.output))
