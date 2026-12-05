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
ACTIVATION = SINCE - timedelta(seconds=1)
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
        self.assertEqual(issue_triage.request(PROJECT, note(body=" /triage "), ACTIVATION), (12, 42, 7, STAMP))
        self.assertIsNone(issue_triage.request(PROJECT, note(), SINCE))
        for unexpected in (
            {"body": "/triage\nexplain this"}, {"body": "Here is an example: `/triage`"},
            {"updated_at": "2026-12-04T08:01:00Z"},
            {"user": {"id": 7, "type": "Bot"}}, {"user": {"id": 8, "type": "User"}},
            {"html_url": "https://github.com/org/repo/pull/12#issuecomment-42"},
            {"issue_url": "https://api.github.com/repos/elsewhere/repo/issues/12"},
            {"html_url": "https://github.com/org/repo/issues/12#issuecomment-99"},
        ):
            with self.subTest(unexpected=unexpected):
                self.assertIsNone(issue_triage.request(PROJECT, note(**unexpected), ACTIVATION))

    def test_config_requires_explicit_github_opt_in_and_human_ids(self):
        row = {"url": PROJECT.url, "checkout": str(Path.cwd()), "provider": "github", "requester_ids": [7]}
        self.assertFalse(project_from(row).issue_triage)
        self.assertTrue(project_from({**row, "issue_triage": True}).issue_triage)
        for updates in ({"issue_triage": "false"},
                        {"issue_triage": True, "requester_policy": "forge-write", "requester_ids": []}):
            with self.subTest(updates=updates), self.assertRaisesRegex(ValueError, "issue_triage"):
                project_from({**row, **updates})

    def test_dense_timestamp_resumes_across_polls_without_advancing_the_time_boundary(self):
        requests = []
        published = []
        rows = [note(id=i, html_url=f"https://github.com/org/repo/issues/12#issuecomment-{i}")
                for i in range(42, 47)]

        def respond(request):
            page = int(request.url.params["page"])
            size = int(request.url.params["per_page"])
            self.assertEqual(request.url.params["since"], issue_triage.forge_time(ACTIVATION))
            requests.append((size, page))
            start = (page - 1) * size
            return httpx.Response(200, json=rows[start:start + size])

        def github(project, operation, *args, seconds):
            if operation is issue_triage.publish:
                job, _, claim, _, activated = args
                self.assertEqual(activated, ACTIVATION)
                self.assertTrue(claim())
                published.append(job[1])
                return True

            async def discover():
                async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                    return await operation(client, project, *args)

            return asyncio.run(discover())

        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "PAGE_SIZE", 2), \
             patch.object(issue_triage, "PAGES_PER_TURN", 1), patch.object(issue_triage, "github", side_effect=github), \
             patch.object(issue_triage.triage, "report_issue", return_value=None), \
             patch.object(issue_triage, "now", return_value=ACTIVATION) as clock:
            state = Path(tmp)
            issue_triage.run({PROJECT.key: PROJECT}, Jobs(state), lambda: False)
            clock.return_value = SINCE + timedelta(minutes=1)
            for _ in range(2):
                issue_triage.run({PROJECT.key: PROJECT}, Jobs(state), lambda: False)
            with sqlite3.connect(state / "requests.sqlite3") as db:
                saved = db.execute("SELECT since, activated, page FROM issue_triage_cursor").fetchone()
                self.assertEqual(saved, (ACTIVATION.isoformat(), ACTIVATION.isoformat(), 1))
                self.assertEqual(db.execute("SELECT comment FROM issue_triage_requests ORDER BY comment").fetchall(),
                                 [(i,) for i in range(42, 47)])
        self.assertEqual(requests, [(2, 1), (2, 2), (1, 2), (2, 3), (1, 4)])
        self.assertEqual(published, [42, 43, 44])

    def test_editing_a_seen_comment_does_not_skip_the_first_unread_command(self):
        rows = []
        for offset, comment in enumerate(range(42, 46)):
            stamp = issue_triage.forge_time(SINCE + timedelta(seconds=offset))
            rows.append(note(id=comment, html_url=f"https://github.com/org/repo/issues/12#issuecomment-{comment}",
                             created_at=stamp, updated_at=stamp))

        def respond(request):
            params = request.url.params
            field = params["sort"] + "_at"
            ordered = sorted(rows, key=lambda row: row[field])
            size = int(params["per_page"])
            start = (int(params["page"]) - 1) * size
            return httpx.Response(200, json=ordered[start:start + size])

        async def discover():
            scan = issue_triage.Scan(ACTIVATION, SINCE + timedelta(minutes=1), size=2)
            async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                first, scan = await issue_triage.discover(client, PROJECT, scan, ACTIVATION)
                rows[0]["updated_at"] = issue_triage.forge_time(SINCE + timedelta(seconds=30))
                second, scan = await issue_triage.discover(client, PROJECT, scan, ACTIVATION)
                last, scan = await issue_triage.discover(client, PROJECT, scan, ACTIVATION)
            return first + second + last, scan

        candidates, scan = asyncio.run(discover())
        self.assertEqual([candidate[1] for candidate in candidates], [42, 43, 44, 45])
        self.assertGreater(scan.since, SINCE + timedelta(seconds=2))

    def test_edits_that_add_older_comments_keep_progress_when_pages_overlap(self):
        rows = []
        for comment in range(40, 47):
            created = (ACTIVATION - timedelta(days=1) if comment < 42
                       else SINCE + timedelta(seconds=comment - 42))
            stamp = issue_triage.forge_time(created)
            rows.append(note(id=comment, html_url=f"https://github.com/org/repo/issues/12#issuecomment-{comment}",
                             created_at=stamp, updated_at=stamp))

        def respond(request):
            params = request.url.params
            matches = [row for row in rows if row["updated_at"] > params["since"]]
            ordered = sorted(matches, key=lambda row: (row[params["sort"] + "_at"], row["id"]))
            size = int(params["per_page"])
            start = (int(params["page"]) - 1) * size
            return httpx.Response(200, json=ordered[start:start + size])

        async def discover():
            scan = issue_triage.Scan(ACTIVATION, SINCE + timedelta(minutes=1), size=2)
            async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                first, scan = await issue_triage.discover(client, PROJECT, scan, ACTIVATION)
                rows[0]["updated_at"] = issue_triage.forge_time(SINCE + timedelta(seconds=10))
                second, scan = await issue_triage.discover(client, PROJECT, scan, ACTIVATION)
                self.assertEqual((scan.page, scan.anchor, scan.since), (3, 44, ACTIVATION))
                rows[1]["updated_at"] = issue_triage.forge_time(SINCE + timedelta(seconds=11))
                third, scan = await issue_triage.discover(client, PROJECT, scan, ACTIVATION)
                last, scan = await issue_triage.discover(client, PROJECT, scan, ACTIVATION)
            return first + second + third + last, scan

        candidates, scan = asyncio.run(discover())
        # Overlap repeats eligible rows, which save_scan deduplicates by comment ID.
        self.assertEqual([candidate[1] for candidate in candidates], [42, 43, 43, 44, 44, 45, 46])
        self.assertGreater(scan.since, SINCE + timedelta(seconds=4))

    def test_deleting_a_consumed_comment_rewinds_before_an_unread_command_is_skipped(self):
        requests = []
        rows = [note(id=i, html_url=f"https://github.com/org/repo/issues/12#issuecomment-{i}")
                for i in range(42, 46)]

        def respond(request):
            page = int(request.url.params["page"])
            size = int(request.url.params["per_page"])
            requests.append((size, page))
            start = (page - 1) * size
            return httpx.Response(200, json=rows[start:start + size])

        def github(project, operation, *args, seconds):
            async def discover():
                async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                    return await operation(client, project, *args)
            return asyncio.run(discover())

        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "PAGE_SIZE", 2), \
             patch.object(issue_triage, "PAGES_PER_TURN", 1), \
             patch.object(issue_triage, "now", return_value=ACTIVATION), \
             patch.object(issue_triage, "github", side_effect=github):
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            issue_triage.process(path, PROJECT, lambda: True)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT page, anchor FROM issue_triage_cursor").fetchone(), (2, 43))
                db.execute("UPDATE issue_triage_requests SET consumed=1 WHERE comment=42")
            rows.pop(0)
            issue_triage.process(path, PROJECT, lambda: True)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT since, page, anchor FROM issue_triage_cursor").fetchone(),
                                 (ACTIVATION.isoformat(), 1, None))
                self.assertEqual(db.execute("SELECT comment FROM issue_triage_requests ORDER BY comment").fetchall(),
                                 [(42,), (43,)])
            for _ in range(2):
                issue_triage.process(path, PROJECT, lambda: True)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT comment, consumed FROM issue_triage_requests ORDER BY comment")
                                 .fetchall(), [(42, 1), (43, 0), (44, 0), (45, 0)])
        self.assertEqual(requests, [(2, 1), (2, 2), (1, 2), (2, 1), (2, 2), (1, 2)])

    def test_oversized_page_retries_at_same_offset_and_keeps_success_if_later_page_times_out(self):
        requests = []

        def respond(request):
            size, page = int(request.url.params["per_page"]), int(request.url.params["page"])
            requests.append((size, page))
            if size == 4:
                return httpx.Response(200, content=b" " * 1001)
            if size == 1:
                return httpx.Response(200, json=[{"id": 41}])
            if page == 4:
                raise httpx.ReadTimeout("stalled")
            return httpx.Response(200, json=[note(), {"id": 43}])

        def github(project, operation, *args, seconds):
            async def discover():
                async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                    return await operation(client, project, *args)

            return asyncio.run(discover())

        scan = issue_triage.Scan(ACTIVATION, SINCE, page=2, size=4, anchor=41)
        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "LIST_BYTES", 1000), \
             patch.object(issue_triage, "github", side_effect=github):
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db:
                checkpoint = issue_triage.scan_comments(db, PROJECT, scan, ACTIVATION)
                self.assertEqual(db.execute("SELECT page, page_size, anchor FROM issue_triage_cursor").fetchone(),
                                 (7, 1, 43))
                self.assertEqual(db.execute("SELECT comment FROM issue_triage_requests").fetchall(), [(42,)])
        self.assertEqual(requests, [(4, 2), (2, 3), (1, 4), (2, 4)])
        self.assertEqual((checkpoint.offset, checkpoint.size), (6, 1))

    def test_fast_resumed_scan_recovers_page_size_without_moving_its_offset(self):
        requests = []
        rows = [{"id": i} for i in range(42, 58)]

        def respond(request):
            page, size = int(request.url.params["page"]), int(request.url.params["per_page"])
            requests.append((size, page))
            start = (page - 1) * size
            return httpx.Response(200, json=rows[start:start + size])

        def github(project, operation, *args, seconds):
            async def discover():
                async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                    return await operation(client, project, *args)
            return asyncio.run(discover())

        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "github", side_effect=github):
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db:
                scan = issue_triage.Scan(ACTIVATION, SINCE, page=2, size=2, anchor=43)
                result = issue_triage.scan_comments(db, PROJECT, scan, ACTIVATION)
        self.assertEqual(requests, [(2, 2), (1, 2), (4, 2), (1, 4), (8, 2), (1, 8)])
        self.assertEqual((result.page, result.size, result.offset, result.anchor), (2, 16, 16, 57))

    def test_slow_success_preserves_its_requests_and_shrinks_the_next_page(self):
        scan = issue_triage.Scan(ACTIVATION, SINCE, page=2, size=4, anchor=41)
        candidates = [(12, 42, 7, STAMP)]
        response = candidates, replace(scan, page=3, anchor=45)
        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "github", return_value=response) as read, \
             patch.object(issue_triage.time, "monotonic", side_effect=[10, 10, 16, 25]):
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db:
                result = issue_triage.scan_comments(db, PROJECT, scan, ACTIVATION)
                self.assertEqual(db.execute("SELECT comment FROM issue_triage_requests").fetchall(), [(42,)])
        read.assert_called_once_with(PROJECT, issue_triage.discover, scan, ACTIVATION, seconds=15)
        self.assertEqual((result.page, result.offset, result.size, result.anchor), (5, 8, 2, 45))

    def test_oversized_singleton_pauses_without_skipping_the_page(self):
        initial = issue_triage.Scan(ACTIVATION, SINCE, page=8, size=1, anchor=42)
        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "now", return_value=SINCE), \
             patch.object(issue_triage, "github", side_effect=issue_triage.requester_access.ResponseTooLarge) as read:
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db, self.assertLogs("cursor_pr.issue_triage"):
                stalled = issue_triage.scan_comments(db, PROJECT, initial, ACTIVATION)
                self.assertEqual(db.execute("SELECT page, page_size, retry_after FROM issue_triage_cursor").fetchone(),
                                 (8, 1, (SINCE + issue_triage.PAGE_RETRY_BACKOFF).isoformat()))
                self.assertEqual(stalled, issue_triage.scan_comments(db, PROJECT, stalled, ACTIVATION))
            self.assertEqual(read.call_count, 1)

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
                                               lambda: claims.append(True) or True, lambda: changed, ACTIVATION)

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

    def test_upgrade_restarts_activation_and_discards_unsent_legacy_requests(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "now", return_value=SINCE):
            path = Path(tmp) / "queue.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE issue_triage_cursor (project TEXT PRIMARY KEY, since TEXT, policy TEXT)")
                db.execute("INSERT INTO issue_triage_cursor VALUES (?, ?, ?)",
                           (PROJECT.key, ACTIVATION.isoformat(), "policy"))
                db.execute("""CREATE TABLE issue_triage_requests (
                    project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL, author INTEGER NOT NULL,
                    created TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, consumed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(project, comment)
                )""")
                db.execute("""INSERT INTO issue_triage_requests (project, number, comment, author, created)
                    VALUES (?, ?, ?, ?, ?)""", (PROJECT.key, 12, 42, 7, STAMP))
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT since, activated, page FROM issue_triage_cursor").fetchone(),
                                 (SINCE.isoformat(), SINCE.isoformat(), 1))
                self.assertEqual(db.execute("SELECT consumed, retry_at FROM issue_triage_requests").fetchone(), (1, 0))

    def test_upgrading_an_interrupted_scan_rewinds_and_keeps_the_cooldown(self):
        cooldown = (SINCE + timedelta(minutes=1)).isoformat()
        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "now", return_value=SINCE), \
             patch.object(issue_triage, "github") as read:
            path = Path(tmp) / "queue.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("""CREATE TABLE issue_triage_cursor (
                    project TEXT PRIMARY KEY, since TEXT, policy TEXT, activated TEXT, scan_start TEXT,
                    page INTEGER, page_size INTEGER, retry_after TEXT
                )""")
                db.execute("INSERT INTO issue_triage_cursor VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                           (PROJECT.key, SINCE.isoformat(), "policy", ACTIVATION.isoformat(),
                            SINCE.isoformat(), 4, 16, cooldown))
                db.execute(issue_triage.SCHEMA[1])
                db.execute("""INSERT INTO issue_triage_requests (project, number, comment, author, created)
                    VALUES (?, ?, ?, ?, ?)""", (PROJECT.key, 12, 42, 7, STAMP))
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("""SELECT since, activated, scan_start, page, page_size, retry_after,
                    sort_order, anchor FROM issue_triage_cursor""").fetchone(),
                                 (SINCE.isoformat(), ACTIVATION.isoformat(), None, 1, 16, cooldown, "created", None))
                self.assertEqual(db.execute("SELECT consumed FROM issue_triage_requests").fetchone(), (0,))
            issue_triage.process(path, PROJECT, lambda: True)
            read.assert_not_called()

    def test_history_pruning_respects_the_scan_boundary_and_keeps_pending_rows(self):
        next_stamp = issue_triage.forge_time(SINCE + timedelta(seconds=1))
        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "now", return_value=SINCE), \
             patch.object(issue_triage, "PRUNE_LIMIT", 2), \
             patch.object(issue_triage, "scan_comments", side_effect=lambda _, __, scan, ___: scan):
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db:
                db.executemany("""INSERT INTO issue_triage_requests
                    (project, number, comment, author, created, consumed, attempts)
                    VALUES (?, 12, ?, 7, ?, ?, ?)""",
                               [(PROJECT.key, 42, STAMP, 1, 0), (PROJECT.key, 43, STAMP, 0, 3),
                                (PROJECT.key, 44, STAMP, 0, 0), (PROJECT.key, 45, next_stamp, 1, 0),
                                (PROJECT.key, 46, STAMP, 1, 0)])
            issue_triage.process(path, PROJECT, lambda: True)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT comment FROM issue_triage_requests ORDER BY comment").fetchall(),
                                 [(44,), (45,), (46,)])

    def test_reply_retry_uses_valid_forge_headers_and_a_bounded_default(self):
        for headers, expected in (
            ({"Retry-After": "20"}, 1020),
            ({"Retry-After": "Thu, 01 Jan 1970 00:20:00 GMT"}, 1200),
            ({"Retry-After": "20", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1200"}, 1200),
            ({"Retry-After": "invalid", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "900"}, 1060),
            ({"X-RateLimit-Reset": "1200"}, 1200),
            ({}, 1060),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(issue_triage.reply_retry_at(httpx.Headers(headers), 1000), expected)

    def test_definite_reply_rejections_wait_across_restarts_and_stop_at_the_cap(self):
        for statuses, headers, final in (
            ((429, 201), {"Retry-After": "23"}, (1, 1)),
            ((403, 403, 403), {"Retry-After": "23"}, (3, 0)),
            ((403,), {}, (1, 1)),
        ):
            with self.subTest(statuses=statuses), tempfile.TemporaryDirectory() as tmp:
                requests, sends = [], []
                route = operations(requests)

                def respond(request):
                    if request.url.path == f"{ROOT}/issues/comments":
                        return httpx.Response(200, json=[note()])
                    if request.method == "POST":
                        sends.append(request)
                        return httpx.Response(statuses[len(sends) - 1], headers=headers)
                    return route.handle_request(request)

                def github(project, operation, *args, seconds):
                    async def run():
                        async with httpx.AsyncClient(base_url=issue_triage.API, transport=httpx.MockTransport(respond)) as client:
                            return await operation(client, project, *args)
                    return asyncio.run(run())

                state = Path(tmp)

                def poll():
                    issue_triage.run({PROJECT.key: PROJECT}, Jobs(state), lambda: False)

                with patch.object(issue_triage, "github", side_effect=github), \
                     patch.object(issue_triage, "now", return_value=ACTIVATION), \
                     patch.object(issue_triage.time, "time", return_value=1000) as clock, \
                     patch.object(issue_triage.triage, "report_issue", return_value=None) as report, \
                     self.assertLogs("cursor_pr.issue_triage"):
                    poll()
                    for index in range(1, len(statuses)):
                        with sqlite3.connect(state / "requests.sqlite3") as db:
                            self.assertEqual(db.execute("""SELECT attempts, consumed, retry_at
                                FROM issue_triage_requests""").fetchone(), (index, 0, 1000 + index * 23))
                        clock.return_value = 1000 + index * 23 - 0.1
                        poll()
                        self.assertEqual((len(sends), report.call_count), (index, index))
                        clock.return_value = 1000 + index * 23
                        poll()
                    clock.return_value += 61
                    poll()
                self.assertEqual((len(sends), report.call_count), (len(statuses), len(statuses)))
                with sqlite3.connect(state / "requests.sqlite3") as db:
                    self.assertEqual(db.execute("SELECT attempts, consumed FROM issue_triage_requests").fetchone(), final)

    def test_project_reply_cooldown_survives_restart_and_defers_terminal_pruning(self):
        other = replace(PROJECT, slug="org/other", url="https://github.com/org/other")
        projects = {p.key: 'policy' for p in (PROJECT, other)}
        sends = []

        def github(project, operation, job, body, claim, setup_changed, activated, *, seconds):
            self.assertTrue(claim())
            sends.append((project.key, job[1]))
            if job[1] == 42:
                raise issue_triage.ReplyRateLimited(1023)
            return True

        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "now", return_value=ACTIVATION), \
             patch.object(issue_triage.time, "time", return_value=1000) as clock, \
             patch.object(issue_triage, "github", side_effect=github), \
             patch.object(issue_triage.triage, "report_issue", return_value=None) as report, \
             patch.object(issue_triage, "scan_comments", side_effect=lambda _, __, scan, ___: replace(scan, since=SINCE)) as scan, \
             self.assertLogs("cursor_pr.issue_triage"):
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, projects)
            with sqlite3.connect(path) as db:
                db.executemany("""INSERT INTO issue_triage_requests (project, number, comment, author, created, attempts)
                    VALUES (?, 12, ?, 7, ?, ?)""", [(PROJECT.key, 42, STAMP, 2), (PROJECT.key, 43, STAMP, 2),
                                                    (other.key, 44, STAMP, 0)])
            issue_triage.process(path, PROJECT, lambda: False)
            issue_triage.reconcile(path, projects)
            clock.return_value = 1022
            issue_triage.process(path, PROJECT, lambda: False)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT attempts, retry_at FROM issue_triage_requests WHERE comment=42")
                                 .fetchone(), (3, 1023))
            self.assertEqual(sends, [(PROJECT.key, 42)])
            issue_triage.process(path, other, lambda: False)
            self.assertEqual(sends, [(PROJECT.key, 42), (other.key, 44)])
            clock.return_value = 1023
            issue_triage.process(path, PROJECT, lambda: False)
            with sqlite3.connect(path) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM issue_triage_requests WHERE comment=42").fetchone())
        self.assertEqual(sends, [(PROJECT.key, 42), (other.key, 44), (PROJECT.key, 43)])
        self.assertEqual((report.call_count, scan.call_count), (3, 4))

    def test_due_older_reply_keeps_its_place_ahead_of_new_requests(self):
        sent = []
        newer_stamp = issue_triage.forge_time(SINCE + timedelta(seconds=1))

        def github(project, operation, job, body, claim, setup_changed, activated, *, seconds):
            self.assertTrue(claim())
            sent.append(job[1])
            return True

        with tempfile.TemporaryDirectory() as tmp, patch.object(issue_triage, "now", return_value=ACTIVATION), \
             patch.object(issue_triage.time, "time", return_value=1022) as clock, \
             patch.object(issue_triage, "github", side_effect=github), \
             patch.object(issue_triage.triage, "report_issue", return_value=None) as report, \
             patch.object(issue_triage, "scan_comments", side_effect=lambda _, __, scan, ___: scan):
            path = Path(tmp) / "queue.sqlite3"
            issue_triage.reconcile(path, {PROJECT.key: "policy"})
            with sqlite3.connect(path) as db:
                db.executemany("""INSERT INTO issue_triage_requests (project, number, comment, author, created,
                    attempts, retry_at) VALUES (?, 12, ?, 7, ?, ?, ?)""",
                               [(PROJECT.key, 43, STAMP, 1, 1023), (PROJECT.key, 44, STAMP, 0, 0),
                                (PROJECT.key, 42, newer_stamp, 0, 0)])
            issue_triage.process(path, PROJECT, lambda: False)
            self.assertEqual(sent, [])
            report.assert_not_called()
            clock.return_value = 1023
            for _ in range(3):
                issue_triage.process(path, PROJECT, lambda: False)
        self.assertEqual(sent, [43, 44, 42])

    def test_lost_post_response_is_never_replayed_after_restart(self):
        sends = []
        row = (12, 42, 7, STAMP)

        def github(project, operation, *args, seconds):
            if operation is issue_triage.discover:
                scan, _ = args
                return [row], replace(scan, page=1)
            job, body, claim, _, _ = args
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
