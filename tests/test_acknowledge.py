from contextlib import closing, nullcontext
from collections import defaultdict
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from unittest.mock import Mock, patch

import httpx

from cursor_pr import acknowledge, source
from cursor_pr.acknowledge import NOTICE, Acknowledgement
from cursor_pr.config import project_from
from cursor_pr.poll import Jobs, cycle, main
from cursor_pr.source import ReviewError

ME, OTHER = 42, 7
GITHUB = "https://api.github.com/repos/acme/github/issues/comments/81/reactions"
GITLAB = "https://gitlab.com/api/v4/projects/acme%2Fgitlab/merge_requests/3/award_emoji"
NOTE = GITLAB.replace("/award_emoji", "/notes/81/award_emoji")  # Where a comment's own thumbs-up goes.
CLEAR = "Could not clear the queued marker on acme/github#3 comment 81: HTTP"


class Offline(unittest.TestCase):
    """Nothing here may reach a forge: an unmocked call fails instead of being sent."""

    def setUp(self):
        def connect(*args, **kwargs):
            raise AssertionError("This test tried to open a network connection")
        patcher = patch("socket.socket.connect", side_effect=connect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()


class MarkerTests(Offline):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.gh, self.gl = [
            project_from(dict(provider=p, url=f"https://{p}.com/acme/{p}", requester_ids=[7],
                              checkout=tmp.name)) for p in ("github", "gitlab")]
        self.start(patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.com/api/v4"}))
        self.start(patch.object(acknowledge, "reviewer_token", return_value="fixture"))
        client = httpx.Client
        self.start(patch.object(acknowledge.httpx, "Client",
                                side_effect=lambda **opts: client(transport=httpx.MockTransport(self.respond), **opts)))
        self.calls = []
        self.refuse = {}
        self.eyes = [dict(id=11, user=dict(id=OTHER), content="eyes"), dict(id=13, user=dict(id=ME), content="heart")]
        self.awards = [dict(id=21, name="hourglass", user=dict(id=OTHER)), dict(id=23, name="fire", user=dict(id=ME))]
        self.thanks = defaultdict(list)  # Each comment's own awards, by comment.
        self.ids = iter(range(101, 100000))  # Reaction and award IDs never repeat, as on a forge.
        self.account = dict(id=ME, login="reviewer-bot")

    def respond(self, request):
        self.calls.append((request.method, str(request.url), request.headers, request.content))
        url = str(request.url)
        status = self.refuse.get((request.method, url.split("?")[0]))
        if status:
            return httpx.Response(status, json=dict(message="details the log must not quote"), request=request)
        github = "api.github.com" in url
        if url.endswith("/user"):
            # A GitHub App installation token cannot read the account it acts as.
            return httpx.Response(403 if github else 200, json=self.account, request=request)
        given = json.loads(request.content or b"{}")
        comment = int(url.split("/comments/")[1].split("/")[0]) if github else None
        if github:
            rows, field, wanted, same = self.eyes, "content", given.get("content"), lambda row: row.get("comment", 81) == comment
        elif "/notes/" in url:
            rows, field, wanted, same = self.thanks[int(url.split("/notes/")[1].split("/")[0])], "name", request.url.params.get("name"), lambda row: True
        else:
            rows, field, wanted, same = self.awards, "name", request.url.params.get("name"), lambda row: True
        shown = [row for row in rows if same(row)]
        if request.method == "GET":
            return httpx.Response(200, json=[row for row in shown if not wanted or row[field] == wanted], request=request)
        if request.method == "POST" and (mine := [row for row in shown if row["user"]["id"] == ME and row[field] == wanted]):
            # An account reacts once with a content: GitHub answers 200 with the reaction it has of
            # that content, 201 for another kind (GitHub, "Create reaction for an issue comment"); GitLab 409.
            return httpx.Response(200 if github else 409, json=mine[0], request=request)
        if request.method == "POST":
            rows.append(dict(id=next(self.ids), user=dict(id=ME), **{field: wanted}, **({"comment": comment} if github else {})))
            return httpx.Response(200 if github else 201, json=rows[-1], request=request)
        self.assertRegex(url, r"/(reactions|award_emoji)/[0-9]+$")  # Deleted by ID, never by a search.
        rows[:] = [row for row in rows if row["id"] != int(url.rsplit("/", 1)[1])]
        return httpx.Response(204, request=request)

    def sent(self):
        return [(method, url) for method, url, _, _ in self.calls]

    def check_headers(self, forge):
        for _, url, headers, _ in self.calls:
            self.assertEqual(url.split("/")[2], "api.github.com" if forge == "github" else "gitlab.com")
            self.assertEqual(headers["authorization" if forge == "github" else "private-token"],
                             "Bearer fixture" if forge == "github" else "fixture")
            self.assertNotIn("private-token" if forge == "github" else "authorization", headers)

    def ack(self):
        jobs = Jobs(self.state)
        for project in (self.gh, self.gl):
            for comment in (81, 82):
                jobs.enqueue(project.key, 3, comment, acknowledge=True)
        return Acknowledgement(jobs, self.state)

    def test_github_marker_uses_the_comment_reaction_endpoints(self):
        ack = self.ack()
        ack.queued(self.gh, 3, 81)
        self.assertEqual(self.calls, [("POST", GITHUB, self.calls[0][2], b'{"content":"eyes"}')])
        ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual(self.sent(), [
            ("POST", GITHUB),
            ("POST", GITHUB),  # Asked for again: the answer names the reaction that is there.
            ("DELETE", GITHUB + "/101"),  # Not the other account's reaction, nor our own different one.
            ("POST", GITHUB)])  # The command is done: the comment gets a thumbs-up in its place.
        self.assertEqual(self.calls[-1][3], b'{"content":"+1"}')
        self.check_headers("github")
        self.assertEqual([(row["content"], row["user"]["id"]) for row in self.eyes],
                         [("eyes", OTHER), ("heart", ME), ("+1", ME)])
        self.assertIsNone(ack.jobs.acknowledgement((self.gh.key, 3, 81)))

    def test_gitlab_marker_uses_the_merge_request_award(self):
        ack = self.ack()
        ack.queued(self.gl, 3, 81)
        self.assertEqual(self.sent(), [
            ("GET", "https://gitlab.com/api/v4/user"),
            ("GET", GITLAB + "?per_page=100&page=1"),
            ("POST", GITLAB + "?name=hourglass")])
        self.assertEqual(self.calls[-1][3], b"")
        while job := ack.jobs.next():
            ack.jobs.finish(job, "reviewed")
        ack.finished(self.gl, 3, 81, "reviewed")
        self.assertEqual(self.sent()[3:], [
            ("GET", "https://gitlab.com/api/v4/user"),
            ("GET", GITLAB + "?per_page=100&page=1"),
            ("DELETE", GITLAB + "/101"),
            ("GET", "https://gitlab.com/api/v4/user"),  # The thumbs-up is an award on the comment itself.
            ("GET", NOTE + "?per_page=100&page=1"),
            ("POST", NOTE + "?name=thumbsup")])
        self.check_headers("gitlab")
        self.assertEqual([row["id"] for row in self.awards], [21, 23])
        self.assertEqual([(row["name"], row["user"]["id"]) for row in self.thanks[81]], [("thumbsup", ME)])

    def test_one_marker_per_request_and_a_shared_award_is_added_once_and_removed_last(self):
        jobs = Jobs(self.state)
        ack = Acknowledgement(jobs, self.state)
        ack.queued(self.gh, 3, 81)
        ack.queued(self.gh, 3, 82)  # Another comment gets a reaction of its own.
        self.assertEqual(self.sent(), [("POST", GITHUB), ("POST", GITHUB.replace("comments/81/", "comments/82/"))])
        for comment in (81, 82):
            jobs.enqueue(self.gl.key, 3, comment, acknowledge=True)
            ack.queued(self.gl, 3, comment)
        self.assertEqual(self.sent()[2:], [
            ("GET", "https://gitlab.com/api/v4/user"), ("GET", GITLAB + "?per_page=100&page=1"),
            ("POST", GITLAB + "?name=hourglass"), ("GET", "https://gitlab.com/api/v4/user"),
            ("GET", GITLAB + "?per_page=100&page=1")])
        self.calls.clear()
        ack.finished(self.gl, 3, 81, "reviewed")
        self.assertEqual(self.sent(), [  # The merge request keeps its marker while a request waits; the
            ("GET", "https://gitlab.com/api/v4/user"),  # comment that is done gets its thumbs-up all the same.
            ("GET", NOTE + "?per_page=100&page=1"),
            ("POST", NOTE + "?name=thumbsup")])
        for _ in range(2):
            jobs.finish(jobs.next(), "reviewed")  # Only a started request is finished.
        self.calls.clear()
        ack.finished(self.gl, 3, 82, "reviewed")
        self.assertEqual(self.sent(), [("GET", "https://gitlab.com/api/v4/user"),
                                       ("GET", GITLAB + "?per_page=100&page=1"), ("DELETE", GITLAB + "/103"),
                                       ("GET", "https://gitlab.com/api/v4/user"),
                                       ("GET", NOTE.replace("notes/81/", "notes/82/") + "?per_page=100&page=1"),
                                       ("POST", NOTE.replace("notes/81/", "notes/82/") + "?name=thumbsup")])
        self.assertEqual([row["id"] for row in self.awards], [21, 23])
        self.assertEqual([sorted(self.thanks), [row["name"] for row in self.thanks[82]]], [[81, 82], ["thumbsup"]])

    def test_marker_refused_for_good_is_not_asked_for_again_and_its_removal_says_nothing(self):
        ack = self.ack()
        self.refuse = {("POST", GITHUB): 403}  # As without the Issues permission.
        with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.queued(self.gh, 3, 81)
            ack.starting(self.gh, 3, 81)
            # The removal asks, in case an earlier poller did mark it, and is refused the same way.
            ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual(self.sent(), [("POST", GITHUB), ("POST", GITHUB), ("POST", GITHUB)])
        self.assertEqual([line.split(": ", 1)[1] for line in logged.output], ["HTTP 403", "HTTP 403"])
        self.assertIn("The thumbs-up on acme/github#3 comment 81 may be left out", logged.output[1])
        self.assertIsNone(ack.jobs.acknowledgement((self.gh.key, 3, 81)))

    def test_no_time_left_is_not_a_failed_try(self):
        ack = self.ack()
        job = self.gh.key, 3, 81
        ack.jobs.next()
        ack.jobs.finish(job, "failed")
        with self.assertNoLogs("cursor_pr.acknowledge", level="WARNING"):
            ack.finished(self.gh, 3, 81, "failed", acknowledge.time.monotonic() - 1)
        self.assertEqual(self.calls, [])
        owed = ack.jobs.owed(job)
        self.assertEqual([owed[name] for name in ("cleared", "cleared_tries", "notice_sent", "notice_sent_tries")], [0] * 4)
        self.assertIn((*job, "failed"), ack.jobs.unfinished_acknowledgements(acknowledge.time.time()))  # Still due.

    def test_marker_turned_away_for_now_is_asked_for_again_when_the_review_starts(self):
        ack = self.ack()
        for refuse in ({("POST", GITHUB): 429}, {("POST", GITHUB): 502}):
            self.refuse = refuse
            with self.assertLogs("cursor_pr.acknowledge", level="WARNING"):
                ack.queued(self.gh, 3, 81)
        self.refuse = {}
        ack.starting(self.gh, 3, 81)
        self.assertEqual(len(self.eyes), 3)
        self.calls.clear()
        ack.starting(self.gh, 3, 81)  # Marked now.
        self.assertEqual(self.calls, [])

    def test_reaction_this_process_knows_nothing_about_is_found_and_removed(self):
        # GitHub made the reaction and the answer never arrived, or the poller stopped right after.
        ack = self.ack()
        respond = self.respond

        def timed_out(request):
            respond(request)
            raise httpx.ReadTimeout("no answer", request=request)
        with patch.object(self, "respond", timed_out), self.assertLogs("cursor_pr.acknowledge", level="WARNING"):
            ack.queued(self.gh, 3, 81)
        self.assertEqual(len(self.eyes), 3)
        Acknowledgement(Jobs(self.state), self.state).finished(self.gh, 3, 81, "reviewed")  # After a restart.
        self.assertEqual([row["id"] for row in self.eyes if row["content"] != "+1"], [11, 13])
        self.assertIsNone(Jobs(self.state).acknowledgement((self.gh.key, 3, 81)))

    def test_removal_stays_owed_while_the_forge_may_still_hold_the_marker(self):
        job = self.gh.key, 3, 81
        ack = self.ack()
        ack.queued(self.gh, 3, 81)
        for status, headers in ((502, {}), (429, {}), (403, {"retry-after": "60"}), (403, {"x-ratelimit-remaining": "0"})):
            with self.subTest(status=status, headers=headers):
                limited = lambda request: httpx.Response(status, headers=headers, json={}, request=request)
                with patch.object(self, "respond", limited), self.assertLogs("cursor_pr.acknowledge", level="WARNING"):
                    ack.finished(self.gh, 3, 81, "reviewed")
                self.assertEqual(ack.jobs.acknowledgement(job), (0, 0))
        ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual([row["id"] for row in self.eyes if row["content"] != "+1"], [11, 13])
        self.assertIsNone(ack.jobs.acknowledgement(job))

    def test_marker_written_and_then_refused_at_its_removal_is_said_to_be_left(self):
        ack = self.ack()
        job = self.gh.key, 3, 81
        ack.queued(self.gh, 3, 81)  # Written. The credential loses the permission during the review.
        ack.jobs.next()
        ack.jobs.finish(job, "reviewed")
        self.refuse = {("POST", GITHUB): 403}
        with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual([line.split(": ", 1)[1] for line in logged.output], ["HTTP 403", "HTTP 403"])
        self.assertIn("may be left in place", logged.output[0])
        self.assertIn("The thumbs-up on acme/github#3 comment 81 may be left out", logged.output[1])
        self.assertIsNone(ack.jobs.acknowledgement(job))  # Final: not tried again.

    def test_reaction_github_wrote_when_asked_is_removed_even_when_the_time_is_up(self):
        ack = self.ack()
        job = self.gh.key, 3, 81
        ack.jobs.next()
        ack.jobs.finish(job, "reviewed")  # Never marked: the lookup below writes the reaction.
        clock = [1000.0]
        answer = self.respond

        def slow(request):
            clock[0] += 3 if request.method == "POST" else 0
            return answer(request)
        self.respond = slow
        with patch.object(acknowledge.time, "monotonic", side_effect=lambda: clock[0]):
            ack.finished(self.gh, 3, 81, "reviewed", 1002.0)
        self.assertEqual([method for method, _ in self.sent()], ["POST", "DELETE"])
        self.assertEqual([row for row in self.eyes if row["user"]["id"] == ME and row["content"] == "eyes"], [])
        # The removal took what was left: the thumbs-up is no try, and is owed until a later cycle.
        self.assertEqual(ack.jobs.owed(job)["thanked"], 0)
        ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual([method for method, _ in self.sent()], ["POST", "DELETE", "POST"])
        self.assertIsNone(ack.jobs.owed(job))

    def test_time_running_out_between_two_calls_of_one_removal_is_a_try(self):
        ack = self.ack()
        job = self.gl.key, 3, 81
        while started := ack.jobs.next():
            ack.jobs.finish(started, "reviewed")
        clock = [1000.0]
        answer = self.respond

        def slow(request):
            clock[0] += 3  # The account is read; by then the time for the award listing is gone.
            return answer(request)
        self.respond = slow
        with patch.object(acknowledge.time, "monotonic", side_effect=lambda: clock[0]), \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.finished(self.gl, 3, 81, "reviewed", 1002.0)
        self.assertEqual([method for method, _ in self.sent()], ["GET"])
        self.assertIn("no time left for it in this cycle", logged.output[0])
        owed = ack.jobs.owed(job)
        self.assertEqual((owed["cleared"], owed["cleared_tries"]), (0, 1))
        self.assertEqual((owed["thanked"], owed["thanked_tries"]), (0, 0))  # Nothing of the thumbs-up was started.
        # The removal waits its minute, and the thumbs-up it left no time for waits with it.
        self.assertNotIn((*job, "reviewed"), ack.jobs.unfinished_acknowledgements(time.time()))
        self.calls.clear()
        later = owed["cleared_retry_at"] + 1
        with patch.object(acknowledge.time, "monotonic", side_effect=lambda: clock[0] + 120), \
                patch.object(acknowledge.time, "time", return_value=later):
            ack.finished(self.gl, 3, 81, "reviewed", clock[0] + 140, later)
        self.assertEqual(self.sent(), [("GET", "https://gitlab.com/api/v4/user"),
                                       ("GET", GITLAB + "?per_page=100&page=1"),  # No marker of ours: nothing to delete.
                                       ("GET", "https://gitlab.com/api/v4/user"),
                                       ("GET", NOTE + "?per_page=100&page=1"), ("POST", NOTE + "?name=thumbsup")])
        self.assertIsNone(ack.jobs.owed(job))

    def test_thumbs_up_already_on_the_comment_is_not_asked_for_again(self):
        ack = self.ack()
        self.eyes.append(dict(id=30, user=dict(id=ME), content="+1", comment=81))
        self.thanks[81].append(dict(id=31, name="thumbsup", user=dict(id=ME)))
        ack.finished(self.gh, 3, 81, "reviewed")  # Asked for, to learn whether it is there: answered with it.
        self.assertEqual(self.sent()[-2:], [("DELETE", GITHUB + "/101"), ("POST", GITHUB)])
        ack.finished(self.gl, 3, 81, "partial")
        self.assertEqual(self.sent()[-2:], [("GET", "https://gitlab.com/api/v4/user"),
                                            ("GET", NOTE + "?per_page=100&page=1")])
        self.assertEqual([(row["id"], row["content"]) for row in self.eyes if row["user"]["id"] == ME], [(13, "heart"), (30, "+1")])
        self.assertEqual([row["id"] for row in self.thanks[81]], [31])

    def test_thumbs_up_refused_for_good_ends_the_part_with_one_line_unless_the_comment_is_gone(self):
        ack = self.ack()
        self.refuse = {("POST", NOTE): 403}  # As without the Issues permission on GitHub.
        with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.finished(self.gl, 3, 81, "reviewed")
        self.assertEqual(self.sent()[-3:], [("GET", "https://gitlab.com/api/v4/user"),
                                            ("GET", NOTE + "?per_page=100&page=1"), ("POST", NOTE + "?name=thumbsup")])
        self.assertEqual(logged.output, ["WARNING:cursor_pr.acknowledge:The thumbs-up on acme/gitlab#3 comment 81 "
                                         "may be left out: HTTP 403"])
        self.assertIsNone(ack.jobs.acknowledgement((self.gl.key, 3, 81)))  # Given up at once: not asked for again.
        self.assertFalse(any(self.thanks.values()))
        jobs = Jobs(self.state)
        jobs.enqueue(self.gl.key, 3, 82, acknowledge=True)
        self.refuse = {("POST", NOTE.replace("notes/81/", "notes/82/")): 404}  # The comment was deleted meanwhile.
        with self.assertNoLogs("cursor_pr.acknowledge", level="WARNING"):
            Acknowledgement(jobs, self.state).finished(self.gl, 3, 82, "reviewed")
        self.assertIsNone(jobs.acknowledgement((self.gl.key, 3, 82)))

    def test_thumbs_up_no_time_was_left_for_is_owed_until_a_later_cycle(self):
        jobs = Jobs(self.state)
        job = self.gh.key, 3, 81
        jobs.enqueue(*job, acknowledge=True)
        jobs.next()
        jobs.finish(job, "reviewed")
        ack = Acknowledgement(jobs, self.state)
        with patch.object(acknowledge, "thank", side_effect=acknowledge.OutOfTime()) as thanks, \
                self.assertNoLogs("cursor_pr.acknowledge", level="WARNING"):
            ack.finished(self.gh, 3, 81, "reviewed")
        thanks.assert_called_once_with(self.gh, 3, 81, mock.ANY)
        # The removal is done and stays done; the thumbs-up is no try, and is still owed, due at once.
        owed = jobs.owed(job)
        self.assertEqual([owed[name] for name in ("cleared", "cleared_tries", "thanked", "thanked_tries")], [1, 0, 0, 0])
        self.assertEqual(jobs.unfinished_acknowledgements(0), [(*job, "reviewed")])
        self.calls.clear()
        ack.finished(self.gh, 3, 81, "reviewed")  # The next cycle: only the thumbs-up is asked for.
        self.assertEqual([call[3] for call in self.calls], [b'{"content":"+1"}'])
        self.assertIsNone(jobs.acknowledgement(job))

    def test_an_ignored_request_is_not_thanked(self):
        ack = self.ack()
        while job := ack.jobs.next():
            ack.jobs.finish(job, "ignored")  # A GitLab note that is not public was never answered.
        self.calls.clear()
        ack.finished(self.gl, 3, 81, "ignored")
        self.assertEqual(self.sent(), [("GET", "https://gitlab.com/api/v4/user"),  # Never marked: nothing to remove.
                                       ("GET", GITLAB + "?per_page=100&page=1")])
        self.assertFalse(any(self.thanks.values()))

    def test_an_undecided_command_is_not_thanked(self):
        # A retry command posted after its change closed gets a receipt that says to post again.
        ack = self.ack()
        job = self.gh.key, 3, 81
        ack.queued(self.gh, 3, 81)
        ack.jobs.finish(ack.jobs.next(), "undecided")
        self.calls.clear()
        ack.finished(self.gh, 3, 81, "undecided")
        self.assertEqual(self.sent(), [("POST", GITHUB), ("DELETE", GITHUB + "/101")])
        self.assertEqual([row["content"] for row in self.eyes], ["eyes", "heart"])
        self.assertIsNone(ack.jobs.acknowledgement(job))  # With no thumbs-up owed, its record is gone.
        self.assertEqual(ack.jobs.unfinished_acknowledgements(), [])

    def test_the_thumbs_up_waits_for_the_marker_to_be_gone(self):
        # It takes the marker's place, so it is not put beside a marker still on the comment.
        ack = self.ack()
        job = self.gh.key, 3, 81
        ack.queued(self.gh, 3, 81)
        ack.jobs.finish(ack.jobs.next(), "reviewed")
        self.refuse = {("DELETE", GITHUB + "/101"): 500}  # For now only: the removal is tried again later.
        with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual(self.sent()[-2:], [("POST", GITHUB), ("DELETE", GITHUB + "/101")])  # No thumbs-up yet.
        self.assertEqual([row["content"] for row in self.eyes], ["eyes", "heart", "eyes"])
        self.assertEqual(len(logged.output), 1)
        owed = ack.jobs.owed(job)
        self.assertEqual([owed[name] for name in ("cleared", "cleared_tries", "thanked", "thanked_tries")], [0, 1, 0, 0])
        # Nothing of the request is due before the removal's next try.
        self.assertNotIn((*job, "reviewed"), ack.jobs.unfinished_acknowledgements(owed["cleared_retry_at"] - 1))
        self.refuse = {}
        self.calls.clear()
        with patch.object(acknowledge.time, "time", return_value=owed["cleared_retry_at"] + 1):
            ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual([call[1] for call in self.calls], [GITHUB, GITHUB + "/101", GITHUB])
        self.assertEqual(self.calls[-1][3], b'{"content":"+1"}')
        self.assertIsNone(ack.jobs.acknowledgement(job))

    def test_a_thumbs_up_the_forge_did_not_take_is_tried_again_later_and_counted_apart(self):
        job = self.gl.key, 3, 81
        jobs = Jobs(self.state)
        jobs.enqueue(*job, acknowledge=True)
        jobs.next()
        jobs.finish(job, "reviewed")
        ack = Acknowledgement(jobs, self.state)
        self.refuse = {("POST", NOTE): 502}  # For now only.
        with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.finished(self.gl, 3, 81, "reviewed")
        self.assertEqual(logged.output, ["WARNING:cursor_pr.acknowledge:Could not give a thumbs-up to "
                                         "acme/gitlab#3 comment 81: HTTP 502"])
        owed = ack.jobs.owed(job)
        self.assertEqual([owed[name] for name in ("cleared", "cleared_tries", "thanked", "thanked_tries")], [1, 0, 0, 1])
        self.assertAlmostEqual(owed["thanked_retry_at"], acknowledge.time.time() + acknowledge.RETRY_SECONDS, delta=5)
        self.assertNotIn((*job, "reviewed"), ack.jobs.unfinished_acknowledgements(owed["thanked_retry_at"] - 1))
        self.refuse = {}
        self.calls.clear()
        with patch.object(acknowledge.time, "time", return_value=owed["thanked_retry_at"] + 1):
            ack.settle({self.gl.key: self.gl})
        self.assertEqual(self.sent(), [
            ("GET", "https://gitlab.com/api/v4/user"), ("GET", NOTE + "?per_page=100&page=1"), ("POST", NOTE + "?name=thumbsup")])
        self.assertIsNone(ack.jobs.acknowledgement(job))

    def test_records_from_before_the_thumbs_up_owe_it_like_a_new_one(self):
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
            db.execute("""CREATE TABLE requests (project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, head TEXT NOT NULL DEFAULT '', prepared TEXT,
                PRIMARY KEY(project, number, comment))""")
            db.executemany("INSERT INTO requests (project, number, comment, status) VALUES (?,?,?,?)",
                           [(self.gh.key, 3, 81, "reviewed"), (self.gh.key, 3, 82, "failed"), (self.gh.key, 3, 83, "reviewed"),
                            (self.gh.key, 3, 84, "failed")])
            db.execute("""CREATE TABLE acknowledgements (project TEXT NOT NULL, number INTEGER NOT NULL,
                comment INTEGER NOT NULL, notice_sent INTEGER NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0, cleared INTEGER NOT NULL DEFAULT 0,
                notice_tries INTEGER NOT NULL DEFAULT 0, notice_retry_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(project, number, comment))""")
            db.executemany("INSERT INTO acknowledgements (project, number, comment, tries, cleared) VALUES (?,?,?,?,?)",
                           [(self.gh.key, 3, 81, 2, 0), (self.gh.key, 3, 82, 1, 1), (self.gh.key, 3, 83, 1, 1), (self.gh.key, 3, 84, 0, 0)])
            db.execute("UPDATE acknowledgements SET notice_retry_at=? WHERE comment=84", (time.time() + 3600,))
            # 81 owes its removal still; 82 and 83 had theirs removed, the first with a review that failed;
            # 84 owes both, and its notice was tried a moment ago.
        jobs = Jobs(self.state)
        self.assertEqual([row[1] for row in self.sql_columns("acknowledgements")][-3:], ["thanked", "thanked_tries", "thanked_retry_at"])
        owed = jobs.owed((self.gh.key, 3, 81))
        self.assertEqual([owed[name] for name in ("cleared", "cleared_tries", "thanked", "thanked_tries", "thanked_retry_at")],
                         [0, 2, 0, 0, 0])  # Answered: it owes the thumbs-up too, due at once.
        self.assertEqual(jobs.owed((self.gh.key, 3, 82))["thanked"], 0)  # Failed: nothing of the kind is owed.
        # The notice that is due first, then the markers still to be removed, then the thumbs-up of the older
        # request; a notice that waits for its next try does not rank as due.
        self.assertEqual([row[2] for row in jobs.unfinished_acknowledgements(time.time())], [82, 81, 84, 83])
        with patch.object(acknowledge, "notify"), patch.object(acknowledge, "remove"), patch.object(acknowledge, "thank") as thanks:
            ack = Acknowledgement(jobs, self.state)
            ack.settle({self.gh.key: self.gh})
        self.assertEqual([call.args[:3] for call in thanks.call_args_list], [(self.gh, 3, 81), (self.gh, 3, 83)])
        self.assertEqual(jobs.unfinished_acknowledgements(), [(self.gh.key, 3, 84, "failed")])  # Its notice waits for its next try.
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
            db.execute("UPDATE acknowledgements SET retry_at=? WHERE comment=84", (time.time() + 3600,))
        # Nothing of a failed request is fetched for a thumbs-up it does not owe.
        self.assertEqual(jobs.unfinished_acknowledgements(time.time()), [])

    def sql_columns(self, table):
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db:
            return db.execute(f"PRAGMA table_info({table})").fetchall()

    def test_forge_that_keeps_a_response_open_holds_a_call_no_longer_than_its_time(self):
        ack = self.ack()
        job = self.gh.key, 3, 81
        ack.jobs.next()
        ack.jobs.finish(job, "reviewed")
        with httpx.Client() as made:
            client = type(made)
        release, asked = threading.Event(), []
        self.addCleanup(acknowledge.unanswered.clear)
        self.addCleanup(release.set)

        def open_ended(**options):
            def hold(request):
                # As a forge sending a few bytes inside every read timeout: no timeout of httpx's ends it.
                asked.append(request.method)
                if len(asked) == 1:
                    release.wait(30)
                return httpx.Response(200, json=dict(id=101, content=json.loads(request.content or b'{}').get("content", "eyes")),
                                      request=request)
            return client(transport=httpx.MockTransport(hold), **options)
        with patch.object(acknowledge.httpx, "Client", side_effect=open_ended):
            began = time.monotonic()
            with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
                ack.finished(self.gh, 3, 81, "reviewed", began + 3)
            self.assertLess(time.monotonic() - began, 15)  # Not the 30 seconds the forge would have taken.
            self.assertIn("ReadTimeout", logged.output[0])
            self.assertEqual(ack.jobs.owed(job)["cleared_tries"], 1)
            # While that request is still open no other is started to that host: one thread at most is
            # left behind. Nothing is sent, so it is no try and no line.
            with self.assertNoLogs("cursor_pr.acknowledge", level="WARNING"):
                ack.finished(self.gh, 3, 81, "reviewed")
                ack.queued(self.gh, 3, 82)
            self.assertEqual((asked, ack.jobs.owed(job)["cleared_tries"]), (["POST"], 1))
            self.assertNotIn((self.gh.key, 3, 82), ack.marked)
            # Another forge is not kept waiting for this one.
            self.assertEqual(acknowledge.request(self.gl, "GET", "https://gitlab.com/api/v4/user", {}).status_code, 200)
            self.assertEqual(asked, ["POST", "GET"])
            del asked[1:]
            release.set()
            acknowledge.unanswered["api.github.com", 443].join(10)
            ack.finished(self.gh, 3, 81, "reviewed")  # The forge answers again, and so the removal is made.
        self.assertEqual(asked, ["POST", "POST", "DELETE", "POST"])  # The last is the thumbs-up.
        self.assertIsNone(ack.jobs.owed(job))

    def test_request_whose_client_was_not_ready_in_time_sends_nothing_and_is_no_try(self):
        with httpx.Client() as made:
            client = type(made)
        asked, ready = [], threading.Event()

        def slow_to_prepare(**options):
            time.sleep(1.6)  # As a TLS set-up that takes what is left of the time.
            ready.set()
            return client(transport=httpx.MockTransport(lambda request: asked.append(request) or httpx.Response(200)),
                          **options)
        before = acknowledge.started[0]
        self.addCleanup(acknowledge.unanswered.clear)
        with patch.object(acknowledge.httpx, "Client", side_effect=slow_to_prepare) as prepared:
            with self.assertRaises(acknowledge.OutOfTime):
                acknowledge.request(self.gh, "POST", GITHUB, {}, time.monotonic() + 1.2)
            # While that client is still being prepared no second one is, also under another
            # spelling of the same host.
            with self.assertRaises(acknowledge.Busy):
                acknowledge.request(self.gh, "POST", GITHUB.replace("api.github.com", "API.GitHub.com:443"), {})
            self.assertEqual(prepared.call_count, 1)
            self.assertTrue(ready.wait(10))
            acknowledge.unanswered["api.github.com", 443].join(10)
        self.assertEqual((asked, acknowledge.started[0] - before), ([], 0))

    def test_a_call_that_started_is_a_try_however_little_time_it_had(self):
        ack = self.ack()
        job = self.gh.key, 3, 81
        ack.jobs.next()
        ack.jobs.finish(job, "failed")
        with httpx.Client() as made:
            client = type(made)
        waits = []

        def silent(**options):
            def wait(request):
                waits.append(options["timeout"])
                raise httpx.ReadTimeout("no answer", request=request)
            return client(transport=httpx.MockTransport(wait), **options)
        with patch.object(acknowledge.time, "monotonic", return_value=1000.0), \
                patch.object(acknowledge.httpx, "Client", side_effect=silent), \
                patch.object(acknowledge, "run_forge", side_effect=subprocess.TimeoutExpired("change", 2)), \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.finished(self.gh, 3, 81, "failed", 1002.0)  # Two seconds are left of the cycle's time.
        self.assertEqual((waits, len(logged.output)), ([1.5], 2))  # Half a second short of what was left.
        # Counted, each for itself: a forge that never answers in time cannot keep them due for ever.
        owed = ack.jobs.owed(job)
        self.assertEqual([owed[name] for name in ("cleared", "cleared_tries", "notice_sent", "notice_sent_tries")], [0, 1, 0, 1])
        self.assertEqual(ack.jobs.unfinished_acknowledgements(acknowledge.time.time()), [])  # Neither is due at once.

    def test_removal_refused_for_good_is_not_owed_any_longer_and_says_what_may_be_left(self):
        cases = [(self.gh, {("DELETE", GITHUB + "/101"): 403}, ["HTTP 403"]), (self.gh, {("DELETE", GITHUB + "/101"): 301}, ["HTTP 301"]),
                 (self.gh, {("DELETE", GITHUB + "/101"): 404}, []), (self.gl, {("GET", GITLAB): 404}, []),
                 # The account read is refused, so the removal and the thumbs-up each say so once.
                 (self.gl, {("GET", "https://gitlab.com/api/v4/user"): 403}, ["HTTP 403", "HTTP 403"])]
        for project, refuse, lines in cases:
            with self.subTest(refuse=refuse):
                self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
                self.calls.clear()
                self.eyes[:] = self.eyes[:2]
                self.ids = iter(range(101, 100000))  # So that the first reaction is the one refused.
                ack = self.ack()
                job = project.key, 3, 81
                ack.queued(project, 3, 81)
                while started := ack.jobs.next():
                    ack.jobs.finish(started, "reviewed")
                self.refuse = refuse
                with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
                    logging.getLogger("cursor_pr.acknowledge").warning("end of what was logged")
                    ack.finished(project, 3, 81, "reviewed")
                self.assertEqual([line.split(": ", 1)[1] for line in logged.output[1:]], lines)
                if lines:  # Two lines when the thumbs-up was refused too: the second says it is that.
                    self.assertEqual("thumbs-up" in logged.output[-1], len(lines) == 2)
                self.assertIsNone(ack.jobs.acknowledgement(job))
                self.refuse = {}

    def test_marker_is_left_alone_while_only_the_notice_is_owed(self):
        ack = self.ack()
        ack.queued(self.gh, 3, 81)
        with patch.object(acknowledge, "notify", side_effect=ReviewError("change is no longer open")), \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING"):
            ack.finished(self.gh, 3, 81, "failed")  # The marker goes; the notice fails.
            self.assertEqual(self.sent(), [("POST", GITHUB), ("POST", GITHUB), ("DELETE", GITHUB + "/101")])
            self.assertEqual([row["content"] for row in self.eyes if row["user"]["id"] == ME], ["heart"])
            self.assertEqual(ack.jobs.acknowledgement((self.gh.key, 3, 81)), (0, 1))
            ack.finished(self.gh, 3, 81, "failed")  # Only the notice is tried again: no reaction is asked for.
        self.assertEqual(len(self.sent()), 3)
        self.assertEqual([row["id"] for row in self.eyes if row["content"] != "+1"], [11, 13])

    def test_gitlab_award_is_removed_by_a_waiting_request_that_had_no_record(self):
        jobs = Jobs(self.state)
        jobs.enqueue(self.gl.key, 3, 80)  # Queued by a version that kept no acknowledgements.
        jobs.enqueue(self.gl.key, 3, 81, acknowledge=True)
        ack = Acknowledgement(jobs, self.state)
        ack.queued(self.gl, 3, 81)
        mine = lambda: [row for row in self.awards if row["user"]["id"] == ME and row["name"] == "hourglass"]
        self.assertEqual(len(mine()), 1)
        for comment in (81, 80):  # The newer request finishes first, as when the older one was resumed.
            with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
                db.execute("UPDATE requests SET status='reviewed' WHERE comment=?", (comment,))
            ack.finished(self.gl, 3, comment, "reviewed")
            self.assertEqual(len(mine()), 1 if comment == 81 else 0)
        self.assertEqual(jobs.unfinished_acknowledgements(), [])

    def test_a_forge_that_does_not_answer_holds_the_queue_back_only_so_long(self):
        jobs = Jobs(self.state)
        for comment in range(81, 121):
            jobs.enqueue(self.gh.key, 3, comment, acknowledge=True)
        clock, waits = [1000.0], []
        with httpx.Client() as made:  # setUp replaced the name; this is the class behind it.
            client = type(made)

        def silent(**options):
            def wait(request):
                waits.append(options["timeout"])
                clock[0] += options["timeout"]  # The forge lets every request run into its timeout.
                raise httpx.ReadTimeout("no answer", request=request)
            return client(transport=httpx.MockTransport(wait), **options)
        ack = Acknowledgement(jobs, self.state)
        with patch.object(acknowledge.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(acknowledge.httpx, "Client", side_effect=silent), \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING"):
            ack.mark({self.gh.key: self.gh})
            # Each request stops half a second before its time is over; with under a second left none starts.
            self.assertEqual((waits, clock[0] - 1000), ([14.5, 5.0], 19.5))  # Within the pass's budget of 20.
            # A request the pass did not get to, or got no answer for, has a short try when its review starts.
            del waits[:]
            ack.starting(self.gh, 3, 83)
            self.assertEqual(waits, [4.5])
            # Its removal and its notice right after the review share one limit as well.
            del waits[:]
            before = clock[0]
            jobs.next()
            jobs.finish((self.gh.key, 3, 81), "failed")
            helper = []

            def slow(verb, project, *, numbers=(), timeout=45):
                helper.append((verb, timeout))
                clock[0] += timeout
                raise subprocess.TimeoutExpired(verb, timeout)
            with patch.object(acknowledge, "run_forge", side_effect=slow), \
                    patch.object(acknowledge, "post_comment", side_effect=lambda *args: helper.append("comment")):
                ack.finished(self.gh, 3, 81, "failed")
            # The read of the change takes all of the time; no comment is started, and no removal.
            self.assertEqual((waits, helper, clock[0] - before), ([], [("change", 20)], 20))
            self.assertEqual(jobs.acknowledgement((self.gh.key, 3, 81)), (0, 0))  # Both still owed, for a later cycle.
            # And so does the pass over what earlier requests still owe.
            for comment in (82, 83, 84):
                jobs.next()
                jobs.finish((self.gh.key, 3, comment), "reviewed")
            del waits[:]
            before = clock[0]
            clock[0] += 0  # Rows are due at once: none was tried yet, except the first, which waits a minute.
            ack.settle({self.gh.key: self.gh})
            self.assertEqual((waits, clock[0] - before), ([14.5, 5.0], 19.5))

    def test_cycle_marks_before_the_reviews_and_again_at_a_review_the_pass_missed(self):
        jobs = Jobs(self.state)
        for comment in (81, 82):
            jobs.enqueue(self.gh.key, 3, comment, acknowledge=True)  # Queued by a poller that stopped before marking.
        ack = Acknowledgement(Jobs(self.state), self.state)
        other = GITHUB.replace("/81/", "/82/")
        seen = []

        def review(project, number, state):
            seen.append([url for method, url in self.sent() if method == "POST"])
            return "reviewed"
        with patch("cursor_pr.poll.poll_project"):
            cycle({self.gh.key: self.gh}, self.state, ack.jobs, {self.gh.key: None}, review, ack=ack)
        self.assertEqual(seen[0], [GITHUB, other])  # Both were marked before the first review started,
        self.assertEqual(seen[1], [GITHUB, other, GITHUB, GITHUB])  # and not a second time when their own did;
        # the fourth is the thumbs-up on the first request's comment, once its review had finished.

        self.assertEqual([method for method, _ in self.sent()].count("DELETE"), 2)
        for comment in (83, 84):
            jobs.enqueue(self.gh.key, 3, comment, acknowledge=True)
        self.calls.clear()
        del seen[:]
        with patch.object(ack, "mark"), patch("cursor_pr.poll.poll_project"):  # The pass ran out of time.
            cycle({self.gh.key: self.gh}, self.state, ack.jobs, {self.gh.key: None}, review, ack=ack)
        self.assertEqual(seen[0], [GITHUB.replace("/81/", "/83/")])  # Each review still ran with its request marked.
        self.assertEqual(seen[1][-1], GITHUB.replace("/81/", "/84/"))
        self.assertEqual([row["content"] for row in self.eyes if row["user"]["id"] == ME and row["content"] == "+1"],
                         ["+1"] * 4)
        self.assertEqual([row["id"] for row in self.eyes if row["content"] != "+1"], [11, 13])

    def test_requests_waiting_since_before_the_upgrade_are_marked_and_told_when_they_fail(self):
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
            db.execute("""CREATE TABLE requests (project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, head TEXT NOT NULL DEFAULT '', prepared TEXT,
                PRIMARY KEY(project, number, comment))""")
            db.executemany("INSERT INTO requests (project, number, comment, status) VALUES (?,?,?,?)",
                           [(self.gh.key, 3, 81, "queued"), (self.gh.key, 3, 80, "reviewed")])
        jobs = Jobs(self.state)
        self.assertEqual(jobs.acknowledgement((self.gh.key, 3, 81)), (0, 0))
        self.assertIsNone(jobs.acknowledgement((self.gh.key, 3, 80)))
        self.assertEqual(jobs.waiting_acknowledgements(), [(self.gh.key, 3, 81)])
        jobs.enqueue(self.gh.key, 3, 82)
        self.assertIsNone(Jobs(self.state).acknowledgement((self.gh.key, 3, 82)))  # Only at the upgrade.
        jobs.next()
        jobs.finish((self.gh.key, 3, 81), "failed")
        with patch.object(acknowledge, "notify") as notify, patch.object(acknowledge, "remove"):
            Acknowledgement(jobs, self.state).finished(self.gh, 3, 81, "failed")
        self.assertEqual(notify.call_args.args[:4], (self.gh, 3, 81, self.state))

    def test_table_of_a_version_that_kept_marker_ids_goes_on_working(self):
        Jobs(self.state)
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
            db.execute("DROP TABLE acknowledgements")
            db.execute("""CREATE TABLE acknowledgements (project TEXT NOT NULL, number INTEGER NOT NULL,
                comment INTEGER NOT NULL, marker_id INTEGER, notice_sent INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(project, number, comment))""")
        ack = self.ack()
        ack.queued(self.gh, 3, 81)
        ack.finished(self.gh, 3, 81, "reviewed")
        self.assertEqual([row["id"] for row in self.eyes if row["content"] != "+1"], [11, 13])
        self.assertIsNone(ack.jobs.acknowledgement((self.gh.key, 3, 81)))

    def test_gitlab_marker_lookup_stops_on_the_matching_award(self):
        ack = self.ack()
        self.awards.extend([dict(id=201, name="hourglass", user=dict(id=ME))] +
                           [dict(id=i, name="hourglass", user=dict(id=OTHER)) for i in range(202, 299)])
        while job := ack.jobs.next():
            ack.jobs.finish(job, "reviewed")
        ack.finished(self.gl, 3, 81, "reviewed")
        self.assertEqual(self.sent(), [("GET", "https://gitlab.com/api/v4/user"),
                                       ("GET", GITLAB + "?per_page=100&page=1"), ("DELETE", GITLAB + "/201"),
                                       ("GET", "https://gitlab.com/api/v4/user"),
                                       ("GET", NOTE + "?per_page=100&page=1"), ("POST", NOTE + "?name=thumbsup")])

    def test_failures_are_logged_without_the_url_or_token_and_never_raised(self):
        def finished(project, number, comment):
            ack = self.ack()
            while job := ack.jobs.next():
                ack.jobs.finish(job, "reviewed")
            # The reviewer's own marker is there to be removed, beside everyone else's.
            self.eyes[:] = [dict(id=11, user=dict(id=OTHER), content="eyes"),
                            dict(id=12, user=dict(id=ME), content="eyes"), dict(id=13, user=dict(id=ME), content="heart")]
            self.awards[:] = [dict(id=21, name="hourglass", user=dict(id=OTHER)),
                              dict(id=22, name="hourglass", user=dict(id=ME)), dict(id=23, name="fire", user=dict(id=ME))]
            ack.finished(project, number, comment, "reviewed")
        ack = self.ack()
        cases = [({("POST", GITHUB): 403}, (self.gh, 3, 81), ack.queued, ["Could not mark acme/github#3 comment 81: HTTP 403"]),
                 ({("GET", GITLAB): 403}, (self.gl, 3, 81), ack.queued, ["Could not mark acme/gitlab#3 comment 81: HTTP 403"]),
                 ({("POST", GITLAB): 404}, (self.gl, 3, 81), ack.queued, ["Could not mark acme/gitlab#3 comment 81: HTTP 404"]),
                 ({("DELETE", GITHUB + "/12"): 401}, (self.gh, 3, 81), finished, [CLEAR + " 401"]),
                 ({("GET", "https://gitlab.com/api/v4/user"): 502}, (self.gl, 3, 81), finished,
                  ["Could not clear the queued marker on acme/gitlab#3 comment 81: HTTP 502"])]  # The thumbs-up waits.
        for refuse, (project, number, comment), call, lines in cases:
            with self.subTest(line=lines):
                self.refuse = refuse
                self.calls.clear()
                with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
                    call(project, number, comment)
                self.assertEqual(logged.output, ["WARNING:cursor_pr.acknowledge:" + line for line in lines])
                for secret in ("https://", "fixture", "details the log must not quote"):
                    self.assertNotIn(secret, logged.output[0])
        self.refuse = {("DELETE", GITHUB + "/12"): 500}
        with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            finished(self.gh, 3, 81)
        self.assertEqual(logged.output, ["WARNING:cursor_pr.acknowledge:" + CLEAR + " 500"])
        self.refuse = {("DELETE", GITLAB + "/22"): 404}
        with self.assertNoLogs("cursor_pr.acknowledge", level="WARNING"):
            finished(self.gl, 3, 81)  # Already gone.
        self.refuse = {}
        for problem, line in [(ReviewError("desktoken --no-rotate exited 5"), "desktoken --no-rotate exited 5"),
                              (httpx.ConnectError("secret path"), "ConnectError"),
                              (OSError("secret path"), "OSError")]:
            with self.subTest(line=line), patch.object(acknowledge, "reviewer_token", side_effect=problem), \
                 self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
                ack.queued(self.gh, 3, 81)
            self.assertEqual(logged.output, [f"WARNING:cursor_pr.acknowledge:Could not mark acme/github#3 comment 81: {line}"])
        with patch.dict(os.environ, {"GITLAB_API_BASE": "https://elsewhere.example/api/v4"}), \
             patch.object(acknowledge, "reviewer_token") as lookup, \
             self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack.queued(self.gl, 3, 81)
        lookup.assert_not_called()
        self.assertIn("GITLAB_API_BASE must match", logged.output[0])
        self.calls.clear()
        for number, comment in ((3, "81"), (0, 81), (3, True)):
            with self.assertLogs("cursor_pr.acknowledge", level="WARNING"):
                ack.queued(self.gh, number, comment)  # Only real IDs become part of a URL.
        self.assertEqual(self.calls, [])


class NoticeTests(Offline):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.gh, self.gl = [
            project_from(dict(provider=p, url=f"https://{p}.com/acme/{p}", requester_ids=[7],
                              checkout=tmp.name)) for p in ("github", "gitlab")]
        self.projects = {p.key: p for p in (self.gh, self.gl)}
        for name in ("reviewer_token", "run_forge", "post_comment", "add", "remove", "thank"):
            self.start(patch.object(acknowledge, name, side_effect=AssertionError(name + " ran in a test")))

    def status(self, project, number, comment):
        with sqlite3.connect(self.state / "requests.sqlite3") as db:
            return db.execute("SELECT status FROM requests WHERE project=? AND number=? AND comment=?",
                              (project, number, comment)).fetchone()[0]

    def test_failed_plain_review_notice_does_not_rename_the_request_after_its_frozen_depth(self):
        # A plain /review on a project whose default is regular is queued as regular: the notice must
        # not call the requester's /review a /review-regular, and names the explicit command only to retry.
        jobs = Jobs(self.state)
        jobs.enqueue(self.gh.key, 3, 81, tier="regular", acknowledge=True)
        ack = Acknowledgement(jobs, self.state)
        with patch.object(acknowledge, "run_forge", return_value=dict(headSha="a" * 40)), \
                patch.object(acknowledge, "post_comment") as post, patch.object(acknowledge, "remove"):
            ack.finished(self.gh, 3, 81, "failed")
        body = post.call_args.args[3]
        self.assertTrue(body.startswith("The request " + self.gh.change_url(3) + "#issuecomment-81 "), body)
        self.assertEqual(body.count("`/review-regular`"), 1)
        self.assertIn("Post `/review-regular` to retry it.", body)
        # Nor a /help request, which is no review, a review request.
        jobs.enqueue(self.gh.key, 3, 82, tier="help", acknowledge=True)
        with patch.object(acknowledge, "run_forge", return_value=dict(headSha="a" * 40)), \
                patch.object(acknowledge, "post_comment") as post, patch.object(acknowledge, "remove"):
            ack.finished(self.gh, 3, 82, "failed")
        body = post.call_args.args[3]
        self.assertNotIn("review", body.replace(self.gh.change_url(3), ""), body)
        self.assertIn("Post `/help` to retry it.", body)

    def test_failed_review_posts_one_fixed_comment_on_the_current_head_and_nothing_else(self):
        jobs = Jobs(self.state)
        for project in (self.gh, self.gl):
            jobs.enqueue(project.key, 3, 81, acknowledge=True)
        ack = Acknowledgement(jobs, self.state)
        head = "a" * 40
        with patch.object(acknowledge, "run_forge", return_value=dict(headSha=head)) as read, \
                patch.object(acknowledge, "post_comment") as post, patch.object(acknowledge, "remove"), \
                patch.object(acknowledge, "thank"):  # Every other status here was answered, and is thanked.
            ack.finished(self.gh, 3, 81, "failed")
            jobs.enqueue(self.gh.key, 3, 82, acknowledge=True)
            for status in ("reviewed", "partial", "empty", "over-budget", "model-unavailable"):
                ack.finished(self.gh, 3, 82, status)
            self.assertEqual(read.call_count, 1)
            self.assertLessEqual(read.call_args.kwargs.pop("timeout"), 45)
            read.assert_called_once_with("change", self.gh, numbers=[3])
            request = self.gh.change_url(3) + "#issuecomment-81"
            post.assert_called_once_with(self.gh, 3, head, NOTICE.format(command="/review-regular", request=request),
                                         self.state, dedupe_body="failure notice " + request,
                                         legacy_dedupe_body=acknowledge.LEGACY_NOTICE.format(command="/review", request=request))
            post.side_effect = ReviewError("pr-agent-forge comment exited 1: change is no longer open")
            with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
                ack.finished(self.gl, 3, 81, "failed")
            self.assertEqual(post.call_args.args[:3], (self.gl, 3, head))
            self.assertEqual(logged.output, ["WARNING:cursor_pr.acknowledge:Could not report the failed review on "
                                             "acme/gitlab#3: pr-agent-forge comment exited 1: change is no longer open"])
            post.reset_mock()
            read.return_value = dict(headSha="not a head")
            jobs.enqueue(self.gh.key, 3, 83, acknowledge=True)
            with self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
                ack.finished(self.gh, 3, 83, "failed")
            post.assert_not_called()
            self.assertIn("Forge did not identify the change head", logged.output[0])

    def test_notice_goes_first_and_a_removal_it_leaves_no_time_for_is_not_a_try(self):
        jobs = Jobs(self.state)
        jobs.enqueue(self.gl.key, 3, 81, acknowledge=True)
        ack = Acknowledgement(jobs, self.state)
        job = self.gl.key, 3, 81
        jobs.next()
        jobs.finish(job, "failed")
        clock, order = [1000.0], []

        def read(verb, project, *, numbers=(), timeout=45):
            order.append(("change", timeout))
            clock[0] += 4
            return dict(headSha="a" * 40)

        def post(*args, **kwargs):
            order.append("comment")
            clock[0] += 30  # The helper is slow, and is not cut short.

        def remove(project, number, comment, deadline, said):
            order.append("remove")
            if deadline <= clock[0]:
                raise acknowledge.OutOfTime()
        with patch.object(acknowledge.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(acknowledge, "remove", side_effect=remove), \
                patch.object(acknowledge, "run_forge", side_effect=read), \
                patch.object(acknowledge, "post_comment", side_effect=post), \
                self.assertNoLogs("cursor_pr.acknowledge", level="WARNING"):
            ack.finished(self.gl, 3, 81, "failed", 1010.0)
        self.assertEqual(order, [("change", 10.0), "comment", "remove"])
        owed = jobs.owed(job)
        self.assertEqual([owed[name] for name in ("cleared", "cleared_tries", "notice_sent", "notice_sent_tries")], [0, 0, 1, 0])
        self.assertEqual(jobs.unfinished_acknowledgements(acknowledge.time.time()), [(*job, "failed")])  # Due at once.

    def test_record_with_nothing_left_owed_goes_with_the_write_that_settled_it(self):
        jobs = Jobs(self.state)
        for comment, status in ((81, "reviewed"), (82, "failed")):
            job = self.gh.key, 3, comment
            jobs.enqueue(*job, acknowledge=True)
            jobs.next()
            jobs.finish(job, status)
        jobs.record_acknowledgement((self.gh.key, 3, 81), "cleared")
        self.assertEqual(jobs.owed((self.gh.key, 3, 81))["thanked"], 0)  # A completed request still owes its thumbs-up.
        jobs.record_acknowledgement((self.gh.key, 3, 81), "thanked")
        self.assertIsNone(jobs.owed((self.gh.key, 3, 81)))  # No second write a stopping poller could miss.
        jobs.record_acknowledgement((self.gh.key, 3, 82), "cleared")
        self.assertEqual(jobs.owed((self.gh.key, 3, 82))["notice_sent"], 0)  # The notice is still owed.
        jobs.record_acknowledgement((self.gh.key, 3, 82), "notice_sent")
        self.assertIsNone(jobs.owed((self.gh.key, 3, 82)))

    def test_failure_notice_is_recorded_by_its_request_so_a_changed_text_is_not_posted_again(self):
        head, sent = "b" * 40, []

        def helper(args, *, data=None, env=None, timeout=45, cwd=None):
            sent.append((args, json.loads(data)))
            return json.dumps(dict(headSha=head) if args[1] == "change" else None).encode()
        request = self.gh.change_url(3) + "#issuecomment-81"
        with patch.object(acknowledge, "run_forge", side_effect=source.run_forge), \
                patch.object(acknowledge, "post_comment", side_effect=source.post_comment), \
                patch.object(source, "reviewer_token", return_value="fixture"), \
                patch.object(source, "run", side_effect=helper):
            # The version before this one posted its own text and recorded it, then stopped before
            # the queue recorded the notice as sent.
            source.post_comment(self.gh, 3, head, acknowledge.LEGACY_NOTICE.format(command="/review", request=request),
                                self.state)
            acknowledge.notify(self.gh, 3, 81, self.state, None, "/review-regular", acknowledge.legacy_command("regular"))
            # A later template for the same request at the same head.
            with patch.object(acknowledge, "NOTICE", "Changed: {request} `{command}`\n"):
                acknowledge.notify(self.gh, 3, 81, self.state, None, "/review-regular", acknowledge.legacy_command("regular"))
            acknowledge.notify(self.gh, 3, 82, self.state, None, "/review-regular", acknowledge.legacy_command("regular"))
            with patch.object(acknowledge, "NOTICE", "Changed: {request} `{command}`\n"):
                acknowledge.notify(self.gh, 3, 82, self.state, None, "/review-regular", acknowledge.legacy_command("regular"))
        posted = [request["Publication"]["AlreadyPosted"] for args, request in sent if args[1] == "comment"]
        self.assertEqual(posted, [False, True, True, False, True])

    def test_failure_notice_goes_to_the_forge_helper_as_a_head_bound_comment(self):
        # The real path below the notice, with only the helper process and the credential replaced.
        head, sent = "b" * 40, []

        def helper(args, *, data=None, env=None, timeout=45, cwd=None):
            sent.append((args, json.loads(data)))
            return json.dumps(dict(headSha=head) if args[1] == "change" else None).encode()
        with patch.object(acknowledge, "run_forge", side_effect=source.run_forge), \
                patch.object(acknowledge, "post_comment", side_effect=source.post_comment), \
                patch.object(source, "reviewer_token", return_value="fixture"), \
                patch.object(source, "run", side_effect=helper):
            acknowledge.notify(self.gh, 3, 81, self.state)
            acknowledge.notify(self.gh, 3, 81, self.state)  # Once per head: the second is not posted again.
            acknowledge.notify(self.gh, 3, 82, self.state)  # Another request that failed at this head has its own.
        self.assertEqual([(args, request["Numbers"]) for args, request in sent[::2]],
                         [(["pr-agent-forge", "change"], [3])] * 3)
        self.assertEqual([args for args, _ in sent[1::2]], [["pr-agent-forge", "comment"]] * 3)
        comments = [request["Publication"] for _, request in sent[1::2]]
        self.assertEqual([(c["Number"], c["Head"], c["Body"], c["AlreadyPosted"]) for c in comments],
                         [(3, head, NOTICE.format(command="/review", request=self.gh.change_url(3) + f"#issuecomment-{comment}"), posted)
                          for comment, posted in ((81, False), (81, True), (82, False))])
        self.assertIn("#note_81", NOTICE.format(command="/review", request=self.gl.change_url(3) + acknowledge.NOTE["gitlab"] + "81"))

    def test_cycle_marks_each_new_request_once_and_reports_only_a_failed_review(self):
        jobs = Jobs(self.state)
        since = {key: datetime(2026, 11, 15, tzinfo=timezone.utc) for key in self.projects}
        ack, threads, outcomes, public, results = Mock(jobs=jobs, marked=set()), {p.slug: [] for p in self.projects.values()}, [], [True], []
        ack.mark.side_effect = lambda projects: Acknowledgement.mark(ack, projects)  # The real choice of what to mark.
        def forge(verb, project, *, numbers=(), timeout=45):
            if verb == "open":
                return dict(numbers=[3], capped=False)
            self.assertEqual((verb, numbers), ("comments", (3,)))
            return dict(partial=[], items=[dict(number=3, comments=threads[project.slug])])
        request = dict(authorId=7, databaseId=81, authorType="User", body="/review",
                       createdAt="2026-11-15T11:11:00Z", updatedAt="2026-11-15T11:11:00Z",
                       url=self.gh.change_url(3) + "#issuecomment-81")
        def review(project, number, state):
            outcomes.append((project.slug, number))
            return results.pop(0)
        with patch("cursor_pr.discovery.run_forge", side_effect=forge), \
             patch("cursor_pr.discovery.public_gitlab_request", side_effect=lambda *args: public[0]):
            for slug in threads:
                threads[slug].append(request | dict(body="ordinary comment"))
            cycle(self.projects, self.state, jobs, since, review, ack)
            ack.queued.assert_not_called()
            public[0] = False
            threads[self.gl.slug].append(request)
            cycle(self.projects, self.state, jobs, since, review, ack)  # An internal note is never marked.
            ack.queued.assert_not_called()
            self.assertEqual(self.status(self.gl.key, 3, 81), "ignored")
            public[0] = True
            threads[self.gl.slug].append(request | dict(databaseId=82))
            threads[self.gh.slug].append(request | dict(databaseId=83, url=self.gh.change_url(3) + "#issuecomment-83"))
            results[:] = ["reviewed", "failed"]
            cycle(self.projects, self.state, jobs, since, review, ack)
            self.assertEqual([call.args[:3] for call in ack.queued.call_args_list],
                             [(self.gh, 3, 83), (self.gl, 3, 82)])
            self.assertEqual(outcomes, [("acme/github", 3), ("acme/gitlab", 3)])
            self.assertEqual([call.args for call in ack.finished.call_args_list],
                             [(self.gh, 3, 83, "reviewed"), (self.gl, 3, 82, "failed")])
            cycle(self.projects, self.state, jobs, since, review, ack)  # Already recorded: no second marker.
            self.assertEqual((ack.queued.call_count, ack.finished.call_count), (2, 2))

    def test_cycle_reports_how_the_row_says_the_review_ended(self):
        # The review child settles its own row, then its report is lost: it posted, so no notice.
        jobs, ack = Jobs(self.state), Mock()
        jobs.enqueue(self.gh.key, 3, 81)

        def review(project, number, state):
            with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
                db.execute("UPDATE requests SET status='reviewed' WHERE status='started'")
            return "failed"
        with patch("cursor_pr.poll.poll_project"):
            cycle(self.projects, self.state, jobs, dict.fromkeys(self.projects), review, ack)
        ack.finished.assert_called_once_with(self.gh, 3, 81, "reviewed")

    def test_restart_cleans_up_terminal_requests_without_rerunning_the_review(self):
        jobs = Jobs(self.state)
        for comment, status in ((81, "reviewed"), (82, "failed")):
            job = (self.gh.key, 3, comment)
            jobs.enqueue(*job, acknowledge=True)
            self.assertEqual(jobs.next(), job)
            jobs.finish(job, status)

        jobs = Jobs(self.state)
        self.assertIsNone(jobs.next())
        ack = Acknowledgement(jobs, self.state)
        with patch.object(acknowledge, "remove") as remove, patch.object(acknowledge, "notify") as notify, \
                patch.object(acknowledge, "thank") as thank:
            ack.settle(self.projects)
        self.assertEqual([call.args[:3] for call in remove.call_args_list], [(self.gh, 3, 82), (self.gh, 3, 81)])
        self.assertEqual([call.args[:3] for call in thank.call_args_list], [(self.gh, 3, 81)])  # Not the failed one.
        self.assertEqual([call.args[:4] for call in notify.call_args_list], [(self.gh, 3, 82, self.state)])
        self.assertEqual(jobs.unfinished_acknowledgements(), [])

    def test_running_poller_tries_again_with_growing_pauses_and_gives_up(self):
        jobs = Jobs(self.state)
        job = (self.gh.key, 3, 81)
        jobs.enqueue(*job, acknowledge=True)
        jobs.next()
        now = [1_800_000_000.0]
        tried = []
        self.start(patch.object(acknowledge.time, "time", side_effect=lambda: now[0]))

        def down(*args):
            tried.append(now[0] - 1_800_000_000)
            raise httpx.ConnectError("down")
        with patch.object(acknowledge, "remove", side_effect=down), patch("cursor_pr.poll.poll_project"), \
                patch.object(acknowledge, "thank"), self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            ack = Acknowledgement(jobs, self.state)
            projects, since = {self.gh.key: self.gh}, {self.gh.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
            jobs.finish(job, "reviewed")
            ack.finished(self.gh, 3, 81, "reviewed")  # The review ends; the removal fails.
            for _ in range(600):  # Ten hours of cycles in a poller that never restarts.
                now[0] += 60
                cycle(projects, self.state, jobs, since, ack=ack)
        self.assertEqual(tried[:8], [0, 60, 180, 420, 900, 1860, 3780, 7380])  # 1, 2, 4, 8, 16, 32 and then 60 minutes.
        self.assertEqual(len(tried), acknowledge.TRIES)
        self.assertIn("Gave up on the removal of the queued marker of acme/github#3 comment 81 after 12 tries", logged.output[-1])
        self.assertIsNone(jobs.acknowledgement(job))

    def hours(self, jobs, ack, now, cycles=600):
        projects, since = {self.gh.key: self.gh}, {self.gh.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}
        with patch("cursor_pr.poll.poll_project"):
            for _ in range(cycles):
                now[0] += 60
                cycle(projects, self.state, jobs, since, ack=ack)

    def test_a_removal_that_is_given_up_does_not_hold_the_thumbs_up_back(self):
        jobs = Jobs(self.state)
        job = (self.gh.key, 3, 81)
        jobs.enqueue(*job, acknowledge=True)
        jobs.next()
        jobs.finish(job, "reviewed")
        now = [1_800_000_000.0]
        self.start(patch.object(acknowledge.time, "time", side_effect=lambda: now[0]))
        ack = Acknowledgement(jobs, self.state)
        # The removal never gets through. The request was answered all the same.
        with patch.object(acknowledge, "remove", side_effect=httpx.ConnectError("down")) as remove, \
                patch.object(acknowledge, "thank") as thanks, \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            self.hours(jobs, ack, now)
        self.assertEqual(remove.call_count, acknowledge.TRIES)
        self.assertIn("Gave up on the removal of the queued marker", logged.output[-1])
        thanks.assert_called_once_with(self.gh, 3, 81, unittest.mock.ANY)  # Beside the marker that stayed.
        self.assertIsNone(jobs.owed(job))

    def test_a_thumbs_up_the_forge_never_takes_is_given_up_and_the_record_goes(self):
        jobs = Jobs(self.state)
        job = (self.gh.key, 3, 81)
        jobs.enqueue(*job, acknowledge=True)
        jobs.next()
        jobs.finish(job, "reviewed")
        now = [1_800_000_000.0]
        self.start(patch.object(acknowledge.time, "time", side_effect=lambda: now[0]))
        ack = Acknowledgement(jobs, self.state)
        with patch.object(acknowledge, "remove"), patch.object(acknowledge, "thank", side_effect=httpx.ConnectError("down")) as thanks, \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            self.hours(jobs, ack, now)
        self.assertEqual(thanks.call_count, acknowledge.TRIES)
        self.assertIn("Gave up on the thumbs-up of acme/github#3 comment 81 after 12 tries", logged.output[-1])
        self.assertEqual((jobs.owed(job), jobs.unfinished_acknowledgements()), (None, []))

    def test_removal_given_up_leaves_a_notice_that_was_never_tried_still_owed(self):
        jobs = Jobs(self.state)
        job = (self.gh.key, 3, 81)
        jobs.enqueue(*job, acknowledge=True)
        jobs.next()
        jobs.finish(job, "failed")
        now = [1_800_000_000.0]
        self.start(patch.object(acknowledge.time, "time", side_effect=lambda: now[0]))
        ack = Acknowledgement(jobs, self.state)
        # The removal fails every time and leaves the notice no time to start in.
        with patch.object(acknowledge, "remove", side_effect=httpx.ConnectError("down")) as remove, \
                patch.object(acknowledge, "notify", side_effect=acknowledge.OutOfTime()), \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            self.hours(jobs, ack, now)
        self.assertEqual(remove.call_count, acknowledge.TRIES)
        self.assertIn("Gave up on the removal of the queued marker", logged.output[-1])
        owed = jobs.owed(job)
        self.assertEqual([owed[name] for name in ("cleared", "notice_sent", "notice_sent_tries")], [1, 0, 0])
        with patch.object(acknowledge, "notify") as notify:
            self.hours(jobs, ack, now, 1)
        notify.assert_called_once()
        self.assertIsNone(jobs.owed(job))

    def test_notice_whose_change_read_never_answers_is_given_up_and_the_removal_is_not_repeated(self):
        jobs = Jobs(self.state)
        job = (self.gh.key, 3, 81)
        jobs.enqueue(*job, acknowledge=True)
        jobs.next()
        jobs.finish(job, "failed")
        now = [1_800_000_000.0]
        self.start(patch.object(acknowledge.time, "time", side_effect=lambda: now[0]))
        ack = Acknowledgement(jobs, self.state)
        with patch.object(acknowledge, "remove") as remove, \
                patch.object(acknowledge, "run_forge", side_effect=subprocess.TimeoutExpired("change", 5)) as read, \
                self.assertLogs("cursor_pr.acknowledge", level="WARNING") as logged:
            self.hours(jobs, ack, now)
        self.assertEqual((remove.call_count, read.call_count), (1, acknowledge.TRIES))
        self.assertIn("Gave up on the failure notice of acme/github#3 comment 81 after 12 tries", logged.output[-1])
        self.assertIsNone(jobs.owed(job))

    def test_restart_tells_the_requester_about_a_review_it_gave_up_on(self):
        jobs = Jobs(self.state)
        jobs.enqueue(self.gh.key, 3, 81)
        jobs.next()
        (self.state / "projects.json").write_text("{}")
        with self.assertLogs("cursor_pr.poll", level="WARNING"):
            Jobs(self.state)
            Jobs(self.state).next()  # Interrupted twice; the next start gives up on it.
        watch = Mock(enabled=False)
        watch.changed.side_effect = [False, True]
        with patch("sys.argv", ["cursor-review-poll", "--state-dir", str(self.state)]), \
             patch("cursor_pr.poll.ConfigurationWatch", return_value=watch), \
             patch("cursor_pr.poll.setup.apply_saved_setup"), \
             patch("cursor_pr.poll.providers.provider", return_value="cursor"), \
             patch("cursor_pr.poll.auth_mode", return_value="api-key"), \
             patch("cursor_pr.poll.setup.max_input_tokens", return_value=6000), \
             patch("cursor_pr.poll.history.interval", return_value=0), \
             patch("cursor_pr.poll.load_config", return_value={self.gh.key: self.gh}), \
             patch("cursor_pr.poll.providers.cursor_account", side_effect=lambda: nullcontext()), \
             patch("cursor_pr.poll.forge_credentials", side_effect=lambda *args: nullcontext()), \
             patch("cursor_pr.poll.poll_project") as polled, patch("cursor_pr.poll.logging.basicConfig"), \
             patch.object(acknowledge, "remove"), patch.object(acknowledge, "notify") as notify, \
             self.assertLogs("cursor_pr.poll", level="WARNING"):
            main()
        self.assertEqual([call.args[:4] for call in notify.call_args_list], [(self.gh, 3, 81, self.state.resolve())])
        self.assertIsNotNone(polled.call_args.args[3])  # The running poller marks too.
        reopened = Jobs(self.state)
        self.assertEqual((reopened.unfinished_acknowledgements(), reopened.pending(self.gh.key, 3)), ([], False))

    def test_restart_gives_up_on_a_review_whose_head_was_not_recorded(self):
        # A queue from a version that kept no head: its running review cannot be repeated safely.
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
            db.execute("""CREATE TABLE requests (project TEXT NOT NULL, number INTEGER NOT NULL,
                comment INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(project, number, comment))""")
            db.execute("INSERT INTO requests VALUES (?, 3, 81, 'started', 1)", (self.gh.key,))
        with self.assertLogs("cursor_pr.poll", level="WARNING"):
            jobs = Jobs(self.state)
        # It owes its requester the notice, like any review that failed.
        self.assertEqual(jobs.acknowledgement((self.gh.key, 3, 81)), (0, 0))
        self.assertEqual(jobs.unfinished_acknowledgements(), [(self.gh.key, 3, 81, "failed")])


if __name__ == "__main__":
    unittest.main()
