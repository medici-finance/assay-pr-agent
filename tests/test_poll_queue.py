import argparse
from contextlib import ExitStack, closing, contextmanager, nullcontext
import errno
import hashlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from cursor_pr import cli, poll, publication, source
from cursor_pr.config import project_from
from cursor_pr.poll import Jobs, cycle, instance_lock, main, run_review, supervised
from cursor_pr.source import Change, ReviewError
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402

HOLDER = """from pathlib import Path
import sys
from cursor_pr.poll import instance_lock
with instance_lock(Path(sys.argv[1]), wait=float(sys.argv[2]) if sys.argv[2:] else 0):
    pass
"""
START = 1_800_000_000.0


class Offline(unittest.TestCase):
    """Nothing here may reach a forge or the forge helper: an unmocked call fails instead of being made."""

    def setUp(self):
        def refuse(*args, **kwargs):
            raise AssertionError("This test tried to use the network or the forge helper")
        for name in ("socket.socket.connect", "cursor_pr.source.run"):
            self.start(patch(name, side_effect=refuse))

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()


def poller(state, *, cycle=None, env=(), base=6000):
    """Run main() through one poll cycle with everything external replaced. Returns the stand-in for cycle."""
    (state / "projects.json").write_text("{}")
    watch = Mock(enabled=False)
    watch.changed.side_effect = [False, True]
    with patch("sys.argv", ["cursor-review-poll", "--state-dir", str(state)]), patch.dict(os.environ, dict(env)), \
         patch("cursor_pr.poll.ConfigurationWatch", return_value=watch), \
         patch("cursor_pr.poll.setup.apply_saved_setup"), \
         patch("cursor_pr.poll.providers.provider", return_value="cursor"), \
         patch("cursor_pr.poll.auth_mode", return_value="api-key"), \
         patch("cursor_pr.poll.setup.max_input_tokens", return_value=base), \
         patch("cursor_pr.poll.history.interval", return_value=0), \
         patch("cursor_pr.poll.load_config", return_value={}), \
         patch("cursor_pr.poll.providers.cursor_account", side_effect=lambda: nullcontext()), \
         patch("cursor_pr.poll.forge_credentials", side_effect=lambda *args: nullcontext()), \
         patch("cursor_pr.poll.logging.basicConfig"), patch("cursor_pr.poll.cycle", side_effect=cycle) as run:
        main()
    return run


def comment(number, body="looks good to me"):
    created = f"2026-06-01T{number // 60:02d}:{number % 60:02d}:00Z"  # Later comments carry a later time.
    return dict(authorId=7, databaseId=number, authorType="User", body=body, createdAt=created, updatedAt=created)


# A process that holds a lock on the file it is given and then waits. Whether it has ended is read
# from the lock, which a process that was killed has released even before anyone has waited for it.
BUSY = """import fcntl, os, sys, time
held = open(sys.argv[1], "w")
fcntl.flock(held, fcntl.LOCK_EX)
open(sys.argv[1] + ".ready", "w").close()
if len(sys.argv) == 2:
    time.sleep(120)
else:
    deadline = time.monotonic() + 120
    while not os.path.exists(sys.argv[2]) and time.monotonic() < deadline:
        time.sleep(0.02)
"""
# A poller that holds the instance lock and is waiting for a review when it is killed.
POLLER = f"""from pathlib import Path
import sys
from cursor_pr import poll
state = Path(sys.argv[1])
with poll.instance_lock(state):
    poll.supervised([sys.executable, "-c", {BUSY!r}, str(state / "review")])
"""


def gone(path, within=15):
    # Whether the process that locked this file has ended, however it ended.
    import fcntl
    deadline = time.monotonic() + within
    while True:
        with open(path, "a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                pass
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)


def started(path, within=15):
    deadline = time.monotonic() + within
    while not Path(str(path) + ".ready").exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"{path} was never started")
        time.sleep(0.02)


def child_of(state, job):
    # The options the poller gives the review child for a request, as the child's parser reads them.
    return argparse.Namespace(queue=state / "requests.sqlite3", request=[job[0], str(job[1]), str(job[2])],
                              own_row=True)


class QueueRestartTests(unittest.TestCase):
    REVIEWED = b'{"state":"reviewed","publication":"posted-or-already-present"}'
    UNRECORDED = "marked failed, the head it started at was not recorded, a new /review-regular retries it"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.gh, self.gl = [
            project_from(dict(provider=p, url=f"https://{p}.com/acme/{p}", requester_ids=[7],
                              checkout=tmp.name)) for p in ("github", "gitlab")]
        self.job = (self.gh.key, 3, 81)

    def sql(self, statement, *parameters):
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
            return db.execute(statement, parameters).fetchall()

    def restart(self):
        # A new poller reports every row it queues again or gives up on.
        with self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
            return Jobs(self.state), [line.split("cursor_pr.poll:", 1)[1] for line in logged.output]

    def run_cycle(self, jobs, head="a" * 40, answered=REVIEWED):
        # One cycle with the review child replaced by one that finds the change at this head and, when
        # it is let through, ends as its report says.
        def child(argv, **kwargs):
            at = argv.index("--request")
            args = argparse.Namespace(queue=Path(argv[argv.index("--queue") + 1]), request=argv[at + 1:at + 4],
                                      own_row=True)
            try:
                cli.claim_head(args, head)
            except ReviewError:
                cli.settle(args, "failed")
                return b""
            cli.settle(args, cli.review_outcome(json.loads(answered)))
            return answered
        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.supervised", side_effect=child) as run:
            cycle({self.gh.key: self.gh}, self.state, jobs, {self.gh.key: None})
            return run.call_args.args[0]

    def test_interrupted_review_is_requeued_once_and_then_runs(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        self.assertEqual(jobs.next(), self.job)  # The poller dies while the review runs.
        jobs, logged = self.restart()
        self.assertEqual(logged, [f"Review of {self.gh.key} #3 comment 81 was interrupted by a restart; queued again"])
        self.assertEqual(self.sql("SELECT number, status, attempts FROM requests"), [(3, "queued", 1)])
        ran = []
        with patch("cursor_pr.poll.poll_project"):
            cycle({self.gh.key: self.gh}, self.state, jobs, {self.gh.key: None},
                  lambda project, number, state: ran.append(number) or "reviewed")
        self.assertEqual(ran, [3])
        self.assertEqual(self.sql("SELECT status, attempts FROM requests"), [("reviewed", 2)])
        self.assertIsNone(Jobs(self.state).next())

    def test_interrupted_review_is_not_requeued_beyond_the_attempt_limit(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        jobs.enqueue(self.gl.key, 4, 82)
        self.assertEqual(jobs.next(), self.job)  # The first attempt dies with the poller.
        self.restart()
        jobs = Jobs(self.state)
        self.assertEqual(jobs.next(), self.job)  # So does the retry.
        jobs, logged = self.restart()
        self.assertEqual(logged, [f"Review of {self.gh.key} #3 comment 81 was interrupted by a restart; "
                                  "marked failed, a new /review-regular retries it"])
        self.assertEqual(self.sql("SELECT number, status, attempts FROM requests ORDER BY rowid"),
                         [(3, "failed", 2), (4, "queued", 0)])
        self.assertEqual(jobs.next(), (self.gl.key, 4, 82))  # A failed row is never requeued.
        jobs.finish((self.gl.key, 4, 82), "failed")
        self.assertIsNone(Jobs(self.state).next())
        self.assertEqual(self.sql("SELECT status FROM requests WHERE number=3"), [("failed",)])

    def test_restart_leaves_queued_and_finished_rows_alone(self):
        jobs = Jobs(self.state)
        for number, status in enumerate(("queued", "ignored", "failed", "reviewed", "partial",
                                         "over-budget", "model-unavailable"), 3):
            jobs.enqueue(self.gh.key, number, 80, status)
        before = self.sql("SELECT * FROM requests")
        with self.assertNoLogs("cursor_pr.poll", level="WARNING"):
            restarted = Jobs(self.state)
            self.assertEqual(self.sql("SELECT * FROM requests"), before)
            self.assertEqual(restarted.next(), (self.gh.key, 3, 80))
            self.assertIsNone(restarted.next())

    def old_queue(self, *rows, attempts=""):
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, db:
            db.execute(f"""CREATE TABLE requests (project TEXT NOT NULL, number INTEGER NOT NULL,
                comment INTEGER NOT NULL, status TEXT NOT NULL, {attempts}PRIMARY KEY(project, number, comment))""")
            db.executemany("INSERT INTO requests (project, number, comment, status) VALUES (?,?,?,?)", rows)

    def test_queue_from_the_old_schema_migrates(self):
        self.old_queue((self.gh.key, 3, 81, "queued"), (self.gl.key, 4, 82, "started"))
        jobs, logged = self.restart()
        self.assertEqual(logged, [f"Review of {self.gl.key} #4 comment 82 was interrupted by a restart; {self.UNRECORDED}"])
        self.assertEqual([row[1] for row in self.sql("PRAGMA table_info(requests)")],
                         ["project", "number", "comment", "status", "attempts", "head", "prepared", "requester",
                          "writer_recheck_deferred", "fallback_head", "fallback_status", "replaced_head"])
        self.assertEqual(self.sql("SELECT number, status, attempts, head, writer_recheck_deferred FROM requests"),
                         [(3, "queued", 0, "", 0), (4, "failed", 0, "", 0)])
        jobs.enqueue(self.gh.key, 5, 83)
        self.assertEqual(jobs.next(), self.job)  # A failed row is never started again.
        jobs, logged = self.restart()  # The poller stopped before this review resolved a head.
        self.assertEqual(logged, [f"Review of {self.gh.key} #3 comment 81 was interrupted by a restart; "
                                  "queued again"])
        self.assertEqual(jobs.next(), self.job)
        jobs.finish(self.job, "reviewed")
        self.assertEqual(jobs.next(), (self.gh.key, 5, 83))
        self.assertIsNone(jobs.next())
        self.assertEqual(self.sql("SELECT number, status, attempts FROM requests ORDER BY rowid"),
                         [(3, "reviewed", 2), (4, "failed", 0), (5, "started", 1)])

    def test_queue_that_counts_starts_but_keeps_no_head_migrates_the_same_way(self):
        self.old_queue((self.gl.key, 4, 82, "started"), attempts="attempts INTEGER NOT NULL DEFAULT 0, ")
        _, logged = self.restart()
        self.assertEqual(logged, [f"Review of {self.gl.key} #4 comment 82 was interrupted by a restart; {self.UNRECORDED}"])
        self.assertEqual(self.sql("SELECT status, head FROM requests"), [("failed", "")])

    def test_migration_that_stops_halfway_leaves_the_old_queue(self):
        self.old_queue((self.gl.key, 4, 82, "started"))

        class Stopped(Exception):
            pass

        real = sqlite3.connect

        class Halfway(sqlite3.Connection):
            def execute(self, statement, *args):
                if statement.startswith("UPDATE requests SET status='failed'"):
                    raise Stopped
                return super().execute(statement, *args)
        # The poller stops after the columns are added and before the running review is given up on.
        with patch("cursor_pr.poll.sqlite3.connect", side_effect=lambda path: real(path, factory=Halfway)), \
                self.assertRaises(Stopped):
            Jobs(self.state)
        self.assertEqual([row[1] for row in self.sql("PRAGMA table_info(requests)")],
                         ["project", "number", "comment", "status"])  # Nothing of it was kept.
        _, logged = self.restart()
        self.assertEqual(logged, [f"Review of {self.gl.key} #4 comment 82 was interrupted by a restart; {self.UNRECORDED}"])

    def test_upgrade_that_stops_before_its_records_are_written_is_done_again(self):
        self.old_queue((self.gl.key, 4, 82, "queued"))

        class Stopped(Exception):
            pass

        real = sqlite3.connect

        class Halfway(sqlite3.Connection):
            def execute(self, statement, *args):
                if statement.startswith("INSERT INTO acknowledgements"):
                    raise Stopped
                return super().execute(statement, *args)
        # The poller stops after the table is created and before the waiting requests get a record.
        with patch("cursor_pr.poll.sqlite3.connect", side_effect=lambda path: real(path, factory=Halfway)), \
                self.assertRaises(Stopped):
            Jobs(self.state)
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='acknowledgements'"), [])
        self.assertEqual(Jobs(self.state).waiting_acknowledgements(), [(self.gl.key, 4, 82)])

    def test_review_child_is_given_the_queue_and_its_request(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        with self.assertNoLogs("cursor_pr.poll", level="WARNING"):
            argv = self.run_cycle(jobs)
        self.assertEqual(argv[argv.index("--queue") + 1], str(self.state / "requests.sqlite3"))
        at = argv.index("--request")
        self.assertEqual(argv[at + 1:at + 4], [self.gh.key, "3", "81"])
        self.assertEqual(self.sql("SELECT status, attempts, head FROM requests"), [("reviewed", 1, "a" * 40)])

    def test_review_started_outside_the_queue_is_given_neither(self):
        with patch("cursor_pr.poll.supervised", return_value=self.REVIEWED) as run:
            self.assertEqual(run_review(self.gh, 3, self.state), "reviewed")
        self.assertNotIn("--queue", run.call_args.args[0])
        self.assertNotIn("--request", run.call_args.args[0])

    def test_repeat_stays_at_the_head_of_its_interrupted_start(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        jobs.next()  # The poller stops while the review runs.
        cli.claim_head(child_of(self.state, self.job), "a" * 40)  # Its review child had got this far.
        jobs, logged = self.restart()
        self.assertEqual(logged, [f"Review of {self.gh.key} #3 comment 81 was interrupted by a restart; queued again"])
        self.assertEqual(self.sql("SELECT status, attempts, head FROM requests"), [("queued", 1, "a" * 40)])
        with self.assertNoLogs("cursor_pr.poll", level="WARNING"):
            self.run_cycle(jobs)
        self.assertEqual(self.sql("SELECT status, attempts, head FROM requests"), [("reviewed", 2, "a" * 40)])

    def test_repeat_at_another_head_is_refused_and_reported(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        jobs.next()
        cli.claim_head(child_of(self.state, self.job), "a" * 40)
        jobs, _ = self.restart()
        with self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
            self.run_cycle(jobs, head="b" * 40)  # The change has moved on: the child refuses.
        self.assertEqual([line.split("cursor_pr.poll:", 1)[1] for line in logged.output],
                         [f"Review of {self.gh.key} #3 comment 81 was not completed by its retry; "
                          "a new /review-regular retries it"])
        self.assertEqual(self.sql("SELECT status, attempts, head FROM requests"), [("failed", 2, "a" * 40)])
        self.assertIsNone(jobs.next())

    def test_each_request_keeps_its_own_head(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        jobs.enqueue(self.gh.key, 3, 82)
        self.run_cycle(jobs, head="f" * 40)  # Both run. Then a push, and the poller stops in a third.
        jobs.enqueue(self.gh.key, 3, 83)
        self.assertEqual(jobs.next(), (self.gh.key, 3, 83))
        jobs, _ = self.restart()
        self.assertEqual(self.sql("SELECT comment, status, head FROM requests ORDER BY rowid"),
                         [(81, "reviewed", "f" * 40), (82, "reviewed", "f" * 40), (83, "queued", "")])
        with self.assertNoLogs("cursor_pr.poll", level="WARNING"):
            self.run_cycle(jobs, head="b" * 40)  # Not held to the head of the requests before it.
        self.assertEqual(self.sql("SELECT status, head FROM requests WHERE comment=83"), [("reviewed", "b" * 40)])

    def outlived(self, starts, outcome):
        # What a restart does with a request whose review finished after its poller stopped.
        (self.state / "requests.sqlite3").unlink(missing_ok=True)
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        jobs.next()
        if starts == 2:  # The first review was cut off with its poller. It is the retry that outlives one.
            with self.assertLogs("cursor_pr.poll", level="WARNING"):
                jobs = Jobs(self.state)
            jobs.next()
        cli.claim_head(child_of(self.state, self.job), "a" * 40)
        cli.settle(child_of(self.state, self.job), outcome)  # The review child's last act.
        with self.assertNoLogs("cursor_pr.poll", level="WARNING"):  # Nothing is left for a restart to settle.
            jobs = Jobs(self.state)
        return self.sql("SELECT status, attempts FROM requests"), jobs.next()

    def test_review_that_outlived_its_poller_is_kept_as_it_ended(self):
        for starts in (1, 2):  # With "failed": the poller is killed while the review publishes, and that fails.
            for outcome in ("reviewed", "partial", "over-budget", "failed"):
                with self.subTest(starts=starts, outcome=outcome):
                    self.assertEqual(self.outlived(starts, outcome), ([(outcome, starts)], None))

    def test_first_outcome_of_a_review_stands(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        jobs.next()
        cli.settle(child_of(self.state, self.job), "reviewed")
        cli.settle(child_of(self.state, self.job), "failed")  # As when the report could not be printed.
        jobs.finish(self.job, "failed")  # As when the poller could not read it.
        self.assertEqual(self.sql("SELECT status FROM requests"), [("reviewed",)])

    def test_review_that_never_settled_is_finished_by_the_poller(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        jobs.next()
        with self.assertNoLogs("cursor_pr.poll", level="WARNING"):  # A first start that failed is not a retry.
            jobs.finish(self.job, "failed")
        self.assertEqual(self.sql("SELECT status FROM requests"), [("failed",)])

    def test_the_live_poller_requeues_pending_writes_once_after_a_worker_timeout(self):
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        head = "a" * 40

        def first_child(*args, **kwargs):
            request = child_of(self.state, self.job)
            cli.claim_head(request, head)
            cli.save_prepared(request, {"head": head, "state": "reviewed"}, 0, True, None)
            self.assertTrue(cli.remember_published_summary(request, head, "reviewed"))
            return None

        with patch.object(poll, "supervised", side_effect=first_child), self.assertLogs("cursor_pr.poll", level="WARNING"):
            self.assertEqual(poll.dispatch_review(self.gh, self.state, jobs, self.job, None, None, allowed=True), "queued")
        self.assertEqual(self.sql("SELECT status, attempts, head, prepared IS NOT NULL FROM requests"),
                         [("queued", 1, head, 1)])
        with patch.object(poll, "supervised", return_value=None), self.assertLogs("cursor_pr.poll", level="WARNING"):
            self.assertEqual(poll.dispatch_review(self.gh, self.state, jobs, self.job, None, None, allowed=True), "reviewed")
        self.assertEqual(self.sql("SELECT status, attempts, head, prepared FROM requests"), [("reviewed", 2, head, None)])

    def test_the_outcome_the_review_child_records_is_the_one_the_poller_keeps(self):
        for report in ({"state": "reviewed", "publication": "posted-or-already-present"}, {"state": "reviewed"},
                       {"state": "model-unavailable", "publication": "posted-or-already-present"},
                       {"state": "partial", "publication": "failed"}):
            with self.subTest(report=report), patch("cursor_pr.poll.supervised") as run:
                run.return_value = json.dumps(report).encode()
                self.assertEqual(run_review(self.gh, 3, self.state), cli.review_outcome(report))


    def test_interrupted_lookup_keeps_the_original_summary_if_replay_encounters_a_new_head(self):
        head = "a" * 40
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        self.assertEqual(jobs.next(), self.job)
        args = cli.parser().parse_args(["--change", f"{self.gh.slug}#3", "--post", "--inline-comments",
                                       "--queue", str(jobs.path), "--request", self.gh.key, "3", "81"])
        args.own_row = True
        cli.claim_head(args, head)
        report = dict(head=head, state="reviewed", provider="cursor", cursor_invocations=0, cursor_usage=None)
        with patch.object(cli, "execute", return_value=(report, 0)), patch.object(cli, "publish"), \
             patch.object(cli.receipt, "build", return_value={}), patch.object(cli.forge_status, "outcome"), \
             patch.object(cli.inline, "outcome", return_value={"inline_publication": "stale"}), \
             patch.object(cli, "open_change", side_effect=cli.Stopped("interrupted")), \
             self.assertRaises(cli.Stopped):
            cli.run_request(args)
        jobs, logged = self.restart()
        self.assertIn("queued again", logged[0])
        self.assertEqual(jobs.next(), self.job)
        with self.assertRaises(ReviewError):
            cli.claim_head(args, "b" * 40)
        cli.settle(args, "failed")
        with self.assertLogs("cursor_pr.poll", level="WARNING"):
            self.assertEqual(jobs.finish(self.job, "failed"), "reviewed")
        self.assertEqual(self.sql("SELECT status, attempts, head FROM requests"), [("reviewed", 2, head)])
        self.assertIsNone(jobs.next())

    def test_a_review_replayed_on_its_saved_head_checkpoints_publication_before_status(self):
        head = "a" * 40
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        self.assertEqual(jobs.next(), self.job)
        cli.claim_head(child_of(self.state, self.job), head)
        jobs, _ = self.restart()
        self.assertEqual(jobs.next(), self.job)
        args = cli.parser().parse_args(["--change", f"{self.gh.slug}#3", "--post", "--expected-head", head,
                                       "--queue", str(jobs.path), "--request", self.gh.key, "3", "81"])
        args.own_row = True
        report = dict(head=head, state="reviewed", provider="cursor", cursor_invocations=0, cursor_usage=None)
        with patch.object(cli, "execute", return_value=(report, 0)), patch.object(cli, "publish"), \
             patch.object(cli.receipt, "build", return_value={}), \
             patch.object(cli.forge_status, "outcome", side_effect=cli.Stopped("interrupted posting status")), \
             self.assertRaises(cli.Stopped):
            cli.run_request(args)
        jobs, _ = self.restart()
        self.assertEqual(self.sql("SELECT status, attempts, head FROM requests"), [("reviewed", 2, head)])
        self.assertIsNone(jobs.next())

    def test_interrupted_replacement_keeps_the_original_publication(self):
        original, replacement = "a" * 40, "b" * 40
        jobs = Jobs(self.state)
        for comment, restart in ((81, True), (82, False)):
            with self.subTest(restart=restart):
                job = (self.gh.key, 3, comment)
                jobs.enqueue(*job)
                self.assertEqual(jobs.next(), job)
                args = child_of(self.state, job)
                cli.claim_head(args, original)
                self.assertFalse(cli.retarget_request(args, original, replacement, summary_posted=True))
                self.assertTrue(cli.remember_published_summary(args, original, "reviewed"))
                self.assertTrue(cli.retarget_request(args, original, replacement, summary_posted=True))
                with self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
                    if restart:
                        jobs = Jobs(self.state)
                    else:
                        self.assertEqual(jobs.finish(job, "reviewed"), "reviewed")
                self.assertIn("kept its published summary", logged.output[0])
                self.assertEqual(self.sql("""SELECT status, attempts, head, prepared, fallback_head, fallback_status
                    FROM requests WHERE comment=?""", comment), [("reviewed", 2, original, None, None, None)])
                self.assertIsNone(jobs.next())

    def test_replacement_publication_preserves_the_review_result_including_after_interruption(self):
        original, replacement = "a" * 40, "b" * 40
        jobs = Jobs(self.state)
        write_receipt, write_marker = source.durable_private_file, source.private_file
        cases = ((81, True, "receipt", "partial"), (82, False, "inline", "partial"), (83, True, "marker", "partial"),
                 (84, True, "inline", "over-budget"), (85, True, None, "model-unavailable"),
                 (86, False, None, "over-budget"), (87, True, "original-inline", "partial"),
                 (88, True, "lost-receipt", "partial"))
        for comment, original_posted, interrupted_at, replacement_state in cases:
            with self.subTest(original_posted=original_posted, interrupted_at=interrupted_at, state=replacement_state):
                job = (self.gh.key, 3, comment)
                jobs.enqueue(*job)
                self.assertEqual(jobs.next(job), job)
                args = cli.parser().parse_args(["--change", f"{self.gh.slug}#3", "--post", "--inline-comments",
                                               "--queue", str(jobs.path), "--request", self.gh.key, "3", str(comment)])
                args.own_row = True
                replacement_body = f"Replacement summary for request {comment}"
                legacy_body = "Legacy " + replacement_body
                marker_key = hashlib.sha256(json.dumps([self.gh.key, 3, replacement, legacy_body]).encode())
                marker = self.state / "publications" / (marker_key.hexdigest() + ".posted")

                forge_head = [original]

                def execute(review_args):
                    head = review_args.expected_head or forge_head[0]
                    if (prepared := cli.claim_head(review_args, head)) is not None:
                        return tuple(json.loads(prepared))
                    return (dict(head=head, state="reviewed" if head == original else replacement_state,
                                 provider="cursor", cursor_invocations=0, cursor_usage=None), 0 if head == original else 2)

                def publish(address, head, report, **options):
                    if head == original and not original_posted:
                        raise source.ForgeCommentError("head moved before the first summary")
                    body = replacement_body if head == replacement else f"Summary at {head}"
                    source.post_comment(self.gh, 3, head, body, self.state, recovery=options.get("recovery"),
                                        legacy_dedupe_body=legacy_body if head == replacement else None)

                def confirm(path, value):
                    write_receipt(path, value)
                    if interrupted_at == "receipt":
                        raise cli.Stopped("interrupted before the publication call returned")

                def save_marker(path, value):
                    write_marker(path, value)
                    if interrupted_at == "marker" and path == marker:
                        raise cli.Stopped("interrupted after the legacy deduplication marker")

                def inline_outcome(review_args, report):
                    if report["head"] == replacement:
                        if interrupted_at == "lost-receipt":
                            review_args.replacement_receipt.unlink()
                        if interrupted_at:
                            raise cli.Stopped("interrupted after replacement publication")
                        return {"inline_publication": "skipped"}
                    if interrupted_at == "original-inline":
                        raise cli.Stopped("interrupted while posting original inline comments")
                    return {"inline_publication": "stale"}

                expect_stop = self.assertRaises(cli.Stopped) if interrupted_at else nullcontext()
                with patch.object(cli, "execute", side_effect=execute), \
                     patch.object(cli, "publish", side_effect=publish) as summaries, \
                     patch.object(source, "run_forge"), \
                     patch.object(source, "durable_private_file", side_effect=confirm), \
                     patch.object(source, "private_file", side_effect=save_marker), \
                     patch.object(cli.receipt, "build", return_value={}), \
                     patch.object(cli.forge_status, "outcome", return_value="skipped"), \
                     patch.object(cli.inline, "outcome", side_effect=inline_outcome), \
                     patch.object(cli, "open_change", return_value=([3], {"headSha": replacement})), \
                     expect_stop:
                    report, code = cli.run_request(args)
                if interrupted_at == "original-inline":
                    self.assertEqual([call.args[1] for call in summaries.call_args_list], [original])
                    jobs, _ = self.restart()
                    self.assertEqual(self.sql("SELECT head, status, attempts FROM requests WHERE comment=?", comment),
                                     [(original, "queued", 1)])
                    self.assertEqual(jobs.next(job), job)
                    cli.settle(args, "reviewed", head=original)
                    continue
                self.assertEqual([call.args[1] for call in summaries.call_args_list], [original, replacement])
                keep_original = original_posted and replacement_state != "partial"
                final_head, final_state = (original, "reviewed") if keep_original else (replacement, replacement_state)
                attempts = 2
                if interrupted_at and original_posted and not keep_original:
                    # The replacement's summary is confirmed on its head: one replay finishes its writes there.
                    jobs, logged = self.restart()
                    self.assertIn("queued again to finish the writes of its replacement summary", logged[0])
                    self.assertEqual(self.sql("""SELECT status, attempts, head, prepared IS NOT NULL, fallback_head,
                        fallback_status FROM requests WHERE comment=?""", comment),
                                     [("queued", 2, replacement, 1, replacement, replacement_state)])
                    self.assertFalse(source.replacement_receipt(self.state, job, replacement).is_symlink())
                    self.assertEqual(jobs.next(job), job)
                    forge_head[0] = replacement
                    with patch.object(cli, "execute", side_effect=execute), \
                         patch.object(cli, "publish", side_effect=AssertionError("summary reposted")), \
                         patch.object(cli.receipt, "build", return_value={}), \
                         patch.object(cli.forge_status, "outcome", return_value="posted") as status, \
                         patch.object(cli.inline, "outcome", return_value={"inline_publication": "posted"}) as notes, \
                         patch.object(cli, "open_change", side_effect=AssertionError("head looked up again")):
                        report, code = cli.run_request(args)
                    self.assertEqual((report["head"], report["state"], report["inline_publication"]),
                                     (replacement, replacement_state, "posted"))
                    self.assertEqual([call.args[1]["head"] for call in (status.call_args, notes.call_args)],
                                     [replacement, replacement])
                    cli.settle(args, cli.review_outcome(report), head=report["head"])
                    attempts = 3
                elif not interrupted_at:
                    self.assertEqual((report["head"], report["state"], code), (final_head, final_state, 0 if keep_original else 2))
                    self.assertNotIn("superseded_head", report)
                    if keep_original:
                        self.assertEqual(report["replacement_failure"], {"head": replacement, "reason": replacement_state})
                    cli.settle(args, cli.review_outcome(report), head=report["head"])
                elif original_posted:
                    jobs, logged = self.restart()
                    self.assertIn(f"kept its published summary at {final_head}", logged[0])
                else:
                    with self.assertLogs("cursor_pr.poll", level="WARNING"):
                        self.assertEqual(jobs.finish(job, "failed"), final_state)
                self.assertEqual(self.sql("""SELECT status, attempts, head, prepared, fallback_head, fallback_status
                    FROM requests WHERE comment=?""", comment), [(final_state, attempts, final_head, None, None, None)])
                self.assertIsNone(jobs.next())
                self.assertFalse(source.replacement_receipt(self.state, job, replacement).exists())
                self.assertEqual(marker.is_file(), interrupted_at != "receipt")
                with patch.object(source, "run_forge") as forge:
                    source.post_comment(self.gh, 3, replacement, replacement_body, self.state)
                self.assertTrue(forge.call_args.kwargs["publication"]["AlreadyPosted"])

    def replace_with_failed_confirmation(self, comment, *, receipt_fails, queue_fails, stop_writes=0):
        """Run a request whose first summary posts at a and whose replacement posts at b, failing the
        replacement's receipt link, its queue confirmation or both, and stopping its inline writes stop_writes times."""
        original, replacement = "a" * 40, "b" * 40
        job = (self.gh.key, 3, comment)
        jobs = Jobs(self.state)
        jobs.enqueue(*job)
        self.assertEqual(jobs.next(job), job)
        if queue_fails:
            # The queue refuses only the replacement's confirmation; settlement still writes the row.
            self.sql(f"""CREATE TRIGGER refuse_confirmation_{comment} BEFORE UPDATE OF fallback_head ON requests
                WHEN NEW.comment={comment} AND NEW.fallback_head='{replacement}'
                BEGIN SELECT RAISE(ABORT, 'confirmation refused'); END""")
        args = cli.parser().parse_args(["--change", f"{self.gh.slug}#3", "--post", "--inline-comments",
                                       "--queue", str(jobs.path), "--request", self.gh.key, "3", str(comment)])
        args.own_row = True
        calls = dict(model=[], summaries=[], ledger=[], status=[], inline=[])
        stops = [stop_writes]
        forge_head = [original]

        def execute(review_args):
            head = review_args.expected_head or forge_head[0]
            if (prepared := cli.claim_head(review_args, head)) is not None:
                return tuple(json.loads(prepared))
            calls["model"].append(head)
            return dict(head=head, state="reviewed" if head == original else "partial", provider="cursor",
                        cursor_invocations=1, cursor_usage=None, _outcome_plan=["plan", head]), 0

        def publish(address, head, report, **options):
            calls["summaries"].append(head)
            source.post_comment(self.gh, 3, head, f"Summary {comment} at {head}", self.state,
                                recovery=options.get("recovery"))

        def inline_outcome(review_args, report):
            calls["inline"].append(report["head"])
            if report["head"] == original:
                return {"inline_publication": "stale"}
            if stops[0]:
                stops[0] -= 1
                raise cli.Stopped("interrupted while posting the replacement's inline comments")
            return {"inline_publication": "posted"}

        def status(review_args, report, **options):
            calls["status"].append(report["head"])
            return "posted"

        def run(head):
            forge_head[0] = head
            with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}), \
                 patch.object(cli, "execute", side_effect=execute), patch.object(cli, "publish", side_effect=publish), \
                 patch.object(source, "run_forge"), patch.object(cli.receipt, "build", return_value={}), \
                 patch.object(cli.outcomes, "commit", side_effect=lambda state, plan, **_: calls["ledger"].append(plan[1])), \
                 patch.object(cli.forge_status, "outcome", side_effect=status), \
                 patch.object(cli.inline, "outcome", side_effect=inline_outcome), \
                 patch.object(cli, "open_change", return_value=([3], {"headSha": replacement})), \
                 patch.object(source, "link_replacement_receipt",
                              side_effect=OSError("receipt unavailable") if receipt_fails else source.link_replacement_receipt), \
                 patch("sys.stderr", new_callable=io.StringIO) as err, ExitStack() as stack:
                if receipt_fails:
                    stack.enter_context(self.assertLogs("cursor_pr.source", level="WARNING"))
                return cli.run_request(args), err.getvalue()

        return jobs, job, args, calls, run

    def test_a_replacement_whose_confirmation_fails_still_finishes_its_writes(self):
        original, replacement = "a" * 40, "b" * 40
        for comment, receipt_fails, queue_fails in ((81, True, True), (82, True, False), (83, False, True)):
            with self.subTest(receipt_fails=receipt_fails, queue_fails=queue_fails):
                jobs, job, args, calls, run = self.replace_with_failed_confirmation(
                    comment, receipt_fails=receipt_fails, queue_fails=queue_fails)
                (report, code), err = run(original)
                self.assertEqual((report["head"], report["state"], report["superseded_head"]),
                                 ("b" * 40, "partial", original))
                self.assertEqual((report["forge_status"], report["inline_publication"], code), ("posted", "posted", 0))
                self.assertEqual(calls, dict(model=[original, replacement], summaries=[original, replacement],
                                             ledger=[original, replacement], status=[original, replacement],
                                             inline=[original, replacement]))
                self.assertEqual("confirmation was not recorded" in err, receipt_fails and queue_fails)
                cli.settle(args, cli.review_outcome(report), head=report["head"])
                self.assertEqual(self.sql("""SELECT status, attempts, head, prepared FROM requests WHERE comment=?""",
                                          comment), [("partial", 2, replacement, None)])
                self.assertIsNone(jobs.next())

    def test_restart_resumes_a_replacements_writes_from_its_receipt_when_the_queue_refused_its_confirmation(self):
        original, replacement = "a" * 40, "b" * 40
        jobs, job, args, calls, run = self.replace_with_failed_confirmation(
            81, receipt_fails=False, queue_fails=True, stop_writes=1)
        with self.assertRaises(cli.Stopped):
            run(original)
        self.assertEqual(self.sql("SELECT status, attempts, head, fallback_head FROM requests"),
                         [("started", 2, replacement, original)])
        self.sql("DROP TRIGGER refuse_confirmation_81")  # The queue's fault has passed.
        jobs, logged = self.restart()
        self.assertIn("queued again to finish the writes of its replacement summary", logged[0])
        self.assertEqual(self.sql("SELECT status, attempts, head, fallback_head, fallback_status FROM requests"),
                         [("queued", 2, replacement, replacement, "partial")])
        self.assertEqual(jobs.next(job), job)
        (report, code), _ = run(replacement)
        self.assertEqual((report["head"], report["forge_status"], report["inline_publication"], code),
                         (replacement, "posted", "posted", 0))
        # The replay reused the prepared report and the confirmed summary: no model call and no second post.
        self.assertEqual(calls, dict(model=[original, replacement], summaries=[original, replacement],
                                     ledger=[original, replacement, replacement], status=[original, replacement, replacement],
                                     inline=[original, replacement, replacement]))
        cli.settle(args, cli.review_outcome(report), head=report["head"])
        self.assertEqual(self.sql("SELECT status, attempts, head, prepared, fallback_head FROM requests"),
                         [("partial", 3, replacement, None, None)])

    def test_a_queue_that_keeps_refusing_the_replay_checkpoint_settles_the_replacement_from_its_receipt(self):
        replacement = "b" * 40
        for comment, ending in ((81, "restart"), (82, "timeout")):
            with self.subTest(ending=ending):
                jobs, job, args, calls, run = self.replace_with_failed_confirmation(
                    comment, receipt_fails=False, queue_fails=True, stop_writes=1)
                with self.assertRaises(cli.Stopped):
                    run("a" * 40)
                # The trigger stays: the queue still refuses the replacement SHA as a checkpoint.
                if ending == "restart":
                    jobs, logged = self.restart()
                else:
                    with self.assertLogs("cursor_pr.poll", level="WARNING") as recorded:
                        self.assertEqual(jobs.finish(job, "interrupted"), "partial")
                    logged = recorded.output
                self.assertIn("could not be queued to finish its replacement's writes", logged[0])
                self.assertIn(f"kept its published summary at {replacement}", logged[1])
                self.assertEqual(self.sql("""SELECT status, attempts, head, prepared, fallback_head FROM requests
                    WHERE comment=?""", comment), [("partial", 2, replacement, None, None)])
                self.assertFalse(source.replacement_receipt(self.state, job, replacement).is_symlink())
                self.assertIsNone(jobs.next())

    def test_a_replay_checkpoint_that_rolls_back_the_transaction_never_blocks_recovery(self):
        replacement = "b" * 40
        for ending in ("restart", "timeout"):
            with self.subTest(ending=ending):
                comment = 81 if ending == "restart" else 83
                jobs, job, args, calls, run = self.replace_with_failed_confirmation(
                    comment, receipt_fails=False, queue_fails=False, stop_writes=1)
                with self.assertRaises(cli.Stopped):
                    run("a" * 40)
                healthy = (self.gh.key, 3, comment + 1)
                jobs.enqueue(*healthy)
                self.assertEqual(jobs.next(healthy), healthy)
                # A queue fault that ends the whole transaction whenever this request is queued again.
                self.sql(f"""CREATE TRIGGER end_transaction_{comment} BEFORE UPDATE OF status ON requests
                    WHEN NEW.comment={comment} AND NEW.status='queued'
                    BEGIN SELECT RAISE(ROLLBACK, 'queue fault'); END""")
                if ending == "restart":
                    jobs, logged = self.restart()
                    self.assertTrue(any("could not be queued to finish its replacement's writes" in line
                                        for line in logged))
                    # The healthy request still recovers, and the faulty one keeps its confirmed summary.
                    self.assertEqual(self.sql("SELECT comment, status, head FROM requests ORDER BY comment"),
                                     [(81, "partial", replacement), (82, "queued", "")])
                    self.assertEqual(jobs.next(healthy), healthy)
                    cli.settle(child_of(self.state, healthy), "reviewed")
                    Jobs(self.state)  # The fault persists and the queue still opens.
                else:
                    with self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
                        self.assertEqual(jobs.finish(job, "interrupted"), "partial")
                    self.assertIn("could not be queued to finish its replacement's writes", logged.output[0])
                    cli.settle(child_of(self.state, healthy), "reviewed")
                self.assertEqual(self.sql("SELECT status, head, prepared, fallback_head FROM requests WHERE comment=?",
                                          comment), [("partial", replacement, None, None)])
                self.assertFalse(source.replacement_receipt(self.state, job, replacement).is_symlink())

    def test_a_replacement_the_queue_cannot_settle_at_all_stays_started_without_blocking_the_restart(self):
        jobs, job, args, calls, run = self.replace_with_failed_confirmation(
            81, receipt_fails=False, queue_fails=False, stop_writes=1)
        with self.assertRaises(cli.Stopped):
            run("a" * 40)
        healthy = (self.gh.key, 3, 82)
        jobs.enqueue(*healthy)
        self.assertEqual(jobs.next(healthy), healthy)
        self.sql("""CREATE TRIGGER end_transaction BEFORE UPDATE OF status ON requests WHEN NEW.comment=81
            BEGIN SELECT RAISE(ROLLBACK, 'queue fault'); END""")
        jobs, logged = self.restart()
        self.assertTrue(any("stays started until the next restart" in line for line in logged))
        self.assertEqual(self.sql("SELECT comment, status FROM requests ORDER BY comment"),
                         [(81, "started"), (82, "queued")])
        self.sql("DROP TRIGGER end_transaction")  # Once the fault passes, the next restart recovers it.
        jobs, logged = self.restart()
        self.assertIn("queued again to finish the writes of its replacement summary", logged[0])

    def test_a_replacement_the_queue_can_only_fail_clears_its_receipt(self):
        replacement = "b" * 40
        jobs, job, args, calls, run = self.replace_with_failed_confirmation(
            81, receipt_fails=False, queue_fails=False, stop_writes=1)
        with self.assertRaises(cli.Stopped):
            run("a" * 40)
        self.assertTrue(source.replacement_receipt(self.state, job, replacement).is_symlink())
        self.sql("""CREATE TRIGGER end_transaction BEFORE UPDATE OF status ON requests
            WHEN NEW.comment=81 AND NEW.status!='failed' BEGIN SELECT RAISE(ROLLBACK, 'queue fault'); END""")
        jobs, logged = self.restart()
        self.assertIn("marked failed", logged[-1])
        self.assertEqual(self.sql("SELECT status FROM requests"), [("failed",)])
        self.assertFalse(source.replacement_receipt(self.state, job, replacement).is_symlink())

    def test_a_replay_refused_with_its_transaction_settles_under_a_new_lock(self):
        jobs, job, args, calls, run = self.replace_with_failed_confirmation(
            81, receipt_fails=False, queue_fails=False, stop_writes=1)
        with self.assertRaises(cli.Stopped):
            run("a" * 40)
        self.sql("""CREATE TRIGGER end_transaction BEFORE UPDATE OF status ON requests
            WHEN NEW.status='queued' BEGIN SELECT RAISE(ROLLBACK, 'queue fault'); END""")
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db, \
             self.assertLogs("cursor_pr.poll", level="WARNING"):
            db.execute("BEGIN IMMEDIATE")
            self.assertIsNone(jobs.resume_replacement(db, job))
            self.assertTrue(db.in_transaction)
            db.rollback()

    def test_a_replay_the_queue_silently_ignores_keeps_the_receipt_that_confirms_the_replacement(self):
        original, replacement = "a" * 40, "b" * 40
        for comment, ending in ((81, "restart"), (82, "timeout")):
            with self.subTest(ending=ending):
                # Only the receipt confirms the replacement: the queue refused its own confirmation.
                jobs, job, args, calls, run = self.replace_with_failed_confirmation(
                    comment, receipt_fails=False, queue_fails=True, stop_writes=1)
                with self.assertRaises(cli.Stopped):
                    run(original)
                self.sql(f"DROP TRIGGER refuse_confirmation_{comment}")
                self.sql(f"""CREATE TRIGGER ignore_replay_{comment} BEFORE UPDATE OF status ON requests
                    WHEN NEW.comment={comment} AND NEW.status='queued' BEGIN SELECT RAISE(IGNORE); END""")
                if ending == "restart":
                    jobs, logged = self.restart()
                else:
                    with self.assertLogs("cursor_pr.poll", level="WARNING") as recorded:
                        self.assertEqual(jobs.finish(job, "interrupted"), "partial")
                    logged = recorded.output
                self.assertIn("the queue changed no row", logged[0])
                self.assertIn(f"kept its published summary at {replacement}", logged[1])
                self.assertEqual(self.sql("SELECT status, head, prepared FROM requests WHERE comment=?", comment),
                                 [("partial", replacement, None)])
                self.assertIsNone(jobs.next())

    def test_a_restart_the_queue_silently_ignores_leaves_the_replacement_and_its_receipt_for_later(self):
        replacement = "b" * 40
        jobs, job, args, calls, run = self.replace_with_failed_confirmation(
            81, receipt_fails=False, queue_fails=True, stop_writes=1)
        with self.assertRaises(cli.Stopped):
            run("a" * 40)
        self.sql("DROP TRIGGER refuse_confirmation_81")
        self.sql("""CREATE TRIGGER ignore_all BEFORE UPDATE OF status ON requests
            WHEN NEW.comment=81 BEGIN SELECT RAISE(IGNORE); END""")
        jobs, logged = self.restart()
        self.assertIn("stays started until the next restart", logged[-1])
        self.assertEqual(self.sql("SELECT status FROM requests"), [("started",)])
        self.assertTrue(source.replacement_receipt(self.state, job, replacement).is_symlink())
        self.sql("DROP TRIGGER ignore_all")
        jobs, logged = self.restart()
        self.assertIn("queued again to finish the writes of its replacement summary", logged[0])
        self.assertEqual(self.sql("SELECT status, head, fallback_head FROM requests"),
                         [("queued", replacement, replacement)])

    def test_a_confirmed_summary_the_queue_silently_keeps_from_settling_is_not_failed_instead(self):
        replacement = "b" * 40
        jobs, job, args, calls, run = self.replace_with_failed_confirmation(
            81, receipt_fails=False, queue_fails=True, stop_writes=1)
        with self.assertRaises(cli.Stopped):
            run("a" * 40)
        self.sql("DROP TRIGGER refuse_confirmation_81")
        # The queue ignores the replay and the settlement to the confirmed summary, but would accept a failure.
        self.sql("""CREATE TRIGGER ignore_settlement BEFORE UPDATE OF status ON requests
            WHEN NEW.comment=81 AND NEW.status IN ('queued', 'partial') BEGIN SELECT RAISE(IGNORE); END""")
        jobs, logged = self.restart()
        self.assertIn("stays started until the next restart", logged[-1])
        self.assertEqual(self.sql("SELECT status, prepared IS NOT NULL FROM requests"), [("started", 1)])
        self.assertTrue(source.replacement_receipt(self.state, job, replacement).is_symlink())
        # A worker timeout neither settles it to the earlier summary nor fails it.
        with self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
            self.assertEqual(jobs.finish(job, "interrupted"), "started")
        self.assertIn("stays started until the next restart", logged.output[-1])
        self.assertEqual(self.sql("SELECT status, head FROM requests"), [("started", replacement)])
        self.assertTrue(source.replacement_receipt(self.state, job, replacement).is_symlink())

    def test_an_interrupted_replacement_replay_keeps_the_confirmed_result_and_leaves_a_new_head_alone(self):
        original, replacement, newest = "a" * 40, "b" * 40, "c" * 40
        for comment, ending in ((81, "restart"), (82, "timeout"), (83, "moved")):
            with self.subTest(ending=ending):
                jobs, job, args, calls, run = self.replace_with_failed_confirmation(
                    comment, receipt_fails=False, queue_fails=False, stop_writes=1 if ending == "moved" else 2)
                with self.assertRaises(cli.Stopped):
                    run(original)
                # A worker timeout in the live poller resumes the replacement as a restart does.
                with self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
                    self.assertEqual(jobs.finish(job, "interrupted"), "queued")
                self.assertIn("finish the writes of its replacement summary", logged.output[0])
                self.assertEqual(jobs.next(job), job)
                if ending == "moved":
                    # The change moved again before the replay: its claim is refused at the new head.
                    with self.assertRaises(ReviewError):
                        run(newest)
                    cli.settle_failure(args)
                else:
                    with self.assertRaises(cli.Stopped):
                        run(replacement)
                if ending == "restart":
                    jobs, logged = self.restart()
                    self.assertIn(f"kept its published summary at {replacement}", logged[0])
                else:
                    with self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
                        self.assertEqual(jobs.finish(job, "interrupted"), "partial")
                    self.assertIn(f"kept its published summary at {replacement}", logged.output[0])
                self.assertEqual(self.sql("""SELECT status, attempts, head, prepared, fallback_head, replaced_head IS NOT NULL
                    FROM requests WHERE comment=?""", comment), [("partial", 3, replacement, None, None, 1)])
                self.assertIsNone(jobs.next())
                self.assertFalse(source.replacement_receipt(self.state, job, replacement).is_symlink())
                # One model call and one summary per head, and nothing at all on the newest head.
                self.assertEqual((calls["model"], calls["summaries"]), ([original, replacement], [original, replacement]))
                self.assertNotIn(newest, calls["status"] + calls["inline"] + calls["ledger"])

    def test_restart_recovers_replacement_after_deduplication_marker_failure(self):
        original, replacement = "a" * 40, "b" * 40
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job)
        self.assertEqual(jobs.next(), self.job)
        args = child_of(self.state, self.job)
        cli.claim_head(args, original)
        self.assertTrue(cli.remember_published_summary(args, original, "reviewed"))
        self.assertTrue(cli.retarget_request(args, original, replacement))
        path = source.replacement_receipt(self.state, self.job, replacement)
        with patch.object(source, "run_forge") as forge, \
             patch.object(source, "private_file", side_effect=OSError("marker write failed")), \
             self.assertLogs("cursor_pr.source", level="WARNING"):
            source.post_comment(self.gh, 3, replacement, "Replacement summary", self.state,
                                recovery=(path, "partial"), legacy_dedupe_body="Legacy replacement summary")
            jobs, logged = self.restart()
            self.assertIn(f"kept its published summary at {replacement}", logged[0])
            self.assertEqual(self.sql("SELECT status, head FROM requests"), [("partial", replacement)])
            self.assertIsNone(jobs.next())
            source.post_comment(self.gh, 3, replacement, "Replacement summary", self.state)
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list], [False, True])

    def test_failed_replacement_removes_the_unconfirmed_receipt_link(self):
        original, replacement = "a" * 40, "b" * 40
        jobs = Jobs(self.state)
        for comment, restarted in ((81, False), (82, True)):
            with self.subTest(restarted=restarted):
                job = (*self.job[:2], comment)
                jobs.enqueue(*job)
                self.assertEqual(jobs.next(), job)
                args = child_of(self.state, job)
                cli.claim_head(args, original)
                self.assertTrue(cli.retarget_request(args, original, replacement))
                path = source.replacement_receipt(self.state, job, replacement)
                path.parent.mkdir(exist_ok=True)
                path.symlink_to("unconfirmed.posted")
                self.assertIsNone(source.receipt_state(path))
                if restarted:
                    jobs, _ = self.restart()
                else:
                    with self.assertLogs("cursor_pr.poll", level="WARNING"):
                        self.assertEqual(jobs.finish(job, "failed"), "failed")
                self.assertFalse(path.is_symlink())
                self.assertEqual(self.sql("SELECT status FROM requests WHERE comment=?", comment), [("failed",)])

    def test_poller_keeps_the_confirmed_replacement_report_when_child_cannot_save_it(self):
        original, replacement = "a" * 40, "b" * 40
        jobs = Jobs(self.state)
        jobs.enqueue(*self.job, tier="mid")

        def child(*args, **options):
            request = child_of(self.state, self.job)
            cli.claim_head(request, original)
            self.assertTrue(cli.remember_published_summary(request, original, "reviewed"))
            self.assertTrue(cli.retarget_request(request, original, replacement))
            # The replacement published, but both local checkpoint paths and child settlement failed.
            return json.dumps(dict(head=replacement, state="partial", publication="posted-or-already-present")).encode()

        with patch.object(poll, "poll_project"), patch.object(poll, "supervised", side_effect=child) as run:
            cycle({self.gh.key: self.gh}, self.state, jobs, {self.gh.key: None})
        self.assertIn("mid", run.call_args.args[0])
        self.assertEqual(self.sql("SELECT status, attempts, head, prepared, fallback_head, fallback_status FROM requests"),
                         [("partial", 2, replacement, None, None, None)])
        self.assertIsNone(jobs.next())

    def test_replacement_failure_is_logged_without_losing_the_published_outcome(self):
        original, replacement = "a" * 40, "b" * 40
        report = dict(state="reviewed", publication="posted-or-already-present", head=original,
                      replacement_failure=dict(head=replacement, reason="forge refused the new summary"))
        with patch("cursor_pr.poll.supervised", return_value=json.dumps(report).encode()), \
             self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
            self.assertEqual(run_review(self.gh, 3, self.state), "reviewed")
        [warning] = logged.output
        self.assertIn(original, warning)
        self.assertIn(replacement, warning)
        self.assertIn("forge refused the new summary", warning)


class OrphanedTierTests(unittest.TestCase):
    def test_a_new_request_replaces_a_tier_row_left_without_its_request(self):
        # An earlier version saved the tier and the request in two writes and could stop between them.
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            key = "github/github.com/acme/api"
            with closing(sqlite3.connect(Path(tmp) / "requests.sqlite3")) as db, db:
                db.executemany("INSERT INTO tiers VALUES (?,?,?,?)", [(key, 3, 81, "mid"), (key, 3, 82, "mid")])
            jobs.enqueue(key, 3, 81, tier="regular")
            jobs.enqueue(key, 3, 82, tier="max")
            self.assertEqual([jobs.tier((key, 3, 81)), jobs.tier((key, 3, 82))], ["regular", "max"])
            jobs.enqueue(key, 3, 82, tier="regular")  # A request already recorded keeps the depth it was given.
            self.assertEqual(jobs.tier((key, 3, 82)), "max")


class RequestRowTests(unittest.TestCase):
    """The review child's side of the request's row."""
    KEY = "github/github.com/acme/api"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.queue = self.state / "requests.sqlite3"
        jobs = Jobs(self.state)
        jobs.enqueue(self.KEY, 3, 81)
        jobs.next()
        self.options = ("--queue", str(self.queue), "--request", self.KEY, "3", "81")

    def row(self):
        with closing(sqlite3.connect(self.queue)) as db:
            return db.execute("SELECT status, head FROM requests").fetchone()

    def review(self, *options):
        # The forge is replaced: the change is at head b whatever was asked for.
        change = Change("b" * 40, [], "https://github.com/acme/api/pull/3")
        args = cli.parser().parse_args(["--change", "acme/api#3", "--expected-change-url", change.identity,
                                        "--estimate", "--cache-dir", str(self.state / "cache"), *options])
        args.max_input_tokens = 6000
        args.own_row = True  # As the entry point marks a row it has checked against the change.
        with patch("cursor_pr.cli.forge_change", return_value=change):
            return cli.execute(args)

    def test_review_records_its_head_in_its_row(self):
        self.assertEqual(self.review(*self.options)[0]["state"], "estimate")
        self.assertEqual(self.row(), ("started", "b" * 40))
        self.assertEqual(self.review(*self.options)[0]["state"], "estimate")  # A repeat at the same head.

    def test_retry_uses_the_same_prepared_report_without_reviewing_again(self):
        head = "b" * 40
        address = "acme/api#3"
        url = "https://github.com/acme/api/pull/3"
        args = cli.parser().parse_args(["--change", address, "--expected-change-url", url, "--post", *self.options])
        args.max_input_tokens = 6000
        args.own_row = True  # As the entry point marks a row it has checked against the change.
        with patch("cursor_pr.cli.forge_change", return_value=Change(head, [], url)), \
             seams.seam("post_comment", publication, side_effect=[cli.Stopped("before forge acknowledgement"), None]) as publish:
            # A saved report without a known publication can be replayed after interruption.
            with self.assertRaises(cli.Stopped):
                cli.run_request(args)
            with self.assertLogs("cursor_pr.poll", level="WARNING"):
                jobs = Jobs(self.state)
            self.assertEqual(jobs.next(), (self.KEY, 3, 81))
            with patch("cursor_pr.cli.pack", side_effect=AssertionError("review repeated")), \
                 patch("cursor_pr.fitting.pack", side_effect=AssertionError("review repeated")), \
                 patch.dict(os.environ, {"REVIEW_MAX_FINDINGS": "invalid"}):
                report, code = cli.run_request(args)
            self.assertEqual((report["head"], report["publication"], code), (head, "posted-or-already-present", 0))
            self.assertEqual(publish.call_args_list[0], publish.call_args_list[1])
        cli.settle(args, "reviewed")
        with closing(sqlite3.connect(self.queue)) as db:
            self.assertEqual(db.execute("SELECT status, prepared FROM requests").fetchone(), ("reviewed", None))

    def test_a_stopped_finding_ledger_write_leaves_the_prepared_summary_replayable(self):
        head = "b" * 40
        address = "acme/api#3"
        url = "https://github.com/acme/api/pull/3"
        args = cli.parser().parse_args(["--change", address, "--expected-change-url", url, "--post", *self.options])
        args.max_input_tokens = 6000
        args.own_row = True
        write_outcomes = cli.outcomes.commit
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}), \
             patch.object(cli, "forge_change", return_value=Change(head, [], url)), seams.seam("post_comment", publication) as post:
            with patch.object(cli.outcomes, "commit", side_effect=cli.Stopped("before saving finding outcomes")), \
                 self.assertRaises(cli.Stopped):
                cli.run_request(args)
            with self.assertLogs("cursor_pr.poll", level="WARNING"):
                jobs = Jobs(self.state)
            self.assertEqual(jobs.next(), (self.KEY, 3, 81))
            with patch.object(cli.outcomes, "commit", wraps=write_outcomes) as recorded, \
                 patch.dict(os.environ, {"REVIEW_MAX_FINDINGS": "invalid"}):
                report, code = cli.run_request(args)
            recorded.assert_called_once()
            self.assertEqual((report["head"], report["publication"], code), (head, "posted-or-already-present", 0))
            post.assert_called_once()

    def test_the_first_confirmed_summary_can_replay_unfinished_forge_writes(self):
        head = "b" * 40
        url = "https://github.com/acme/api/pull/3"
        args = cli.parser().parse_args(["--change", "acme/api#3", "--expected-change-url", url,
                                       "--post", "--inline-comments", *self.options])
        args.max_input_tokens = 6000
        args.own_row = True
        with patch.object(cli, "forge_change", return_value=Change(head, [], url)), \
             seams.seam("post_comment", publication) as post:
            with patch.object(cli.forge_status, "outcome", side_effect=cli.Stopped("before posting status")), \
                 self.assertRaises(cli.Stopped):
                cli.run_request(args)
            with self.assertLogs("cursor_pr.poll", level="WARNING"):
                jobs = Jobs(self.state)
            self.assertEqual(jobs.next(), (self.KEY, 3, 81))
            with patch.dict(os.environ, {"REVIEW_MAX_FINDINGS": "invalid"}), \
                 patch.object(cli.forge_status, "outcome", return_value="posted") as check, \
                 patch.object(cli.inline, "outcome", return_value={"inline_publication": "posted"}) as notes:
                report, code = cli.run_request(args)
            self.assertEqual((code, report["forge_status"], report["inline_publication"]), (0, "posted", "posted"))
            check.assert_called_once()
            notes.assert_called_once()
            post.assert_called_once()

    def test_a_replay_that_skips_the_confirmed_summary_marks_the_findings_it_left_out(self):
        # The summary is not posted again, so its left-out findings are marked from their record before the
        # line comments and the check run, as publish marked them.
        head = "b" * 40
        url = "https://github.com/acme/api/pull/3"
        args = cli.parser().parse_args(["--change", "acme/api#3", "--expected-change-url", url,
                                       "--post", "--inline-comments", *self.options])
        args.max_input_tokens = 6000
        args.own_row = True
        with patch.object(cli, "forge_change", return_value=Change(head, [], url)), \
             seams.seam("post_comment", publication):
            with patch.object(cli.forge_status, "outcome", side_effect=cli.Stopped("before posting status")), \
                 self.assertRaises(cli.Stopped):
                cli.run_request(args)
            with self.assertLogs("cursor_pr.poll", level="WARNING"):
                Jobs(self.state).next()
            order = []
            with patch.object(cli, "mark_left_out", side_effect=lambda *a, **k: order.append("mark")) as mark, \
                 patch.object(cli.forge_status, "outcome", side_effect=lambda *a, **k: order.append("check") or "posted"), \
                 patch.object(cli.inline, "outcome",
                              side_effect=lambda *a, **k: order.append("inline") or {"inline_publication": "posted"}):
                cli.run_request(args)
        mark.assert_called_once()
        self.assertEqual(mark.call_args.args[:2], ("acme/api#3", head))
        self.assertEqual(order[0], "mark")
        self.assertEqual(sorted(order[1:]), ["check", "inline"])

    def test_a_refused_confirmation_does_not_skip_an_ordinary_reviews_forge_writes(self):
        head = "b" * 40
        url = "https://github.com/acme/api/pull/3"
        args = cli.parser().parse_args(["--change", "acme/api#3", "--expected-change-url", url,
                                       "--post", "--inline-comments", *self.options])
        args.max_input_tokens = 6000
        args.own_row = True
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("""CREATE TRIGGER refuse_confirmation BEFORE UPDATE OF fallback_head ON requests
                WHEN NEW.fallback_head IS NOT NULL BEGIN SELECT RAISE(ABORT, 'checkpoint refused'); END""")
        with patch.object(cli, "forge_change", return_value=Change(head, [], url)), seams.seam("post_comment", publication), \
             patch.object(cli.forge_status, "outcome", return_value="posted") as check, \
             patch.object(cli.inline, "outcome", return_value={"inline_publication": "posted"}) as notes:
            report, code = cli.run_request(args)
        self.assertEqual((code, report["forge_status"], report["inline_publication"]), (0, "posted", "posted"))
        check.assert_called_once()
        notes.assert_called_once()

    def test_repeat_at_another_head_is_refused_and_leaves_the_row_as_it_was(self):
        cli.claim_head(child_of(self.state, (self.KEY, 3, 81)), "a" * 40)
        with self.assertRaises(ReviewError) as refused:
            self.review(*self.options)
        self.assertEqual(str(refused.exception),
                         f"Change is at {'b' * 40}, not at {'a' * 40}, the head of its interrupted start")
        self.assertEqual(self.row(), ("started", "a" * 40))

    def test_review_of_a_request_that_is_not_running_is_refused(self):
        for options in (("--queue", str(self.queue), "--request", self.KEY, "3", "82"),
                        ("--queue", str(self.state / "absent.sqlite3"), "--request", self.KEY, "3", "81")):
            with self.subTest(options=options), self.assertRaises(ReviewError):
                self.review(*options)
        self.assertEqual(self.row(), ("started", ""))
        self.assertFalse((self.state / "absent.sqlite3").exists())  # A wrong path is not made into a queue.

    def test_queue_and_request_go_together(self):
        for options in (("--queue", str(self.queue)), ("--request", self.KEY, "3", "81")):
            with self.subTest(options=options), self.assertRaises(ReviewError):
                self.review(*options)

    def enter(self, *options, failing=None, cleanup=None):
        # The review child's entry point, as the poller starts it, with the review itself replaced.
        project = dict(provider="github", url="https://github.com/acme/api", checkout=str(self.state),
                       requester_ids=[7])
        argv = ["cursor-review", "--change", "acme/api#3", "--expected-change-url",
                project_from(project).change_url(3), "--max-input-tokens", "6000", *options]
        def resources():
            stack = ExitStack()
            if cleanup:
                stack.callback(cleanup)
            return stack
        with patch("sys.argv", argv), patch("cursor_pr.cli.run_request", side_effect=failing, return_value=(
                {"state": "reviewed", "publication": "posted-or-already-present"}, 0)) as request, \
                patch("cursor_pr.cli.ExitStack", side_effect=resources), \
                patch.dict(os.environ, {"CURSOR_REVIEW_POLLER_CHILD": "1", "REVIEW_STATE_DIR": str(self.state),
                                        "REVIEW_FORGE_PROJECT": json.dumps(project)}), \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            code = cli.main()
        return code, request, err.getvalue()

    def test_review_settles_its_row_before_its_report_can_fail(self):
        class Gone:
            # The poller that would have read the report has been killed.
            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")

            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")

        with patch("sys.stdout", Gone()):
            code, request, err = self.enter(*self.options)
        request.assert_called_once()
        self.assertEqual((code, "Broken pipe" in err), (2, True))
        self.assertEqual(self.row()[0], "reviewed")  # Not a failed review.

    def test_review_settles_its_row_before_its_cleanup_can_fail(self):
        def cleanup():
            raise OSError("Directory not empty")

        code, request, err = self.enter(*self.options, cleanup=cleanup)
        request.assert_called_once()
        self.assertEqual((code, "Directory not empty" in err), (2, True))
        self.assertEqual(self.row()[0], "reviewed")

    def test_review_that_fails_settles_its_row_as_failed(self):
        code, request, err = self.enter(*self.options, failing=ReviewError("Forge is down"))
        request.assert_called_once()
        self.assertEqual((code, "Forge is down" in err), (2, True))
        self.assertEqual(self.row()[0], "failed")

    def refused(self, *options):
        # A mistaken call, which the parser must refuse before the review may settle anything.
        with patch("sys.argv", ["cursor-review", *options]), patch("cursor_pr.cli.run_request") as request, \
                patch("cursor_pr.cli.settle") as settle, patch("sys.stderr", new_callable=io.StringIO) as err, \
                self.assertRaises(SystemExit) as stopped:
            cli.main()
        self.assertEqual(stopped.exception.code, 2)
        request.assert_not_called()
        settle.assert_not_called()
        self.assertEqual(self.row(), ("started", ""))  # The row may be another review's, still running.
        return err.getvalue()

    def test_mistaken_queue_options_are_refused_before_any_row_is_settled(self):
        change = ("--change", "acme/api#3", "--max-input-tokens", "6000")
        for options in ((*change, "--request", self.KEY, "3", "81"), (*change, "--queue", str(self.queue)),
                        ("--base", "HEAD~1", *self.options)):
            with self.subTest(options=options):
                self.assertIn("--queue and --request go together and require --change", self.refused(*options))
        self.assertIn("--request takes a project, a change number and a comment number",
                      self.refused(*change, "--queue", str(self.queue), "--request", self.KEY, "three", "81"))

    def test_request_for_another_change_is_refused_and_its_row_left_alone(self):
        # The row named is the running request of another change, or of the same number elsewhere.
        jobs = Jobs(self.state)
        jobs.enqueue(self.KEY, 4, 82)
        jobs.enqueue("gitlab/gitlab.com/acme/api", 3, 83)
        while jobs.next():
            pass
        for request in ((self.KEY, "4", "82"), ("gitlab/gitlab.com/acme/api", "3", "83")):
            with self.subTest(request=request):
                code, review, err = self.enter("--queue", str(self.queue), "--request", *request)
                review.assert_not_called()
                self.assertEqual((code, err), (2, "cursor-review: --request names another change than --change\n"
                                                  "cursor-review: review failed: internal project=acme/api change=#3: "
                                                  "ReviewError\n"))
        with closing(sqlite3.connect(self.queue)) as db:
            self.assertEqual(db.execute("SELECT number, comment, status, head FROM requests ORDER BY rowid").fetchall(),
                             [(3, 81, "started", ""), (4, 82, "started", ""), (3, 83, "started", "")])

    def test_failure_before_the_row_is_known_to_be_the_reviews_own_settles_nothing(self):
        # Here the project the poller passes cannot be read. The poller, which is waiting, finishes the row.
        project = dict(provider="github", url="https://github.com/acme/api", checkout=str(self.state), requester_ids=[7])
        argv = ["cursor-review", "--change", "acme/api#3", "--expected-change-url",
                project_from(project).change_url(3), "--max-input-tokens", "6000", *self.options]
        with patch("sys.argv", argv), patch("cursor_pr.cli.run_request") as review, \
                patch.dict(os.environ, {"CURSOR_REVIEW_POLLER_CHILD": "1", "REVIEW_STATE_DIR": str(self.state),
                                        "REVIEW_FORGE_PROJECT": "not json"}), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(cli.main(), 2)
        review.assert_not_called()
        self.assertEqual(self.row()[0], "started")

    def test_failure_is_settled_before_its_diagnostic_can_fail(self):
        class Gone(io.StringIO):
            # Nobody reads the review's diagnostics any more.
            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")

        project = dict(provider="github", url="https://github.com/acme/api", checkout=str(self.state),
                       requester_ids=[7])
        argv = ["cursor-review", "--change", "acme/api#3", "--expected-change-url",
                project_from(project).change_url(3), "--max-input-tokens", "6000", *self.options]
        with patch("sys.argv", argv), patch("cursor_pr.cli.run_request", side_effect=ReviewError("Forge is down")), \
                patch.dict(os.environ, {"CURSOR_REVIEW_POLLER_CHILD": "1", "REVIEW_STATE_DIR": str(self.state),
                                        "REVIEW_FORGE_PROJECT": json.dumps(project)}), \
                patch("sys.stderr", Gone()), self.assertRaises(BrokenPipeError):
            cli.main()
        self.assertEqual(self.row()[0], "failed")  # Not left running for a restart to repeat.

    def stop(self, cleanup="pass", again=False):
        # The review child as the poller starts it, waiting on a command, when its supervisor asks it
        # to stop. The command holds a lock while it runs and the review says when its cleanup ran.
        waiting = f"""import subprocess, sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from cursor_pr import cli
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})  # seams.py, a helper beside the tests; this script has no __file__
import seams  # noqa: E402
state = Path({str(self.state)!r})
def clean():
    (state / "cleaned").touch()
    {cleanup}
def resources():
    stack = ExitStack()
    stack.callback(clean)
    return stack
def wait(args):
    subprocess.run([sys.executable, "-c", {BUSY!r}, str(state / "command")])
sys.argv[0] = "cursor-review"
with patch("cursor_pr.cli.ExitStack", side_effect=resources), \\
        patch("cursor_pr.cli.run_request", side_effect=wait):
    sys.exit(cli.main())
"""
        project = dict(provider="github", url="https://github.com/acme/api", checkout=str(self.state),
                       requester_ids=[7])
        review = subprocess.Popen(
            [sys.executable, "-c", waiting, "--change", "acme/api#3", "--expected-change-url",
             project_from(project).change_url(3), "--max-input-tokens", "6000", *self.options],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, CURSOR_REVIEW_POLLER_CHILD="1", REVIEW_STATE_DIR=str(self.state),
                     REVIEW_FORGE_PROJECT=json.dumps(project)))
        self.addCleanup(review.kill)
        started(self.state / "command")
        review.send_signal(signal.SIGTERM)
        if again:  # As when a service manager and the supervisor both ask.
            deadline = time.monotonic() + 15
            while not (self.state / "cleaning").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            review.send_signal(signal.SIGTERM)
        out, err = review.communicate(timeout=20)
        self.assertEqual((review.returncode, out), (1, ""), err)
        self.assertTrue((self.state / "cleaned").exists())
        self.assertTrue(gone(self.state / "command"))  # The command it waited on was ended with it.
        self.assertEqual(self.row()[0], "started")  # For the poller to finish, or the next one to queue again.
        return err

    def test_review_asked_to_stop_cleans_up_and_leaves_its_row_running(self):
        self.assertIn("cursor-review: stopped by its supervisor\n", self.stop())

    def test_review_asked_to_stop_twice_still_finishes_its_cleanup(self):
        slow = '(state / "cleaning").touch(); import time; time.sleep(0.5); (state / "finished").touch()'
        self.assertIn("cursor-review: stopped by its supervisor\n", self.stop(slow, again=True))
        self.assertTrue((self.state / "finished").exists())

    def test_queue_may_be_named_relative_to_where_the_review_was_started(self):
        elsewhere = self.state / "checkout"
        elsewhere.mkdir()
        here = Path.cwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.state)
        with patch("sys.stdout", new_callable=io.StringIO):
            code, _, err = self.enter("--queue", "requests.sqlite3", "--request", self.KEY, "3", "81",
                                      "--repo", str(elsewhere))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.row()[0], "reviewed")

    def test_review_does_not_touch_a_row_that_was_not_checked_against_its_change(self):
        change = Change("b" * 40, [], "https://github.com/acme/api/pull/3")
        args = cli.parser().parse_args(["--change", "acme/api#3", "--expected-change-url", change.identity,
                                        "--estimate", "--cache-dir", str(self.state / "cache"), *self.options])
        args.max_input_tokens = 6000
        with patch("cursor_pr.cli.forge_change", return_value=change), self.assertRaises(ReviewError):
            cli.execute(args)
        self.assertEqual(self.row(), ("started", ""))

    def test_review_whose_cleanup_fails_while_it_stops_is_still_an_interrupted_one(self):
        # Not a review that ran and failed: its row must stay for the retry.
        err = self.stop('raise OSError("Directory not empty")')
        self.assertIn("cursor-review: stopped by its supervisor (Directory not empty)\n", err)

    def test_review_keeps_the_stop_request_to_itself(self):
        before = signal.getsignal(signal.SIGTERM)
        for options in ((), self.options):
            with self.subTest(options=options), patch("sys.stdout", new_callable=io.StringIO):
                self.enter(*options)
            self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_review_that_cannot_reach_its_row_still_reports_its_failure(self):
        code, _, err = self.enter("--queue", str(self.state / "absent.sqlite3"), "--request", self.KEY, "3", "81",
                                  failing=ReviewError("Forge is down"))
        self.assertEqual(code, 2)
        self.assertIn("Forge is down", err)
        self.assertIn("could not record how the review ended", err)
        self.assertEqual(self.row()[0], "started")


class SupervisorTests(unittest.TestCase):
    """The process between the poller and a review, run as the poller runs it, with real processes."""
    ENDED = -signal.SIGKILL  # The supervisor ends with its group, whatever the review did.
    SAY = 30  # Time enough to write the stop diagnostic on a loaded machine; ending the review never waits on it.

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.open = set()
        # The supervisor keeps ignoring a signal it was started to ignore. A test run started as a shell's
        # background job (or under nohup) ignores these, so the supervisor is started with them taken
        # again, in the supervisor only; the test that is about ignored signals passes them on.
        self.ignored = [number for number in (signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)
                        if signal.getsignal(number) == signal.SIG_IGN]

    def supervise(self, command, seconds=60, keep=(), grace=None, number=None, inherit_ignored=False, say=None):
        # Returns the supervisor and the end of the lifeline that the poller holds.
        lifeline, hold = os.pipe()
        if number is not None:  # The lifeline under the number it would have in a poller with many files open.
            os.dup2(lifeline, number)
            os.close(lifeline)
            lifeline = number
        self.open.add(hold)
        self.addCleanup(self.let_go, hold)
        argv = [str(lifeline), str(seconds), ",".join(map(str, keep)), *command]
        # Signals this test run ignores are taken again in the child itself, before the supervisor starts:
        # not in a preexec_fn, which is unsafe in a process with other threads.
        ignored = [] if inherit_ignored else self.ignored
        if grace is None and say is None and not ignored:
            start = [sys.executable, "-I", str(poll.SUPERVISOR), *argv]
        else:  # The same code with another wait for the review to stop, or for its diagnostic to be written.
            taken = "".join(f"signal.signal({int(number)}, signal.SIG_DFL); " for number in ignored)
            tuned = "".join(f"supervise.{name} = {value}; " for name, value in
                            (("GRACE_SECONDS", grace), ("SAY_SECONDS", say)) if value is not None)
            start = [sys.executable, "-I", "-c", f"import signal, sys; {taken}sys.path.insert(0, sys.argv.pop(1)); "
                     f"import supervise\n{tuned}sys.exit(supervise.main(sys.argv[1:]))",
                     str(poll.SUPERVISOR.parent), *argv]
        process = subprocess.Popen(start, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, pass_fds=(lifeline, *keep), process_group=0)
        os.close(lifeline)
        # Its group as well: a test that fails must leave nothing of it behind.
        self.addCleanup(lambda: [self.end(process.pid, how) for how in (os.kill, os.killpg)] and process.wait())
        return process, hold

    @staticmethod
    def end(number, how):
        try:
            how(number, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def let_go(self, hold):
        # Once only: a later lifeline may have been given the same number.
        if hold in self.open:
            self.open.discard(hold)
            os.close(hold)

    def busy(self, name):
        return [sys.executable, "-c", BUSY, str(self.state / name)]

    def stopped(self, process, reason):
        # The diagnostic is best effort by design: the supervisor waits at most SAY_SECONDS for it before it
        # ends its group. Each stop is therefore started with SAY (30s), so a loaded machine still writes it,
        # and a missing or different line fails.
        out, err = process.communicate(timeout=60)
        self.assertEqual((process.returncode, out, err),
                         (self.ENDED, "", f"cursor-review: the review was stopped: {reason}\n"))

    def test_review_that_ends_has_its_output_passed_on(self):
        for code in (0, 2):
            with self.subTest(code=code):
                process, _ = self.supervise([sys.executable, "-c", f"import sys; print('report'); sys.exit({code})"])
                self.assertEqual((process.communicate(timeout=20), process.returncode), (("report\n", ""), self.ENDED))

    def test_review_is_ended_when_its_poller_is_gone(self):
        process, hold = self.supervise(self.busy("review"), say=self.SAY)
        started(self.state / "review")
        self.let_go(hold)  # All a poller that was killed does.
        self.stopped(process, "the poller that started it is gone")
        self.assertTrue(gone(self.state / "review"))

    def test_lifeline_may_have_any_descriptor_number(self):
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY and hard < 2048:
            self.skipTest("cannot open a descriptor numbered above 1024 here")
        resource.setrlimit(resource.RLIMIT_NOFILE, (2048, hard))
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        process, hold = self.supervise(self.busy("review"), number=1500, say=self.SAY)
        started(self.state / "review")
        self.assertIsNone(process.poll())  # Still watching, not ended by a wait that refuses the number.
        self.let_go(hold)
        self.stopped(process, "the poller that started it is gone")
        self.assertTrue(gone(self.state / "review"))

    def test_review_is_ended_when_the_supervisor_cannot_watch(self):
        # As when it is given a lifeline it cannot wait on: here one that is not open.
        process = subprocess.Popen([sys.executable, "-I", str(poll.SUPERVISOR), "987", "60", "", *self.busy("review")],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, process_group=0)
        self.addCleanup(process.kill)
        _, err = process.communicate(timeout=20)
        self.assertEqual(process.returncode, self.ENDED)
        self.assertIn("cursor-review: the review was stopped: its supervisor failed:", err)
        self.assertTrue(gone(self.state / "review"))

    def test_supervisor_started_inside_another_group_starts_nothing(self):
        # Ending its group would then end whoever started it.
        lifeline, hold = os.pipe()
        self.addCleanup(os.close, hold)
        process = subprocess.Popen([sys.executable, "-I", str(poll.SUPERVISOR), str(lifeline), "60", "",
                                    *self.busy("review")], stderr=subprocess.PIPE, text=True, pass_fds=(lifeline,))
        os.close(lifeline)
        _, err = process.communicate(timeout=20)
        self.assertEqual((process.returncode, err), (
            124, "cursor-review: the supervisor must be started as the leader of its own process group\n"))
        self.assertFalse((self.state / "review.ready").exists())

    def test_supervisor_and_review_are_one_group_apart_from_the_pollers(self):
        report = "import os; print(os.getpgrp(), os.getppid(), os.getpgid(os.getppid()))"
        process, _ = self.supervise([sys.executable, "-c", report])
        out, err = process.communicate(timeout=20)
        self.assertEqual(([int(number) for number in out.split()], err), ([process.pid] * 3, ""))
        self.assertNotEqual(process.pid, os.getpgrp())  # A signal to the poller's group reaches neither.

    def test_review_is_ended_when_its_time_is_up(self):
        process, _ = self.supervise(self.busy("review"), seconds=0.5, say=self.SAY)
        self.stopped(process, "it was still running after 0.5 seconds")
        self.assertTrue(gone(self.state / "review"))

    def test_review_is_ended_when_its_supervisor_is_told_to_stop(self):
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
            with self.subTest(signal=number.name):
                process, _ = self.supervise(self.busy(number.name), say=self.SAY)
                started(self.state / number.name)
                process.send_signal(number)
                self.stopped(process, "its supervisor was told to stop")
                self.assertTrue(gone(self.state / number.name))

    def test_signal_the_poller_was_started_to_ignore_does_not_end_the_review(self):
        # As under nohup: the poller ignores the hangup and goes on, and so must its review.
        for number in (signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=number.name):
                before = signal.signal(number, signal.SIG_IGN)
                try:
                    process, hold = self.supervise(self.busy(number.name), inherit_ignored=True, say=self.SAY)
                finally:
                    signal.signal(number, before)
                started(self.state / number.name)
                process.send_signal(number)
                time.sleep(0.3)
                self.assertIsNone(process.poll())
                self.assertFalse(gone(self.state / number.name, within=0))
                self.let_go(hold)
                self.stopped(process, "the poller that started it is gone")

    def test_commands_a_review_started_are_ended_with_it(self):
        # The review starts a command and then: waits on it, ends without it, or is killed.
        review = ("import os, signal, subprocess, sys, time\n"
                  f"subprocess.Popen([sys.executable, '-c', {BUSY!r}, sys.argv[1]])\n"
                  "while not os.path.exists(sys.argv[1] + '.ready'): time.sleep(0.02)\n")
        for name, then in (("waits", "time.sleep(120)"), ("ends", ""), ("killed", "os.kill(os.getpid(), signal.SIGKILL)")):
            with self.subTest(review=name):
                process, hold = self.supervise([sys.executable, "-c", review + then, str(self.state / name)])
                started(self.state / name)
                if name == "waits":
                    self.let_go(hold)
                process.communicate(timeout=20)
                self.assertEqual(process.returncode, self.ENDED)
                self.assertTrue(gone(self.state / name))

    def test_review_is_ended_even_when_nobody_reads_the_diagnostics(self):
        # The supervisor's stderr is a pipe that is full and whose reader does not read.
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        os.set_blocking(writer, False)
        try:
            while True:
                os.write(writer, b"x" * 65536)
        except BlockingIOError:
            pass
        os.set_blocking(writer, True)
        lifeline, hold = os.pipe()
        process = subprocess.Popen([sys.executable, "-I", str(poll.SUPERVISOR), str(lifeline), "60", "",
                                    *self.busy("review")], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=writer, pass_fds=(lifeline,), process_group=0)
        os.close(lifeline)
        os.close(writer)
        self.addCleanup(lambda: [self.end(process.pid, how) for how in (os.kill, os.killpg)] and process.wait())
        started(self.state / "review")
        began = time.monotonic()
        os.close(hold)
        self.assertEqual(process.wait(timeout=20), self.ENDED)
        self.assertLess(time.monotonic() - began, 10)
        self.assertTrue(gone(self.state / "review"))

    def test_review_that_ignores_the_request_to_stop_is_ended_anyway(self):
        stubborn = "import signal, sys\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + BUSY
        process, hold = self.supervise([sys.executable, "-c", stubborn, str(self.state / "review")], grace=0.3)
        started(self.state / "review")
        self.let_go(hold)
        process.communicate(timeout=20)
        self.assertEqual(process.returncode, self.ENDED)
        self.assertTrue(gone(self.state / "review"))

    def test_review_asked_to_stop_is_given_time_to_leave(self):
        polite = ("import signal, sys, time\nfrom pathlib import Path\n"
                  "def leave(*received):\n    Path(sys.argv[1] + '.left').touch(); sys.exit(1)\n"
                  "signal.signal(signal.SIGTERM, leave)\nPath(sys.argv[1] + '.ready').touch()\ntime.sleep(120)\n")
        process, hold = self.supervise([sys.executable, "-c", polite, str(self.state / "review")])
        started(self.state / "review")
        began = time.monotonic()
        self.let_go(hold)
        process.communicate(timeout=20)
        self.assertTrue((self.state / "review.left").exists())
        self.assertLess(time.monotonic() - began, 4)  # It left at once, so the wait for it ended at once.

    def test_lock_is_held_by_the_review_too(self):
        # So that a review whose supervisor was killed still keeps another poller out while it runs.
        import fcntl
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process, _ = self.supervise(self.busy("review"), keep=(lock.fileno(),))
        started(self.state / "review")
        os.kill(process.pid, signal.SIGKILL)  # Only the supervisor.
        process.wait()
        self.assertFalse(gone(self.state / "lock", within=0.5))
        self.assertFalse(gone(self.state / "review", within=0))

    def test_lock_is_free_once_the_supervisor_has_ended_the_review(self):
        import fcntl
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process, hold = self.supervise(self.busy("review"), keep=(lock.fileno(),))
        started(self.state / "review")
        self.let_go(hold)
        process.communicate(timeout=20)
        self.assertTrue(gone(self.state / "lock", within=2))
        self.assertTrue(gone(self.state / "review", within=0))  # Not before the review was gone.


class SupervisedTests(unittest.TestCase):
    """How the poller runs a review under the supervisor."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def busy(self, name="review"):
        return [sys.executable, "-c", BUSY, str(self.state / name)]

    def test_poller_reads_what_the_review_printed(self):
        self.assertEqual(poll.supervised([sys.executable, "-c", "print('report')"], cwd=self.state), b"report\n")

    def test_review_is_started_without_the_pollers_input(self):
        probe = "import os, sys; print(os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev, sys.stdin.read() == '')"
        self.assertEqual(poll.supervised([sys.executable, "-c", probe]), b"True True\n")

    def test_review_past_its_time_is_ended_and_reported_as_failed(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/api", requester_ids=[7],
                                    checkout=str(self.state)))
        with patch("cursor_pr.poll.REVIEW_SECONDS", 0.5), \
                patch("cursor_pr.poll.supervised", side_effect=lambda argv, **options: supervised(self.busy())):
            self.assertEqual(run_review(project, 3, self.state), "failed")
        self.assertTrue(gone(self.state / "review"))

    def supervisor_that(self, name, then):
        # In place of the supervisor: one that starts the review and then does this.
        script = self.state / f"{name}.py"
        script.write_text("import os, signal, subprocess, sys, time\n"
                          f"subprocess.Popen([sys.executable, '-c', {BUSY!r}, sys.argv[-1]])\n"
                          "while not os.path.exists(sys.argv[-1] + '.ready'): time.sleep(0.02)\n" + then + "\n")
        return patch("cursor_pr.poll.SUPERVISOR", script)

    def test_poller_ends_the_review_itself_when_the_supervisor_is_stuck(self):
        with self.supervisor_that("stuck", "time.sleep(120)"), patch("cursor_pr.poll.REVIEW_SECONDS", 0.5), \
                patch("cursor_pr.poll.STOP_SECONDS", 0.5):
            began = time.monotonic()
            self.assertIsNone(poll.supervised([str(self.state / "review")]))
        self.assertLess(time.monotonic() - began, 10)
        self.assertTrue(gone(self.state / "review", within=5))

    def test_poller_notices_at_once_when_the_supervisor_alone_is_killed(self):
        # Not only when the review's time is up: until then the review would run with nobody to end it.
        with self.supervisor_that("killed", "os.kill(os.getpid(), signal.SIGKILL)"), \
                patch("cursor_pr.poll.DRAIN_SECONDS", 0.3):
            began = time.monotonic()
            self.assertEqual(poll.supervised([str(self.state / "review")]), b"")
        self.assertLess(time.monotonic() - began, 10)  # Against the half hour the review is allowed.
        # Signalled before the poller goes on. A process that is not the poller's own cannot be
        # waited for, so its end follows a moment later.
        self.assertTrue(gone(self.state / "review", within=5))

    def test_command_that_keeps_writing_after_the_supervisor_is_killed_does_not_hold_the_queue(self):
        # It is in the group, so the poller ends it. Until then its output must not put that off.
        chatty = "import sys\nwhile True: sys.stdout.write('x' * 4096); sys.stdout.flush()\n"
        script = self.state / "killed.py"
        script.write_text("import os, signal, subprocess, sys, time\n"
                          f"subprocess.Popen([sys.executable, '-c', {chatty!r}])\n"
                          "time.sleep(0.5)\nos.kill(os.getpid(), signal.SIGKILL)\n")
        with patch("cursor_pr.poll.SUPERVISOR", script), patch("cursor_pr.poll.DRAIN_SECONDS", 0.3):
            began = time.monotonic()
            printed = poll.supervised(["unused"])
        self.assertLess(time.monotonic() - began, 10)  # Against the half hour the review is allowed.
        self.assertTrue(printed.startswith(b"x"))

    def test_command_that_left_the_group_with_the_report_pipe_does_not_hold_the_queue(self):
        daemon = self.state / "daemon"
        release = self.state / "release-daemon"
        review = ("import subprocess, sys\n"
                  f"subprocess.Popen([sys.executable, '-c', {BUSY!r}, *sys.argv[1:]], start_new_session=True)\n"
                  "import os, time\nwhile not os.path.exists(sys.argv[1] + '.ready'): time.sleep(0.02)\n"
                  "print('report')\n")

        def end_daemon():  # The test lets this holder exit after checking the poller's report.
            release.touch()
            self.assertTrue(gone(daemon, within=5))

        self.addCleanup(end_daemon)
        with patch("cursor_pr.poll.DRAIN_SECONDS", 0.3):
            began = time.monotonic()
            self.assertEqual(poll.supervised([sys.executable, "-c", review, str(daemon), str(release)]), b"report\n")
        self.assertLess(time.monotonic() - began, 10)

    def test_poller_ends_the_group_while_the_supervisor_still_has_its_number(self):
        # Once the poller has waited for the supervisor, the number may be another process's, and
        # ending "the group" would end a stranger's. So the group is ended first, in every case.
        cases = {"ended": "raise SystemExit(0)", "killed": "os.kill(os.getpid(), signal.SIGKILL)", "stuck": "time.sleep(120)"}
        for name, then in cases.items():
            with self.subTest(supervisor=name):
                script = self.state / f"{name}.py"
                script.write_text("import os, signal, time\n" + then + "\n")
                seen = []

                def ended_group(number, how, kill=os.killpg):
                    try:
                        os.kill(number, 0)  # Succeeds for a process that has ended and not been waited for.
                        seen.append("its own")
                    except ProcessLookupError:
                        seen.append("given up")
                    return kill(number, how)

                with patch("cursor_pr.poll.SUPERVISOR", script), patch("cursor_pr.poll.REVIEW_SECONDS", 0.3), \
                        patch("cursor_pr.poll.STOP_SECONDS", 0.3), patch("cursor_pr.poll.DRAIN_SECONDS", 0.1), \
                        patch("cursor_pr.poll.os.killpg", side_effect=ended_group):
                    poll.supervised(["unused"])
                self.assertEqual(seen, ["its own"])

    def test_interrupted_poller_ends_the_review_before_it_goes_on(self):
        def interrupt(*args):
            started(self.state / "review")
            raise KeyboardInterrupt

        with patch("cursor_pr.poll.read_report", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            poll.supervised(self.busy())
        self.assertTrue(gone(self.state / "review", within=0))  # Already ended when the interrupt gets out.

    def test_timed_out_review_is_logged(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/api", requester_ids=[7],
                                    checkout=str(self.state)))
        with patch("cursor_pr.poll.supervised", return_value=None), \
                self.assertLogs("cursor_pr.poll", level="WARNING") as logged:
            self.assertEqual(run_review(project, 3, self.state, comment=81), "failed")
        self.assertIn("Review acme/api#3 did not end within", logged.output[0])


class InstanceLockTests(Offline):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        (self.state / "projects.json").write_text("{}")
        patcher = patch("sys.argv", ["cursor-review-poll", "--state-dir", str(self.state)])
        patcher.start()
        self.addCleanup(patcher.stop)

    def holder(self):
        return subprocess.run([sys.executable, "-c", HOLDER, str(self.state)], capture_output=True, text=True)

    def test_poller_started_while_the_last_review_is_still_being_ended_waits_for_the_lock(self):
        with instance_lock(self.state, wait=0):
            waiting = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.state), "15"], stderr=subprocess.PIPE, text=True)
            self.addCleanup(waiting.kill)
            time.sleep(0.5)
            self.assertIsNone(waiting.poll())  # Not refused at once.
        _, err = waiting.communicate(timeout=20)
        self.assertEqual((waiting.returncode, err), (0, ""))

    def test_second_poller_on_the_same_state_directory_is_refused(self):
        patcher = patch("cursor_pr.poll.LOCK_WAIT_SECONDS", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)
        with instance_lock(self.state):
            other = self.holder()  # Another process gets the same answer.
            self.assertNotEqual(other.returncode, 0)
            self.assertIn("BlockingIOError", other.stderr)
            with patch("cursor_pr.poll.ConfigurationWatch") as watch, \
                 patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit) as stopped:
                main()
        self.assertEqual(stopped.exception.code, 2)
        self.assertEqual(err.getvalue(), "Another poller is already running on this state volume.\n")
        watch.assert_not_called()  # Refused before setup, credentials or the queue are touched.
        self.assertEqual(self.holder().returncode, 0)

    def test_lock_that_cannot_be_taken_stops_the_poller_with_its_reason(self):
        for reason in (OSError(errno.ENOLCK, "No locks available"), PermissionError(errno.EACCES, "Permission denied")):
            with self.subTest(reason=reason), patch("cursor_pr.poll.fcntl.flock", side_effect=reason), \
                    patch("cursor_pr.poll.ConfigurationWatch") as watch, \
                    patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit) as stopped:
                main()
            self.assertEqual(stopped.exception.code, 2)
            self.assertEqual(err.getvalue(), f"Polling lock: {reason}\n")
            watch.assert_not_called()

    def test_review_does_not_outlive_a_poller_that_is_killed(self):
        poller = subprocess.Popen([sys.executable, "-c", POLLER, str(self.state)], stderr=subprocess.PIPE, text=True)
        self.addCleanup(poller.kill)
        started(self.state / "review")
        self.assertIn("BlockingIOError", self.holder().stderr)
        poller.kill()  # Only the poller. Nothing tells the review or its supervisor.
        poller.wait()
        self.assertTrue(gone(self.state / "review"))  # The review was ended,
        deadline = time.monotonic() + 15
        while "BlockingIOError" in (other := self.holder()).stderr and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(other.returncode, 0, other.stderr)  # and only then was the lock free again.

    def test_lock_is_held_while_polling_and_released_on_exit(self):
        opened = []

        def cycle(projects, state, jobs, since, *args, **kwargs):
            self.assertIn("BlockingIOError", self.holder().stderr)
            opened.append(jobs.path)

        poller(self.state, cycle=cycle)
        self.assertEqual(opened, [self.state.resolve() / "requests.sqlite3"])
        self.assertEqual(self.holder().returncode, 0)
        self.assertEqual((self.state / ".poller.lock").stat().st_mode & 0o777, 0o600)


class ReadScheduleTests(Offline):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.gh = project_from(dict(provider="github", url="https://github.com/acme/github", requester_ids=[7],
                                    checkout=tmp.name))
        self.open, self.threads, self.partial, self.reads, self.reviews = [3], {3: [comment(81)]}, set(), [], []
        self.now = [START]
        self.capped = False
        self.start(patch("cursor_pr.discovery.time")).time.side_effect = lambda: self.now[0]
        self.start(patch("cursor_pr.discovery.run_forge", side_effect=self.forge))
        self.jobs = Jobs(self.state)
        self.since = {self.gh.key: datetime(2026, 1, 1, tzinfo=timezone.utc)}

    def forge(self, verb, project, *, numbers=(), timeout=45):
        if verb == "open":
            return dict(numbers=list(self.open), capped=self.capped)
        self.assertEqual(verb, "comments")
        wanted = list(numbers)
        self.reads.append(wanted)
        return dict(partial=[number for number in wanted if number in self.partial], items=[
            dict(number=number, comments=self.threads[number]) for number in wanted if number not in self.partial])

    def tick(self, seconds=120):
        """Run one cycle `seconds` after the previous one; return the changes it asked to read."""
        self.now[0] += seconds
        self.reads.clear()
        cycle({self.gh.key: self.gh}, self.state, self.jobs, self.since,
              lambda project, number, state: self.reviews.append((self.now[0] - START, number)) or "reviewed",
              idle=(120, 900))
        return [number for wanted in self.reads for number in wanted]

    def schedule(self):
        with closing(sqlite3.connect(self.state / "requests.sqlite3")) as db:
            return db.execute("SELECT number, comments, wait, seen - ? FROM schedule ORDER BY number", (START,)).fetchall()

    def test_quiet_change_is_read_less_often_and_never_waits_more_than_the_cap(self):
        self.assertEqual(self.tick(0), [3])  # A change seen for the first time is read at once.
        read_at = [0]
        for _ in range(30):
            if self.tick():
                read_at.append(self.now[0] - START)
        self.assertEqual(read_at, [0, 120, 360, 840, 1800, 2760])  # 120, 240, 480, then 900 seconds.
        self.assertLessEqual(max(b - a for a, b in zip(read_at, read_at[1:])), 900 + 120)
        self.assertEqual(self.schedule(), [(3, 1, 900, 2760)])

    def test_new_comments_return_the_change_to_the_poll_interval(self):
        self.tick(0)
        for _ in range(3):
            self.tick()  # Read at 0, 120 and 360; the wait is now 480.
        self.assertEqual(self.tick(), [])
        self.threads[3].append(comment(82))
        self.assertEqual(self.tick(), [])  # 600: nothing says this change changed, so it waits until 840.
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(), [3])
        self.assertEqual(self.schedule(), [(3, 2, 120, 840)])
        self.assertEqual(self.tick(), [3])
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(), [3])

    def test_request_on_a_quiet_change_is_found_at_its_next_due_read(self):
        self.tick(0)
        for _ in range(7):
            self.tick()  # Read at 0, 120, 360 and 840; the next is due at 1740.
        self.threads[3].append(comment(90, "/review") | dict(url=self.gh.change_url(3) + "#issuecomment-90"))
        posted = self.now[0] - START
        for _ in range(9):
            self.tick()
        self.assertEqual(self.reviews, [(1800, 3)])
        self.assertLessEqual(self.reviews[0][0] - posted, 900 + 120)

    def test_restart_keeps_the_schedule(self):
        self.tick(0)
        self.tick()  # Read at 0 and 120; the next read is due at 360.
        self.jobs = Jobs(self.state)  # A new poller process on the same state volume.
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(), [3])

    def test_request_found_in_a_partial_read_returns_its_change_to_the_poll_interval(self):
        self.open, self.threads = [3, 4], {3: [comment(81), comment(82)], 4: [comment(83)]}
        self.tick(0)
        self.tick()  # Read at 0 and 120; the wait is now 240 and the next read is due at 360.
        self.tick()
        # A request takes the place of the older comment: as many comments as before, and the same newest one.
        self.threads[3][0] = comment(60, "/review") | dict(url=self.gh.change_url(3) + "#issuecomment-60")
        self.partial = {4}
        with self.assertLogs("cursor_pr.discovery", level="WARNING"):
            self.assertEqual(self.tick(), [3, 4])  # 360: only 3 comes back, with the request.
        self.assertEqual(self.reviews, [(360, 3)])
        self.assertEqual(self.schedule()[0], (3, 2, 120, 360))
        self.partial = set()
        self.assertEqual(self.tick(), [3, 4])  # 480: the request is known by now and the conversation looks unchanged.
        self.assertEqual(self.schedule()[0], (3, 2, 240, 480))  # Twice the poll interval, not twice the old wait.

    def test_partial_read_does_not_advance_the_schedule(self):
        self.open, self.threads = [3, 4], {3: [comment(81)], 4: [comment(82)]}
        self.assertEqual(self.tick(0), [3, 4])
        self.partial = {4}
        with self.assertLogs("cursor_pr.discovery", level="WARNING"):
            self.assertEqual(self.tick(), [3, 4])  # Asked for again at 120; only 3 comes back.
        self.threads[4].append(comment(90, "/review") | dict(url=self.gh.change_url(4) + "#issuecomment-90"))
        self.partial = set()
        self.assertEqual(self.tick(), [3, 4])  # Both are due at 240, so the partial read advanced nothing.
        self.assertEqual(self.reviews, [(240, 4)])
        self.open.append(5)
        self.threads[5] = []
        self.partial = {5}
        with self.assertLogs("cursor_pr.discovery", level="WARNING"):
            self.assertEqual(self.tick(), [4, 5])  # 360: 4 is back at the poll interval since it had a request;
            #                                      5 was never read completely, so it is asked for every cycle.
        with self.assertLogs("cursor_pr.discovery", level="WARNING"):
            self.assertEqual(self.tick(), [3, 4, 5])  # 480
        self.assertEqual(self.tick(), [3, 4, 5])  # 600: an incomplete batch holds back each change in it.
        self.assertEqual([row[0] for row in self.schedule()], [3, 4])
        self.partial, self.open = set(), [4, 5]
        self.assertEqual(self.tick(), [4, 5])  # 720
        self.assertEqual([row[0] for row in self.schedule()], [4, 5])  # A closed change is forgotten.
        self.assertEqual(sorted(number for _, number in self.jobs.read), [4, 5])  # Also in memory.

    def test_one_batch_of_reads_is_kept_in_one_transaction(self):
        self.open = list(range(3, 23))
        self.threads = {number: [comment(100 + number)] for number in self.open}
        batches = []
        with patch.object(Jobs, "observed", autospec=True,
                          side_effect=lambda jobs, project, changes, *rest: batches.append(len(changes))):
            self.tick(0)
        self.assertEqual((sum(batches), len(batches)), (20, len(self.reads)))  # One write per read, not per change.
        self.tick(0)
        self.assertEqual([row[:3] for row in self.schedule()], [(number, 1, 120) for number in self.open])

    def test_clock_set_back_does_not_make_a_change_wait_longer_than_it_was_given(self):
        steady = [5000.0]
        self.start(patch("cursor_pr.poll.time.monotonic", side_effect=lambda: steady[0]))
        self.tick(0)
        steady[0] += 120
        self.assertEqual(self.tick(), [3])  # Quiet: it now waits 240 seconds.
        # 200 seconds pass, and the wall clock is set back by 150 of them.
        steady[0] += 200
        self.assertEqual(self.tick(50), [])
        # By the wall clock 190 seconds are still to go. By the steady one the 240 are over in 40.
        steady[0] += 40
        self.assertEqual(self.tick(40), [3])
        # After a restart there is only the wall clock, as before.
        self.jobs = Jobs(self.state)
        steady[0] += 10_000
        self.assertEqual(self.tick(60), [])

    def test_cycle_logs_how_many_changes_it_read_and_how_many_it_skipped(self):
        self.open = [3, 4, 5]
        self.threads = {number: [comment(number)] for number in self.open}
        self.assertEqual(self.tick(0), [3, 4, 5])
        with self.assertLogs("cursor_pr.poll", level="INFO") as logged:
            self.tick()
        self.assertEqual(logged.output, ["INFO:cursor_pr.poll:Read the comments of 3 open changes; "
                                         "0 quiet ones are due in a later cycle"])
        with self.assertLogs("cursor_pr.poll", level="INFO") as logged:
            self.assertEqual(self.tick(), [])
        self.assertEqual(logged.output, ["INFO:cursor_pr.poll:Read the comments of 0 open changes; "
                                         "3 quiet ones are due in a later cycle"])
        self.assertEqual(self.schedule()[-1][2:], (240, 120))

    def test_cycle_counts_only_returned_threads_and_open_waiting_changes(self):
        self.open = [3, 4, 5]
        self.threads = {number: [comment(number)] for number in self.open}
        self.tick(0)
        self.tick()  # All three changes now wait until 360.
        self.open = [4, 5, 6, 7]
        self.threads[6] = []
        self.partial = {7}
        with self.assertLogs("cursor_pr.poll", level="INFO") as logged:
            with self.assertLogs("cursor_pr.discovery", level="WARNING"):
                self.assertEqual(self.tick(), [6, 7])
        self.assertEqual(logged.output, ["INFO:cursor_pr.poll:Read the comments of 1 open changes; "
                                         "2 quiet ones are due in a later cycle"])

    def test_capped_open_change_list_does_not_discard_backoff(self):
        self.assertEqual(self.tick(0), [3])
        self.assertEqual(self.tick(), [3])  # Due next at 360.
        self.open, self.capped = [], True
        with self.assertLogs("cursor_pr.discovery", level="WARNING"):
            self.assertEqual(self.tick(60), [])
        self.assertEqual(self.schedule(), [(3, 1, 240, 120)])
        self.open, self.capped = [3], False
        self.assertEqual(self.tick(60), [])
        self.assertEqual(self.tick(), [3])

    def test_setting_disables_itself_at_the_poll_interval(self):
        for value, idle in (("900", (120, 900)), ("120", None), ("60", None)):
            with self.subTest(value=value):
                self.assertEqual(poller(self.state, env={"REVIEW_POLL_SECONDS": "120", "REVIEW_POLL_IDLE_MAX_SECONDS": value})
                                 .call_args.kwargs["idle"], idle)

    def test_schedule_saved_before_the_setting_was_turned_off_is_not_found_when_it_is_back_on(self):
        self.tick(0)
        self.tick()
        self.assertEqual(self.schedule(), [(3, 1, 240, 120)])
        poller(self.state, env={"REVIEW_POLL_SECONDS": "120", "REVIEW_POLL_IDLE_MAX_SECONDS": "900"})
        self.assertEqual(self.schedule(), [(3, 1, 240, 120)])  # Kept across a restart with it on.
        poller(self.state, env={"REVIEW_POLL_SECONDS": "120", "REVIEW_POLL_IDLE_MAX_SECONDS": "120"})
        self.assertEqual(self.schedule(), [])
        # A request made while every change was read each cycle is not behind an old wait afterwards.
        self.assertEqual(self.tick(60), [3])

    def test_setting_that_is_no_time_is_refused_at_startup(self):
        for value in ("0", "-5", "soon", "31536001", str(10**19)):
            with self.subTest(value=value), patch.dict(os.environ, {"REVIEW_POLL_IDLE_MAX_SECONDS": value}), \
                 patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit) as stopped:
                poller(self.state, env={"REVIEW_POLL_SECONDS": "120"})
            self.assertEqual(stopped.exception.code, 2)
            self.assertEqual(err.getvalue(), "Polling configuration: REVIEW_POLL_IDLE_MAX_SECONDS must be an integer "
                                             "from 1 to 31536000\n")

    def test_poll_interval_longer_than_a_year_is_refused_at_startup(self):
        # Accepted, it would overflow the first sleep (`OverflowError: timestamp too large`) and the schedule's SQLite row.
        for value in ("31536001", str(10**10), str(10**19), "9" * 5000):
            with self.subTest(value=value), patch("sys.stderr", new_callable=io.StringIO) as err, \
                 self.assertRaises(SystemExit) as stopped:
                poller(self.state, env={"REVIEW_POLL_SECONDS": value})
            self.assertEqual(stopped.exception.code, 2)
            self.assertEqual(err.getvalue(), "Polling configuration: REVIEW_POLL_SECONDS must be an integer from 1 to 31536000\n")
        self.assertTrue(poller(self.state, env={"REVIEW_POLL_SECONDS": "31536000"}).called)

    def test_shepherd_token_ceiling_beyond_sqlite_is_refused_at_startup(self):
        with tempfile.TemporaryDirectory() as shepherd, patch("sys.stderr", new_callable=io.StringIO) as err, \
             self.assertRaises(SystemExit) as stopped:
            poller(self.state, env={"REVIEW_POLL_SECONDS": "120", "SHEPHERD_STATE_DIR": shepherd,
                                    "SHEPHERD_MAX_INPUT_TOKENS": str(2**63)})
        self.assertEqual(stopped.exception.code, 2)
        self.assertEqual(err.getvalue(), f"Polling configuration: SHEPHERD_MAX_INPUT_TOKENS must be an integer from 1 to {2**63 - 1}\n")

    def test_poller_handoff_and_worker_agree_on_the_shepherd_ceiling_at_its_bound(self):
        # With SHEPHERD_MAX_INPUT_TOKENS unset the ceiling is five review budgets, capped at MAX_TOKENS.
        # All three services start with it, and with the same value.
        from cursor_pr import config, shepherd_handoff, shepherd_worker

        class Reached(Exception):
            pass

        for base, ceiling in ((6000, 30000), (config.MAX_TOKENS // 5 + 1, config.MAX_TOKENS),
                              (config.MAX_TOKENS, config.MAX_TOKENS)):
            seen = []

            def spy(budget):
                seen.append(config.shepherd_input_tokens(budget))
                return seen[-1]

            with self.subTest(base=base), tempfile.TemporaryDirectory() as shepherd, \
                 patch.dict(os.environ, {"REVIEW_MAX_INPUT_TOKENS": str(base), "SHEPHERD_STATE_DIR": shepherd}):
                os.environ.pop("SHEPHERD_MAX_INPUT_TOKENS", None)
                with patch("cursor_pr.poll.shepherd_input_tokens", side_effect=spy):
                    self.assertTrue(poller(self.state, base=base, env={"REVIEW_POLL_SECONDS": "120"}).called)
                row = dict(provider="github", url="https://github.com/org/repo", requester_ids=[7])
                with patch.dict(os.environ, {"REVIEW_PROJECTS": json.dumps([row])}), \
                     patch.object(shepherd_handoff, "ShepherdQueue"), \
                     patch.object(shepherd_handoff, "Service", wraps=shepherd_handoff.Service) as service, \
                     patch.object(shepherd_handoff.ssl, "SSLContext", side_effect=Reached), self.assertRaises(Reached):
                    shepherd_handoff.main()
                seen.append(service.call_args.args[3])
                token = Path(shepherd, "token")
                token.write_text("unused")
                with patch.dict(os.environ, {"SHEPHERD_PROJECT": "p", "SHEPHERD_BRANCH_PREFIX": "work/",
                                             "SHEPHERD_TOKEN_FILE": str(token)}), \
                     patch("sys.argv", ["shepherd_worker", "--once"]), \
                     patch.object(shepherd_worker, "private_directory", return_value=Path(shepherd)), \
                     patch.object(shepherd_worker, "load_config", return_value={"p": Mock()}), \
                     patch.object(shepherd_worker, "max_input_tokens", return_value=base), \
                     patch.object(shepherd_worker, "shepherd_input_tokens", side_effect=spy), \
                     patch.object(shepherd_worker, "validate_token", side_effect=Reached), self.assertRaises(Reached):
                    shepherd_worker.main()
                self.assertEqual(seen, [ceiling] * 3)

    def test_monthly_allowance_that_is_not_a_positive_integer_is_refused_at_startup(self):
        for value in ("1e6", "0", "-5", "", str(2**63)):
            with self.subTest(value=value):
                with patch.dict(os.environ, {"REVIEW_MONTHLY_INPUT_TOKENS": value}), \
                     patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit) as stopped:
                    poller(self.state, env={"REVIEW_POLL_SECONDS": "120"})
                self.assertEqual(stopped.exception.code, 2)
                self.assertEqual(err.getvalue(), "Polling configuration: REVIEW_MONTHLY_INPUT_TOKENS must be "
                                                 f"an integer from 1 to {2**63 - 1}\n")

    def test_valid_monthly_allowance_starts_the_poller(self):
        self.assertTrue(poller(self.state, env={"REVIEW_POLL_SECONDS": "120",
                                                "REVIEW_MONTHLY_INPUT_TOKENS": "1000000"}).called)


if __name__ == "__main__":
    unittest.main()
