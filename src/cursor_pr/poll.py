"""Poll configured forges and process explicit review requests serially."""
import argparse
import fcntl
from bisect import bisect_right
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
from operator import itemgetter
import os
from pathlib import Path
import selectors
import signal
import sqlite3
import subprocess
import sys
import re
import threading
import time

from .config import FINDINGS_SETTINGS, MAX_INTERVAL_SECONDS, integer_setting, load_config, shepherd_input_tokens
from .shepherd_evidence import diagnostic_finding, model_finding
from .shepherd_recheck import policy as recheck_policy, review_parameters
from .source import valid_sha
from .shepherd_queue import ShepherdQueue
from .shepherd_settings import SettingsUnavailable, locked_settings
from .f1 import deadline as f1_deadline
from .credentials import SETUP_INPUTS, forge_credentials
from .discovery import (auto_preference_commands, discover_automatic, f1_enabled, poll_project, refresh_auto_preferences,
                        refresh_shepherd_commands, retry_command, writer_reads)
from . import discovery, trusted
from .forge_status import review_outcome
from .manager import ConfigurationWatch
from .source import receipt_state, replacement_receipt, valid_sha
from .login import auth_mode, ensure_session, login_directory
from .source import open_change, post_comment
from . import (acknowledge, auto_preferences, buildinfo, failures, history, monthly_budget, native_rerun,
               requester_access, setting_references, setup, providers)

log = logging.getLogger(__name__)

# How a restart settles a review it found running.
GIVEN_UP = "marked failed"
UNRECORDED = "marked failed, the head it started at was not recorded"

# The longest a review may run. Its waits on the forge, the model and the scanners have timeouts of
# their own. This is for one that hangs anyway.
REVIEW_SECONDS = 1800
# How long the supervisor is given to end a review before the poller stops waiting for it.
STOP_SECONDS = 30
# How long what a review printed is still read for once its supervisor has ended.
DRAIN_SECONDS = 2
# How long a poller waits for the lock at its start. A poller that was just stopped leaves the lock
# with its review's supervisor for the few seconds that takes to end the review.
LOCK_WAIT_SECONDS = 15
SUPERVISOR = Path(__file__).with_name("supervise.py")

# Operational failures of the poller's own forge reads, logged at most once a period per project and cause.
LISTING = failures.Throttle()

# The instance lock's descriptor while this process holds it. A review's supervisor and the review
# inherit it, so the lock is not free again until a review that outlived its poller has been ended.
lock_fd = None


class Jobs:
    """The request queue. A request's row is all that is kept about it: its status, how often it was
    started, and the head its review resolved. The review child writes the head and the final status
    to the row itself, each in one transaction, so no restart finds them disagreeing."""

    def __init__(self, state):
        self.shepherd = None
        self.shepherd_directory = None
        self.path = state / "requests.sqlite3"
        # When this process last read each change, by the steady clock. Not kept across a restart,
        # after which the saved wall-clock times are all there is.
        self.read = {}
        self.automatic_cursor = {}
        self.automatic_project_cursor = ""
        self.deferred_preference_cursor = ("", 0)
        self.deferred_note_cursors = {}
        self.closure_cursor = {}
        self.closure_project_cursor = ""
        self.closure_pending = {}  # Project key: missing changes whose closure waits for a state read.
        self.confirmed_open = {}  # (project, number): when a missing change's read last kept it open.
        # The writer authorization queue: when each (project, change, author) was last attempted, or
        # first seen, by a counter that only grows.
        self.read_order = {}
        self.read_turns = 0
        settled, receipts = [], []
        with closing(sqlite3.connect(self.path)) as db, db:
            # One transaction for the schema and the recovery: sqlite3 opens none for DDL by itself,
            # and a poller that stops halfway must leave nothing behind.
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, head TEXT NOT NULL DEFAULT '',
                prepared TEXT, requester INTEGER, writer_recheck_deferred INTEGER NOT NULL DEFAULT 0,
                fallback_head TEXT, fallback_status TEXT, replaced_head TEXT,
                PRIMARY KEY(project, number, comment))""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(requests)")}
            if "attempts" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "head" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN head TEXT NOT NULL DEFAULT ''")
                # A version that kept no head left these running. They may have published at a head
                # nobody recorded, so they cannot be repeated safely.
                settled += [(row, "failed", UNRECORDED) for row in db.execute(
                    "SELECT project, number, comment FROM requests WHERE status='started'").fetchall()]
                db.execute("UPDATE requests SET status='failed' WHERE status='started'")
            if "prepared" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN prepared TEXT")
            if "requester" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN requester INTEGER")
            if "writer_recheck_deferred" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN writer_recheck_deferred INTEGER NOT NULL DEFAULT 0")
            for column in ("fallback_head", "fallback_status", "replaced_head"):
                if column not in columns:
                    db.execute(f"ALTER TABLE requests ADD COLUMN {column} TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS automatic_review_attempts (
                project TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL,
                PRIMARY KEY(project, number, head))""")
            # Automatic reviews of a head that ended failed before recording an attempt, and when the last
            # one did. After AUTOMATIC_FAILURE_LIMIT failures the head waits AUTOMATIC_FAILURE_BACKOFF
            # seconds from its last failure before it is queued again; a new head starts its own count.
            db.execute("""CREATE TABLE IF NOT EXISTS automatic_review_failures (
                project TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, failures INTEGER NOT NULL,
                last_failed REAL NOT NULL DEFAULT 0, PRIMARY KEY(project, number, head))""")
            if "last_failed" not in {row[1] for row in db.execute("PRAGMA table_info(automatic_review_failures)")}:
                db.execute("ALTER TABLE automatic_review_failures ADD COLUMN last_failed REAL NOT NULL DEFAULT 0")
            failures.ensure_schema(db)
            db.execute(auto_preferences.SCHEMA)
            db.execute(auto_preferences.CLOSURES)
            db.execute(auto_preferences.UNVERIFIED)
            unverified_columns = {row[1] for row in db.execute("PRAGMA table_info(automatic_review_unverified)")}
            if "tries" not in unverified_columns:
                db.execute("ALTER TABLE automatic_review_unverified ADD COLUMN tries INTEGER NOT NULL DEFAULT 0")
            if "listed" not in unverified_columns:
                db.execute("ALTER TABLE automatic_review_unverified ADD COLUMN listed REAL")
            if "status" not in unverified_columns:
                # Rows from before the upgrade keep a NULL kind: a closure settles them as it used to.
                db.execute("ALTER TABLE automatic_review_unverified ADD COLUMN status INTEGER")
            db.execute(self.TIERS)
            # End an interrupted automatic dispatch. Discovery may queue it again only if it
            # never recorded a potential model call or summary write in the attempt history. The
            # interruption counts as a failure of that head, so one that keeps stopping the poller is bounded.
            db.execute("""INSERT INTO automatic_review_failures (project, number, head, failures, last_failed)
                SELECT project, number, head, 1, ?1 FROM requests r WHERE comment=0 AND status='started'
                AND head IS NOT NULL AND head!='' AND NOT EXISTS(SELECT 1 FROM automatic_review_attempts a
                    WHERE a.project=r.project AND a.number=r.number AND a.head=r.head)
                ON CONFLICT(project, number, head) DO UPDATE SET failures=failures+1, last_failed=?1""",
                       (time.time(),))
            db.execute("""UPDATE requests SET status='failed', prepared=NULL
                WHERE comment=0 AND status='started'""")
            db.execute("""CREATE TABLE IF NOT EXISTS activations (
                project TEXT PRIMARY KEY, since TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS schedule (
                project TEXT NOT NULL, number INTEGER NOT NULL, comments INTEGER NOT NULL, newest TEXT NOT NULL,
                wait INTEGER NOT NULL, seen REAL NOT NULL, PRIMARY KEY(project, number))""")
            upgraded = db.execute("SELECT 1 FROM sqlite_master WHERE name='acknowledgements'").fetchone() is None
            db.execute("""CREATE TABLE IF NOT EXISTS acknowledgements (
                project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL,
                notice_sent INTEGER NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0, cleared INTEGER NOT NULL DEFAULT 0,
                notice_tries INTEGER NOT NULL DEFAULT 0, notice_retry_at REAL NOT NULL DEFAULT 0,
                thanked INTEGER NOT NULL DEFAULT 0, thanked_tries INTEGER NOT NULL DEFAULT 0,
                thanked_retry_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(project, number, comment))""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(acknowledgements)")}
            for column, kind in (("tries", "INTEGER"), ("retry_at", "REAL"), ("cleared", "INTEGER"),
                                 ("notice_tries", "INTEGER"), ("notice_retry_at", "REAL"),
                                 ("thanked", "INTEGER"), ("thanked_tries", "INTEGER"), ("thanked_retry_at", "REAL")):
                if column not in columns:
                    db.execute(f"ALTER TABLE acknowledgements ADD COLUMN {column} {kind} NOT NULL DEFAULT 0")
            db.execute(self.TIERS)
            if upgraded:
                # Requests a version without acknowledgements left waiting. With a record, they are
                # marked and, when one fails, reported like any other.
                db.execute("""INSERT INTO acknowledgements (project, number, comment)
                    SELECT project, number, comment FROM requests WHERE comment>0 AND status IN ('queued','started')""")
            # Only the process holding the instance lock opens the queue, and a review child holds
            # that lock until it exits and settles its own row before it does. So a row still started
            # belongs to a review that was cut off. It runs once more, held to the head in its row if
            # it had resolved one. A request that keeps killing the poller must not loop.
            deferred = []
            for *job, attempts, attempted_head, prepared in db.execute("""SELECT project, number, comment,
                    attempts, head, prepared IS NOT NULL FROM requests WHERE status='started'""").fetchall():
                job = tuple(job)
                if self.resumable_replacement(db, job) is not None:
                    # Queued for its replay after this transaction, in one of its own, so that a queue
                    # refusing that write can neither undo the schema nor block the other requests.
                    deferred.append(job)
                    continue
                self.restart_row(db, job, attempts, attempted_head, prepared, settled, receipts)
            db.executemany("INSERT OR IGNORE INTO acknowledgements (project, number, comment) VALUES (?,?,?)",
                           [job for job, status, _ in settled if status == "failed" and job[2] > 0])
        for job in deferred:
            self.restart_replacement(job, settled, receipts)
        for receipt in receipts:
            self.clear_receipt(receipt)
        for job, status, reason in settled:
            if status == "failed":
                reason += f", a new {retry_command(self.tier(job))} retries it"
            log.warning("Review of %s #%d comment %d was interrupted by a restart; %s", *job, reason)

    def restart_row(self, db, job, attempts, attempted_head, prepared, settled, receipts, *, replay=True):
        """Settle or requeue one request that a restart found started."""
        # A confirmed replacement also gets one replay of its outstanding writes on its own head.
        if replay and (resumed := self.resume_replacement(db, job)) is not None:
            receipts.append(resumed)
            settled.append((job, "queued", "queued again to finish the writes of its replacement summary"))
            return
        # Give the first prepared review a chance to finish its outstanding writes on the same head.
        # A native rerun is not complete on its summary alone: it runs again or fails.
        recovered = self.recover_published(db, job) if job[2] > 0 and (attempts >= 2 or not prepared) else None
        if recovered is False:
            log.warning("Review of %s #%d comment %d stays started until the next restart (the queue changed no row)",
                        *job)
            return
        if recovered:
            status, head, receipt = recovered
            receipts.append(receipt)
            settled.append((job, status, f"kept its published summary at {head}"))
            return
        status, reason = ("failed", GIVEN_UP) if attempts >= 2 else ("queued", "queued again")
        if not db.execute("""UPDATE requests SET status=?, prepared=CASE WHEN ?='failed' THEN NULL ELSE prepared END
                WHERE project=? AND number=? AND comment=? AND status='started'""", (status, status, *job)).rowcount:
            # The queue ignored the write: the row stays started, with its receipt, for the next restart.
            log.warning("Review of %s #%d comment %d stays started until the next restart (the queue changed no row)",
                        *job)
            return
        settled.append((job, status, reason))
        if attempts >= 2:
            receipts.append(replacement_receipt(self.path.parent, job, attempted_head))

    def restart_replacement(self, job, settled, receipts):
        """Recover a confirmed replacement after the restart's own transaction: replay it once, else settle
        it from its confirmed summary as without a replay, else fail it. A queue that refuses all three
        leaves it started for the next restart and never stops the poller."""
        for replay in (True, False):
            done, cleared = [], []
            try:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("""SELECT attempts, head, prepared IS NOT NULL FROM requests
                        WHERE project=? AND number=? AND comment=? AND status='started'""", job).fetchone()
                    if row is not None:
                        # A refused replay settles in the same call, as a restart did without one.
                        self.restart_row(db, job, *row, done, cleared, replay=replay)
                        if any(status == "failed" for _, status, _ in done):
                            db.execute("INSERT OR IGNORE INTO acknowledgements (project, number, comment) "
                                       "VALUES (?,?,?)", job)
            except sqlite3.Error as err:
                log.warning("Review of %s #%d comment %d could not be recovered %s (%s)", *job,
                            "with its replay" if replay else "from its confirmed summary", type(err).__name__)
                continue
            settled.extend(done)
            receipts.extend(cleared)
            return
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                failed = db.execute("""UPDATE requests SET status='failed', prepared=NULL
                    WHERE project=? AND number=? AND comment=? AND status='started' RETURNING head""", job).fetchone()
                if failed is not None:
                    db.execute("INSERT OR IGNORE INTO acknowledgements (project, number, comment) VALUES (?,?,?)", job)
            if failed is not None:
                settled.append((job, "failed", GIVEN_UP))
                receipts.append(replacement_receipt(self.path.parent, job, failed[0]))
        except sqlite3.Error as err:
            log.warning("Review of %s #%d comment %d stays started until the next restart (%s)", *job,
                        type(err).__name__)

    def activated(self, project):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO activations VALUES (?,?)",
                       (project, datetime.now(timezone.utc).isoformat()))
            return datetime.fromisoformat(db.execute(
                "SELECT since FROM activations WHERE project=?", (project,)).fetchone()[0])

    def recorded(self, project, number, comment):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM requests WHERE project=? AND number=? AND comment=?",
                              (project, number, comment)).fetchone() is not None

    def enqueue(self, project, number, comment, status="queued", *, acknowledge=False, tier="regular", author=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            inserted = db.execute("""INSERT OR IGNORE INTO requests (project, number, comment, status, requester)
                                  VALUES (?,?,?,?,?)""", (project, number, comment, status, author))
            if inserted.rowcount:
                # A tier row left without its request, by an earlier version that stopped between the two
                # writes, is not this request's: the depth resolved now replaces it.
                db.execute("DELETE FROM tiers WHERE project=? AND number=? AND comment=?", (project, number, comment))
                if tier != "regular":
                    db.execute("INSERT INTO tiers VALUES (?,?,?,?)", (project, number, comment, tier))
            if acknowledge and inserted.rowcount:
                db.execute("INSERT INTO acknowledgements (project, number, comment) VALUES (?,?,?)",
                           (project, number, comment))

    def automatic_spent(self, project, number):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM automatic_review_attempts WHERE project=? AND number=?",
                              (project, number)).fetchone() is not None

    def auto_preference(self, project, number):
        with closing(sqlite3.connect(self.path)) as db:
            return auto_preferences.read(db, project, number)

    def auto_mode(self, project, number):
        with closing(sqlite3.connect(self.path)) as db:
            return auto_preferences.mode(db, project, number)

    # Missing changes whose state is read per cycle before their stored settings are dropped, and the
    # time those reads share. Each read can take its own five seconds.
    CLOSURE_READS = 8
    CLOSURE_SECONDS = 10
    CLOSURE_READ_MIN_SECONDS = 1
    CLOSURE_READ_SECONDS = 5
    # A change whose read showed it open, or could not be made, is read again only after this.
    CLOSURE_RECHECK_SECONDS = 600

    def subscribed_changes(self, project, numbers, complete=None, *, confirm=None):
        """Subscribed open changes. A complete listing also records closures: a missing change with a
        stored setting or a command still to verify waits for its own state read (confirm_closures),
        which confirm, when given, makes at once; the others close as listed."""
        open_numbers = set(numbers)
        if complete:
            self.deferred_note_cursors = {
                thread: comment for thread, comment in self.deferred_note_cursors.items()
                if thread[0] != project.key or thread[1] in open_numbers
            }
        if complete is not None:
            # A change any listing shows is open: a later disappearance starts its closure check afresh.
            for number in open_numbers:
                self.confirmed_open.pop((project.key, number), None)
            if project.key in self.closure_pending:
                self.closure_pending[project.key] = [n for n in self.closure_pending[project.key]
                                                     if n not in open_numbers]
        with closing(sqlite3.connect(self.path)) as db:
            if complete is not None:
                confirmed = None
                if complete:
                    candidates = auto_preferences.closure_candidates(db, project, open_numbers)
                    missing = sorted(auto_preferences.with_setting(db, project, candidates))
                    for key in [key for key in self.confirmed_open if key[0] == project.key and key[1] not in missing]:
                        del self.confirmed_open[key]  # Listed again, closed, or nothing left to keep.
                    self.closure_pending[project.key] = missing
                    confirmed = candidates - set(missing)
                auto_preferences.reconcile_open(db, project, open_numbers, complete, confirmed=confirmed)
            preferences = db.execute("""SELECT number, preference, actor FROM automatic_review_preferences
                                      WHERE project=?""", (project.key,)).fetchall()
        if complete and confirm is not None:
            self.confirm_closures({project.key: project}, lambda _project, number, **limit: confirm(number, **limit))
        return {number for number, preference, actor in preferences
                if number in open_numbers and preference == "subscribed" and actor in project.requesters}

    def confirm_closures(self, projects, confirm):
        """Read the state of missing changes that have something to lose, within one shared budget.

        confirm(project, number, timeout=...) is True for a closed change, False for an open one and None
        when it cannot tell. Projects and their changes rotate, so changes that can never be confirmed (a
        deleted merge request, say) cannot keep the others from their turn."""
        deadline = time.monotonic() + self.CLOSURE_SECONDS
        keys = sorted(key for key, pending in self.closure_pending.items() if pending and key in projects)
        offset = bisect_right(keys, self.closure_project_cursor)
        for key in keys[offset:] + keys[:offset]:
            project, pending = projects[key], self.closure_pending[key]
            start = bisect_right(pending, self.closure_cursor.get(key, 0))
            now = time.monotonic()
            due = [number for number in pending[start:] + pending[:start]
                   if self.confirmed_open.get((key, number), now - self.CLOSURE_RECHECK_SECONDS)
                   <= now - self.CLOSURE_RECHECK_SECONDS]
            for number in due[:self.CLOSURE_READS]:
                left = deadline - time.monotonic()
                if left < self.CLOSURE_READ_MIN_SECONDS:
                    return  # Too little time for a useful read: the change keeps its turn for the next cycle.
                self.closure_project_cursor = key
                self.closure_cursor[key] = number
                limit = min(self.CLOSURE_READ_SECONDS, left)
                closed = confirm(project, number, timeout=limit)
                if closed is True:
                    try:
                        with closing(sqlite3.connect(self.path)) as db:
                            auto_preferences.close_confirmed(db, project, {number})
                    except sqlite3.Error:
                        log.exception("Could not record the closure of %s #%d", key, number)
                        continue
                    pending.remove(number)
                elif closed is False or limit >= self.CLOSURE_READ_SECONDS:
                    # Open, or unreadable with a full read's time: wait before reading again. It keeps its
                    # setting meanwhile. A read the cycle's budget cut short is tried again next cycle.
                    self.confirmed_open[key, number] = time.monotonic()

    def reopened_changes(self, project, numbers):
        """Open changes whose reopened conversation has not been read yet, so automatic review waits on them."""
        with closing(sqlite3.connect(self.path)) as db:
            pending = {number for (number,) in db.execute("""SELECT number FROM automatic_review_conversations
                WHERE project=? AND is_open=1 AND needs_boundary=1""", (project.key,))}
        return pending & set(numbers)

    def enqueue_automatic(self, project, number, head, *, once):
        # Zero identifies the automatic slot; comment requests are positive forge comment IDs and
        # native check reruns negative. A head that failed AUTOMATIC_FAILURE_LIMIT times before
        # recording an attempt waits AUTOMATIC_FAILURE_BACKOFF seconds after each further failure, so a
        # repeating refusal cannot take the slot every cycle and a recovered forge still resumes it.
        # Preserve waiting rows, but give an eligible retry a new place at the tail. A waiting row takes
        # a new head in place, so a change pushed again keeps its turn.
        backoff = (project, number, head, once, AUTOMATIC_FAILURE_LIMIT, time.time() - AUTOMATIC_FAILURE_BACKOFF)
        with closing(sqlite3.connect(self.path)) as db, db:
            moved = db.execute("""UPDATE requests SET head=?3, attempts=0, prepared=NULL, fallback_head=NULL,
                fallback_status=NULL WHERE project=?1 AND number=?2 AND comment=0 AND status='queued' AND head!=?3
                AND NOT EXISTS(SELECT 1 FROM automatic_review_attempts WHERE project=?1 AND number=?2
                    AND (?4 OR head=?3))
                AND NOT EXISTS(SELECT 1 FROM automatic_review_failures WHERE project=?1 AND number=?2
                    AND head=?3 AND failures>=?5 AND last_failed>?6)""", backoff)
            if moved.rowcount:
                return
            db.execute("""INSERT OR REPLACE INTO requests(project, number, comment, status, head)
                SELECT ?1, ?2, 0, 'queued', ?3 WHERE NOT EXISTS(
                    SELECT 1 FROM automatic_review_attempts WHERE project=?1 AND number=?2 AND (?4 OR head=?3))
                AND NOT EXISTS(SELECT 1 FROM automatic_review_failures WHERE project=?1 AND number=?2
                    AND head=?3 AND failures>=?5 AND last_failed>?6)
                AND NOT EXISTS(SELECT 1 FROM requests WHERE project=?1 AND number=?2 AND comment=0
                    AND (status='started' OR (status='queued' AND head=?3)))""", backoff)

    def automatic_failed(self, project, number, head):
        """Count a failure of an automatic review that recorded no attempt; return the count."""
        with closing(sqlite3.connect(self.path)) as db, db:
            if db.execute("SELECT 1 FROM automatic_review_attempts WHERE project=? AND number=? AND head=?",
                          (project, number, head)).fetchone():
                return 0  # The attempt already keeps this head from being queued again.
            # Only the change's current head is worth a count: the older ones are never queued again.
            db.execute("DELETE FROM automatic_review_failures WHERE project=? AND number=? AND head!=?",
                       (project, number, head))
            return db.execute("""INSERT INTO automatic_review_failures (project, number, head, failures, last_failed)
                VALUES (?1,?2,?3,1,?4) ON CONFLICT(project, number, head) DO UPDATE SET failures=failures+1,
                last_failed=?4 RETURNING failures""", (project, number, head, time.time())).fetchone()[0]

    def automatic_pin(self, job):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT head FROM requests WHERE project=? AND number=? AND comment=?
                AND status='started'""", job).fetchone()[0]

    def next_read_turn(self):
        self.read_turns += 1
        return self.read_turns

    def queued_for(self, project, number, author):
        with closing(sqlite3.connect(self.path)) as db:
            return [(project, number, comment) for (comment,) in db.execute(
                """SELECT comment FROM requests WHERE project=? AND number=? AND requester=? AND status='queued'
                ORDER BY rowid""", (project, number, author))]

    def set_requester(self, job, author):
        """Record the author recovered for a queued row kept from before authors were stored."""
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute("""UPDATE requests SET requester=? WHERE project=? AND number=? AND comment=?
                AND status='queued' AND requester IS NULL""", (author, *job)).rowcount == 1

    def requester(self, job):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT requester FROM requests WHERE project=? AND number=? AND comment=?", job).fetchone()[0]

    def queued(self):
        """Queued comment requests. The automatic slot, comment zero, is dispatched by run_automatic."""
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT project, number, comment, requester FROM requests
                WHERE status='queued' AND comment<>0 ORDER BY rowid""").fetchall()

    def next(self, job=None, *, automatic=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if job is not None:
                started = db.execute("""UPDATE requests SET status='started', attempts=attempts+1
                    WHERE project=? AND number=? AND comment=? AND status='queued'
                    RETURNING project, number, comment""", job).fetchone()
            else:
                started = db.execute("""UPDATE requests SET status='started', attempts=attempts+1 WHERE rowid=(
                    SELECT rowid FROM requests WHERE status='queued' AND (?1 IS NULL OR (comment=0)=?1)
                    ORDER BY comment=0, rowid LIMIT 1)
                    RETURNING project, number, comment""", (automatic,)).fetchone()
            # An earlier attempt's failure is not why this one ends, and nothing needs clearing for that:
            # a category is read only under the attempt that wrote it.
            return started

    def failure(self, job):
        """The category the request's review failed with, or None when none was recorded or it cannot be
        read: a notice then has its generic text, and is never held back for it."""
        try:
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute("""SELECT request_failures.category FROM request_failures
                    JOIN requests USING (project, number, comment)
                    WHERE project=? AND number=? AND comment=?
                    AND request_failures.attempt=requests.attempts""", job).fetchone()
        except sqlite3.Error:
            log.warning("Could not read why %s #%d comment %d failed; its notice has the generic text", *job)
            return None
        return row[0] if row and row[0] in failures.PLAIN else None

    def retry_native_validation(self, jobs):
        # Keep these rows outside the dispatch loop until the next cycle. A request gets one
        # retry and shares the existing native attempt limit across interruptions and lookup failures.
        with closing(sqlite3.connect(self.path)) as db, db:
            abandoned = [job for job in jobs if db.execute(
                "SELECT 1 FROM requests WHERE project=? AND number=? AND comment=? AND status='started' AND attempts >= 2",
                job).fetchone()]
            db.executemany("""UPDATE requests SET status=CASE WHEN attempts < 2 THEN 'queued' ELSE 'failed' END,
                prepared=CASE WHEN attempts < 2 THEN prepared ELSE NULL END
                WHERE project=? AND number=? AND comment=? AND status='started'""", jobs)
        for key, number, comment in abandoned:
            log.warning("Native check rerun %d for %s #%d gave up after its repository lookup failed again; "
                        "a /review comment requests a fresh review", -comment, key, number)

    def pending(self, project, number):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM requests WHERE project=? AND number=? AND comment<>0 AND status IN ('queued','started')",
                              (project, number)).fetchone() is not None

    def waiting(self, project, numbers, now, cap, listing_complete):
        """Open changes whose saved read is not due yet. A change no longer open is forgotten."""
        numbers = set(numbers)
        with closing(sqlite3.connect(self.path)) as db, db:
            saved = {number: (wait, seen) for number, wait, seen in db.execute(
                "SELECT number, wait, seen FROM schedule WHERE project=?", (project,))}
            if listing_complete:
                db.executemany("DELETE FROM schedule WHERE project=? AND number=?",
                               [(project, number) for number in saved if number not in numbers])
                for key in [key for key in self.read if key[0] == project and key[1] not in numbers]:
                    del self.read[key]  # Forgotten with its row, or it would be kept for every change ever read.
        # A clock that moved back past the last read makes the saved times meaningless, so read now.
        # One that moved back less would make a change wait for longer than it was given, so a read
        # this process made is also due once that long has passed by its own steady clock.
        steady = time.monotonic()
        return {number for number, (wait, seen) in saved.items()
                if number in numbers and now >= seen and seen + min(wait, cap) > now
                and steady - self.read.get((project, number), steady) < min(wait, cap)}

    def forget_schedule(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM schedule")
        self.read.clear()

    def observed(self, project, changes, now, interval, cap):
        """Keep one complete read of each change, given as (number, comments, newest, active). A first look,
        new comments or a request read again after one interval; an unchanged conversation waits twice as
        long as before, never longer than the cap. One transaction for the batch: a first poll of a large
        project reads hundreds of changes, and a commit for each would hold the queued reviews back."""
        with closing(sqlite3.connect(self.path)) as db, db:
            for number, comments, newest, active in changes:
                previous = db.execute("SELECT comments, newest, wait FROM schedule WHERE project=? AND number=?",
                                      (project, number)).fetchone()
                quiet = previous is not None and not active and list(previous[:2]) == [comments, newest]
                db.execute("INSERT OR REPLACE INTO schedule VALUES (?,?,?,?,?,?)",
                           (project, number, comments, newest, min(previous[2] * 2, cap) if quiet else interval, now))
                self.read[project, number] = time.monotonic()

    # What a finished request owes the forge is up to three things, each with its own tries and its
    # own time of the next one: the marker's removal (cleared, tries, retry_at), the thumbs-up that
    # replaces it on a request that was answered (thanked, thanked_tries, thanked_retry_at), and after
    # a failure the notice (notice_sent, notice_tries, notice_retry_at).
    PARTS = {"cleared": ("tries", "retry_at"), "notice_sent": ("notice_tries", "notice_retry_at"),
             "thanked": ("thanked_tries", "thanked_retry_at")}
    # The requests that were not answered, and so owe no thumbs-up, as SQL literals for the queries below.
    UNANSWERED = ",".join("'%s'" % status for status in acknowledge.UNANSWERED)

    def unfinished_acknowledgements(self, now=None):
        """Finished requests that still owe the forge something; with a time, only those with a part due by then.
        A failure notice still due comes first, so that a pass over many thumbs-ups cannot put it off, then a
        request whose marker is still to be removed: a thumbs-up ahead of it would cost the removal its time."""
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT project, number, comment, status FROM requests JOIN acknowledgements
                USING (project, number, comment) WHERE status NOT IN ('queued','started')
                AND (?1 IS NULL OR (cleared=0 AND retry_at <= ?1)
                     OR (status='failed' AND notice_sent=0 AND notice_retry_at <= ?1)
                     OR (status NOT IN ({UNANSWERED}) AND cleared=1 AND thanked=0 AND thanked_retry_at <= ?1))
                ORDER BY status='failed' AND notice_sent=0 AND (?1 IS NULL OR notice_retry_at <= ?1) DESC,
                         cleared, requests.rowid""".format(
                        UNANSWERED=self.UNANSWERED),
                (now,)).fetchall()

    def owed(self, job):
        """The request's record as a dict of each part, its tries and its next time, or None when it has none."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""SELECT cleared, tries, retry_at, notice_sent, notice_tries, notice_retry_at,
                thanked, thanked_tries, thanked_retry_at
                FROM acknowledgements WHERE project=? AND number=? AND comment=?""", job).fetchone()
        return row and dict(zip(("cleared", "cleared_tries", "cleared_retry_at",
                                 "notice_sent", "notice_sent_tries", "notice_sent_retry_at",
                                 "thanked", "thanked_tries", "thanked_retry_at"), row))

    def retry_acknowledgement(self, job, part, at):
        tries, retry_at = self.PARTS[part]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(f"""UPDATE acknowledgements SET {tries}={tries}+1, {retry_at}=?
                WHERE project=? AND number=? AND comment=?""", (at, *job))

    def record_acknowledgement(self, job, part):
        """The part is done with: carried out, or given up. With nothing left owed, the record goes
        in the same transaction, so that no poller stopping here leaves one nobody looks at again."""
        assert part in self.PARTS
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(f"UPDATE acknowledgements SET {part}=1 WHERE project=? AND number=? AND comment=?", job)
            # A request that was not answered owes no thumbs-up, so that column's 0 must not keep its record.
            db.execute(f"""DELETE FROM acknowledgements WHERE project=?1 AND number=?2 AND comment=?3 AND cleared=1
                AND (thanked=1 OR EXISTS (SELECT 1 FROM requests WHERE project=?1 AND number=?2 AND comment=?3
                                          AND status IN ({self.UNANSWERED})))
                AND (notice_sent=1 OR EXISTS (SELECT 1 FROM requests WHERE project=?1 AND number=?2 AND comment=?3
                                              AND status NOT IN ('queued','started','failed')))""", job)

    def waiting_acknowledgements(self):
        """Requests that are waiting for their review and are to be marked on the forge."""
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT project, number, comment FROM requests JOIN acknowledgements
                USING (project, number, comment) WHERE status='queued' ORDER BY requests.rowid""").fetchall()

    def acknowledgement(self, job):
        """Whether the request's notice was sent and its marker removed, or None when it owes the forge nothing."""
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT notice_sent, cleared FROM acknowledgements
                WHERE project=? AND number=? AND comment=?""", job).fetchone()

    def acknowledge_pending(self, project, number):
        """Give every waiting request on the change a record, so that the last to finish clears its marker."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT OR IGNORE INTO acknowledgements (project, number, comment)
                SELECT project, number, comment FROM requests
                WHERE project=? AND number=? AND comment<>0 AND status IN ('queued','started')""", (project, number))

    def clear_acknowledgement(self, job):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM acknowledgements WHERE project=? AND number=? AND comment=?", job)

    def recover_published(self, db, job, *, confirmed=None):
        row = db.execute("""SELECT head, attempts, fallback_head, fallback_status FROM requests
            WHERE project=? AND number=? AND comment=? AND status='started'""", job).fetchone()
        if row is None:
            return None
        head, attempts, original, original_state = row
        receipt = replacement_receipt(self.path.parent, job, head)
        state = receipt_state(receipt) if attempts >= 2 else None
        if confirmed is not None and confirmed[0] == head:
            state = confirmed[1]
        if state is None:
            head, state = original, original_state
        if state is None:
            return None
        settled = db.execute("""UPDATE requests SET status=?, head=?, prepared=NULL, fallback_head=NULL,
            fallback_status=NULL WHERE project=? AND number=? AND comment=? AND status='started'""", (state, head, *job))
        # A row the queue did not change keeps its receipt for a later settlement: False, unlike None,
        # says a summary was confirmed and the row must not be settled any other way.
        return (state, head, receipt) if settled.rowcount else False

    def resume_replacement(self, db, job):
        """Queue a replacement whose summary is confirmed on its head to replay its prepared report once.

        The replay posts no summary and calls no model: the confirmation moves into the row, which the
        replay reads as its posted summary. It is held to the replacement's head, so a head that moved
        since keeps this confirmed result and is not reviewed. Returns the receipt the row now replaces."""
        if (resumable := self.resumable_replacement(db, job)) is None:
            return None
        state, receipt = resumable
        # The replay is optional. A queue that refuses its checkpoint must not stop recovery: the caller
        # settles as before. Callers change nothing before it in the same transaction.
        db.execute("SAVEPOINT resume_replacement")
        try:
            queued = db.execute("""UPDATE requests SET status='queued', fallback_head=head, fallback_status=?
                WHERE project=? AND number=? AND comment=? AND status='started'""", (state, *job)).rowcount
        except sqlite3.Error as err:
            if db.in_transaction:
                db.execute("ROLLBACK TO resume_replacement")
                db.execute("RELEASE resume_replacement")
            else:
                # SQLite rolled the whole transaction back. The caller settles under a lock again.
                db.execute("BEGIN IMMEDIATE")
            log.warning("Review of %s #%d comment %d could not be queued to finish its replacement's writes (%s)",
                        *job, type(err).__name__)
            return None
        db.execute("RELEASE resume_replacement")
        if not queued:
            # A trigger can ignore the write without an error. The receipt then still confirms the summary.
            log.warning("Review of %s #%d comment %d could not be queued to finish its replacement's writes "
                        "(the queue changed no row)", *job)
            return None
        return receipt

    def resumable_replacement(self, db, job):
        """The confirmed state and receipt of a started replacement whose writes a replay could finish."""
        row = db.execute("""SELECT head, fallback_head, fallback_status FROM requests
            WHERE project=? AND number=? AND comment=? AND comment>0 AND status='started' AND attempts=2
            AND prepared IS NOT NULL AND replaced_head IS NOT NULL AND replaced_head!=head""", job).fetchone()
        if row is None:
            return None
        head, confirmed_head, confirmed_state = row
        receipt = replacement_receipt(self.path.parent, job, head)
        state = confirmed_state if confirmed_head == head else receipt_state(receipt)
        return None if state is None else (state, receipt)

    @staticmethod
    def clear_receipt(receipt):
        try:
            receipt.unlink(missing_ok=True)
        except OSError as err:
            log.warning("Could not remove the settled replacement receipt (%s)", type(err).__name__)

    def finish(self, job, status, *, published_head=None, queued=False):
        """Settle a review the child did not settle itself, and return how the request ended."""
        recovered = None
        with closing(sqlite3.connect(self.path)) as db, db:
            if status == "interrupted":
                replay = db.execute("""UPDATE requests SET status='queued'
                    WHERE project=? AND number=? AND comment=? AND status='started' AND attempts=1
                    AND prepared IS NOT NULL AND fallback_head=head AND fallback_status IS NOT NULL""", job)
                if replay.rowcount:
                    log.warning("Review of %s #%d comment %d was queued to finish publishing its saved report", *job)
                    return "queued"
                if (resumed := self.resume_replacement(db, job)) is not None:
                    db.commit()
                    self.clear_receipt(resumed)
                    log.warning("Review of %s #%d comment %d was queued to finish the writes of its replacement "
                                "summary", *job)
                    return "queued"
                status = "failed"
            # A summary kept for recovery does not complete a native rerun that failed without its check.
            fallback = job[2] > 0 or status != "failed"
            stale = None if fallback else db.execute(
                "SELECT head FROM requests WHERE project=? AND number=? AND comment=? AND status='started'", job).fetchone()
            # Parent-side rejection can also end an unstarted row.
            if not queued and fallback:
                recovered = self.recover_published(db, job, confirmed=(published_head, status))
                if recovered is False:
                    # The queue ignored the settlement to a confirmed summary. Settling to anything else
                    # could lose it: the row stays started, with its receipt, for the next restart.
                    log.warning("Review of %s #%d comment %d stays started until the next restart "
                                "(the queue changed no row)", *job)
                    return "started"
            db.execute("""UPDATE requests SET status=CASE WHEN ? THEN COALESCE(fallback_status, ?) ELSE ? END,
                head=CASE WHEN ? THEN COALESCE(fallback_head, head) ELSE head END,
                prepared=NULL, fallback_head=NULL, fallback_status=NULL
                WHERE project=? AND number=? AND comment=? AND status=?""",
                       (fallback, status, status, fallback, *job, "queued" if queued else "started"))
            row = db.execute("SELECT status, attempts, head FROM requests WHERE project=? AND number=? AND comment=?",
                             job).fetchone()
        if stale and stale[0]:
            self.clear_receipt(replacement_receipt(self.path.parent, job, stale[0]))
        if recovered:
            self.clear_receipt(recovered[2])
            if recovered[1] != published_head:
                log.warning("Review of %s #%d comment %d could not finish; kept its published summary at %s",
                            *job, recovered[1])
        elif row and row[0] == "failed" and row[1] > 1:
            self.clear_receipt(replacement_receipt(self.path.parent, job, row[2]))
            # The head may have moved on since the first start, or the retry failed like the first did.
            log.warning("Review of %s #%d comment %d was not completed by its retry; a new %s retries it",
                        *job, retry_command(self.tier(job)))
        return row[0] if row else status

    # Legacy requests and requests queued at regular depth have no separate tier row.
    TIERS = "CREATE TABLE IF NOT EXISTS tiers (project TEXT, number INTEGER, comment INTEGER, tier TEXT NOT NULL, " \
            "PRIMARY KEY(project, number, comment))"

    def tier(self, job):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT tier FROM tiers WHERE project=? AND number=? AND comment=?", job).fetchone()
            return row[0] if row else "regular"


def check_security_budget(state, projects):
    """Whether the security review budget is usable. It is read only when a project enables the review,
    and a bad value fails only that review, with this log line, never the poller's other reviews."""
    if not any(project.security_review for project in projects.values()):
        return True
    try:
        setup.security_max_input_tokens(state)
    except ValueError as err:
        log.error("Security reviews will fail until the setting is fixed: %s", err)
        return False
    return True


def review_options(project, state, tier, private_budget=None):
    if tier == "f1":
        return ["--f1"]
    argv = []
    if history.interval():
        argv.extend(["--qualgen-store", str(history.store_for(state, project))])
    if project.scanner_ci:
        argv.extend(["--scanner-ci", json.dumps(project.scanner_ci)])
    if project.go_analysis:
        argv.extend(["--go-analysis-producer", project.go_analysis])
    if project.ty:
        argv.extend(["--ty", json.dumps(project.ty)])
    # A visual or security review has a budget of its own and no findings setting to cap. The child
    # resolves a saved value when the environment is silent.
    visual, secure = tier == "visual", tier == "security"
    own = visual or secure
    budget = ("REVIEW_VISUAL_MAX_INPUT_TOKENS" if visual else "REVIEW_SECURITY_MAX_INPUT_TOKENS" if secure
              else "REVIEW_MAX_INPUT_TOKENS")
    if private_budget is not None:
        argv.extend(["--max-input-tokens", str(private_budget)])
    elif os.getenv(budget):
        argv.extend(["--max-input-tokens", os.environ[budget]])
    if not own and os.getenv(FINDINGS_SETTINGS[tier]):
        argv.extend(["--max-findings", os.environ[FINDINGS_SETTINGS[tier]]])
    if os.getenv("REVIEW_MODEL"):
        argv.extend(["--model", os.environ["REVIEW_MODEL"]])
    if not own and os.getenv("REVIEW_PRE_EXISTING_ADVISORIES") == "1":
        argv.append("--pre-existing-advisories")
    if not own and os.getenv("REVIEW_PROPOSED_GUIDANCE_PASS") == "1":
        argv.append("--proposed-guidance-pass")
    if not own and os.getenv("REVIEW_CLAIM_CHECKS", "1").strip() == "0":
        argv.append("--no-claim-checks")
    if not own and os.getenv("REVIEW_HISTORY_SIGNALS") == "1":
        argv.append("--history-signals")
    if own:
        argv.append("--" + tier)
    else:
        argv.extend(["--tier", tier])
    return argv


def run_review(project, number, state, tier="regular", comment=None, *, private_head=None, private_budget=None,
               automatic_pin=None, with_head=False, acknowledge=False, outcome=None):
    address = f"{project.slug}#{number}"
    argv = [sys.executable, "-I", "-m", "cursor_pr.cli", "--repo", str(project.checkout),
            "--change", address, "--expected-change-url", project.change_url(number),
            "--cache-dir", str(state / "cache")]
    if private_head is not None:
        argv.extend(["--expected-head", private_head, "--shepherd-evidence"])
    else:
        argv.append("--post")
    if private_head is None and automatic_pin is not None:
        argv.extend(["--expected-head", automatic_pin])
    f1_off = tier == "f1" and not f1_enabled()
    if tier == "help" or f1_off:
        # Answered with fixed text: no history, scanner, budget, cap or model is its concern.
        argv.append("--help-comment")
        if f1_off:
            argv.append("--f1")
    else:
        # A dropped-finding diagnostic is a fresh review at its tier, with the rejections explained.
        argv.extend(review_options(project, state, tier.removeprefix("dropped-"),
                                   private_budget if private_head is not None else None))
        if tier.startswith("dropped-"):
            argv.append("--explain-dropped")
    native = comment is not None and comment < 0
    if comment is not None:
        # The child keeps the request's row itself: the head it resolves, which a repeat of the
        # request is held to, and how it ended, for a poller that stops before it can read the report.
        argv.extend(["--queue", str(state / "requests.sqlite3"), "--request", project.key, str(number), str(comment)])
        if native:
            # A signed rerun reviews the head it was signed for and no other: pinning it also turns off
            # the moved-head retry, so a head that moved ends the rerun as failed, and /review is the fallback.
            argv.extend(["--forge-status", "--expected-head",
                         native_rerun.signed_head(state / "requests.sqlite3", (project.key, number, comment)),
                         "--expected-repository-id",
                         str(native_rerun.signed_repository(state / "requests.sqlite3", (project.key, number, comment)))])
    env = dict(os.environ)
    if private_head is not None:
        env["REVIEW_FORGE_STATUS"] = "0"
    env["CURSOR_REVIEW_POLLER_CHILD"] = "1"
    # Whether the poller acknowledges commands, so a command the child records first is treated alike.
    env["CURSOR_REVIEW_ACKNOWLEDGE"] = "1" if acknowledge else "0"
    env["REVIEW_STATE_DIR"] = str(state)
    policy = project.auto_review
    env["REVIEW_FORGE_PROJECT"] = json.dumps(dict(provider=project.provider, url=project.url,
        managed=project.managed, checkout=str(project.checkout), requester_ids=sorted(project.requesters),
        visibility=project.visibility, monthly_input_tokens=project.monthly_input_tokens,
        requester_policy=project.requester_policy, security_review=project.security_review,
        walkthrough=project.walkthrough,
        gitlab_base=project.url.removesuffix("/" + project.slug),
        auto_review=dict(mode=policy.mode, target_branches=sorted(policy.target_branches), scope=policy.scope)
        | ({} if policy.contributors is None else dict(contributors=sorted(policy.contributors)))))
    for key in ("REVIEW_PROJECTS", *SETUP_INPUTS):
        env.pop(key, None)
    for key in list(env):
        if key.startswith("REVIEW_SECRET_"):
            del env[key]
    deadline = f1_deadline() if tier == "f1" and not f1_off else REVIEW_SECONDS
    stdout = supervised(argv, cwd=project.checkout, env=env, **({"seconds": deadline} if tier == "f1" else {}))
    if private_head is not None:
        return private_result(stdout, private_head)
    if stdout is None:
        log.warning("Review %s did not end within %d seconds and was stopped", address, deadline + STOP_SECONDS)
    try:
        report = json.loads(stdout or b"{}")
    except ValueError:
        report = {}
    if not isinstance(report, dict) or "state" not in report:
        return ("interrupted", None) if with_head else "failed"
    log.info("Review %s state=%s publication=%s provider=%s model_invocations=%s", address, report["state"],
             report.get("publication"), report.get("provider", "cursor"), report.get("model_invocations"))
    if report.get("publication") == "failed":
        log.warning("Review %s publication failed: %r", address,
                    report.get("publication_error", "reason not reported"))
    published = report.get("publication") == "posted-or-already-present"
    if failure := report.get("replacement_failure"):
        if published:
            log.warning("Review %s kept its published summary at %s after the replacement at %s failed: %r",
                        address, report["head"], failure["head"], failure["reason"])
        else:
            log.warning("Review %s replacement at %s failed: %r", address, failure["head"], failure["reason"])
    # A native rerun also needs its replacement check on the change, not only the summary.
    if outcome is not None:
        outcome["check_posted"] = report.get("forge_status") == "posted"
        outcome["check_failed"] = report.get("forge_status") == "failed"
        outcome["check_uncertain"] = outcome["check_failed"] and report.get("forge_status_certain") is not True
    status = review_outcome(report, require_check=native)
    # A published summary names its head, as before; a native rerun without its check settles nothing.
    head = report.get("head") if (status != "failed" if native else published) else None
    return (status, head if valid_sha(head) else None) if with_head else status


def private_result(stdout, head):
    """Keep bounded evidence and its provenance. Incomplete evidence cannot establish readiness."""
    failed = dict(head=head, state="failed", findings=[])
    if stdout is None:
        return dict(head=head, state="interrupted", findings=[])
    try:
        report = json.loads(stdout)
        if report["head"] != head:
            return failed
        state = report["state"]
        verified = (report.get("verification", {}).get("state") == "filtered"
                    and any(row.get("name") == "verification" and row.get("state") in ("called", "cached")
                            for row in report.get("passes", ())))
        findings = [model_finding(item, head, verified) for item in report["findings"]]
        for check in [*report["checks"], *report.get("static_checks", [])]:
            for row in check["findings"]:
                if not row.get("baseline_match"):
                    findings.append(diagnostic_finding(check, row, head))
        # Incomplete coverage cannot establish readiness, but an outcome other than a completed
        # review (over-budget, model-unavailable, ...) is kept: it says why the review did not run.
        def incomplete(state):
            return "partial" if state in ("reviewed", "empty") else state
        if report.get("dropped") or report.get("not_reviewable") or report.get("omitted") or report.get("omitted_findings"):
            state = incomplete(state)
        bounded = []
        remaining = 128 * 1024
        for finding in findings:
            if len(bounded) == 100:
                break
            size = len(json.dumps(finding)) + 2
            if size > remaining:
                continue
            bounded.append(finding)
            remaining -= size
        omitted = report.get("omitted_findings", 0) + len(findings) - len(bounded)
        context = {}
        if groups := setting_references.continuity(report.get("setting_references", {})):
            context["setting_groups"] = groups
        # A review-policy change is a governance finding the model never sees: it keeps the
        # review from being clean evidence even when the model and scanners report nothing.
        # Always recorded, zero included: the ledger reads a review without the count as one
        # stored by an earlier version that did not keep it.
        policy_rows = report.get("policy_findings") or []
        context["policy_findings"] = len(policy_rows) if isinstance(policy_rows, list) else 1
        if omitted:
            return dict(head=head, state=incomplete(state), findings=bounded, omitted_findings=omitted, **context)
        result = dict(head=head, state=state, findings=findings, **context)
        revisions = report.get("review_revisions")
        guidance = revisions.get("guidance") if isinstance(revisions, dict) else None
        default_branch = revisions.get("default_branch") if isinstance(revisions, dict) else None
        # Only a full review can be sealed: every check and scanner completed and nothing was left out.
        covered = state == "reviewed" and all(isinstance(check, dict) and check.get("state") == "complete"
                                              for check in [*report["checks"], *report.get("static_checks", [])])
        if (covered and isinstance(revisions, dict) and valid_sha(revisions.get("base"))
                and revisions.get("preimage") == revisions["base"]
                and isinstance(guidance, str) and re.fullmatch("[0-9a-f]{64}", guidance)
                and isinstance(default_branch, str) and 0 < len(default_branch) <= 255 and default_branch.isprintable()):
            result["review_revisions"] = {"base": revisions["base"], "guidance": guidance,
                                          "default_branch": default_branch, "inputs": {
                key: report.get(key) for key in ("max_input_tokens", "max_findings", "provider", "model")
            }}
        return result
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return failed


def shepherd_reviews(queue, projects, state, pending):
    fresh = {}  # One read per change this cycle, whatever its outcome, however many heads it has queued.
    for key, number, comment, head, actor in pending:
        job = key, number, comment
        project = projects[key]
        base = setup.max_input_tokens(state)
        limit = shepherd_input_tokens(base)
        if (key, number) not in fresh:
            try:
                # The cycle's command read is from before its public reviews, which can take long.
                # A stop posted meanwhile must be applied before this review is charged and started.
                # It takes the revision lock itself, so it is read before the lock is held below.
                fresh[key, number] = refresh_shepherd_commands(queue, project, number)
            except Exception:
                log.exception("Shepherd command read failed for %s #%d; its review waits", key, number)
                fresh[key, number] = False
        if not fresh[key, number]:
            continue
        # The revision lock is held through the debit, as the worker and handoff server do, so a
        # revision accepted meanwhile cannot be bypassed by this reservation.
        with locked_settings() as settings:
            if settings:
                if not settings.permits(actor) or actor not in project.requesters:
                    continue
                base, limit, _ = settings.limits(base, limit, 5)
            pinned = None
            if settings and project.provider == "github":
                try:
                    pinned = recheck_policy(project, settings, state)
                except (OSError, ValueError, TypeError, KeyError):
                    log.warning("Could not bind private review policy for an evidence-only recheck")
            if not queue.start_review(job, head, base, limit):
                continue
        result = dict(state="failed", head=head, findings=[])
        try:
            result = run_review(project, number, state, private_head=head, private_budget=base)
        except Exception:
            log.exception("Shepherd review failed for %s #%d", key, number)
        revisions = result.pop("review_revisions", None)
        if (revisions and pinned and result["state"] == "reviewed" and result["findings"] == []
                and not result.get("policy_findings")):
            try:
                with locked_settings() as live:
                    if (live == settings and revisions["inputs"] == review_parameters(state, live)
                            and recheck_policy(project, live, state) == pinned):
                        result["recheck_binding"] = {"base": revisions["base"], "revision": live.identity, "policy": pinned,
                                                     "guidance": revisions["guidance"],
                                                     "default_branch": revisions["default_branch"]}
            except (SettingsUnavailable, OSError, ValueError, TypeError, KeyError):
                log.warning("Could not finish binding private review policy for an evidence-only recheck")
        queue.reviewed(job, head, result)
        # At most one private inference per cycle. A candidate whose fresh read failed, or whose
        # reservation was refused, did not take the slot, so a later candidate may.
        return


def supervised(argv, *, seconds=None, **options):
    """Run a review under its supervisor and return what it printed, or None if it had to be given up on.

    The supervisor ends the review, and whatever the review started, when this process is gone, when
    the review's time is up, or when the review ends. This process tells it that it is gone by
    nothing more than exiting: the supervisor holds the read end of a pipe that only this process
    can write to. So a review never runs beside a later poller, however this one stops.

    The supervisor, the review and all the review starts are one process group, which has the
    supervisor's number. If the supervisor is stuck or was killed, this process ends that group.
    """
    seconds = REVIEW_SECONDS if seconds is None else seconds
    lifeline, hold = os.pipe()
    # The supervisor holds the other end of this one for as long as it runs, and gives it to nobody.
    # It says that the supervisor has ended without the poller having to wait for it, which would
    # give up the supervisor's number while the group, which has the same number, is still needed.
    over, running = os.pipe()
    keep = (lock_fd,) if lock_fd is not None else ()
    process = None
    try:
        # Without the poller's input: the group is not the terminal's foreground one, and a command
        # that read from the terminal there would be stopped by it and hang.
        process = subprocess.Popen(
            [sys.executable, "-I", str(SUPERVISOR), str(lifeline), str(seconds),
             ",".join(map(str, keep)), *argv], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            pass_fds=(lifeline, running, *keep), process_group=0, **options)
        os.close(running)
        running = None
        return read_report(process.stdout.fileno(), over, seconds + STOP_SECONDS)
    finally:
        # Closing the poller's end is what tells the supervisor to end the review: on a timeout,
        # on an interrupt, and on any other way out of here.
        os.close(lifeline)
        os.close(hold)
        if running is not None:
            os.close(running)
        if process is not None:
            ended = read_all(over, STOP_SECONDS) is not None
            # Neither of these waits for the supervisor, so its number, which is the group's, is
            # still its own when the group is ended. The supervisor is stopped first, so that it
            # cannot start anything more meanwhile.
            for end in ((os.kill,) if not ended else ()) + (os.killpg,):
                try:
                    end(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            process.wait()
            process.stdout.close()
        os.close(over)


def read_report(report, over, seconds):
    """What the review printed, or None when neither it nor its supervisor ended in time.

    The report is complete when its pipe closes. If the supervisor ends first, nothing more is
    coming from a review it ended, so what has been written by then is all there is: a command
    that left the group and kept the pipe open does not keep the queue waiting.
    """
    parts = []
    with selectors.DefaultSelector() as waiting:
        waiting.register(report, selectors.EVENT_READ)
        waiting.register(over, selectors.EVENT_READ)
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            readable = {key.fd for key, _ in waiting.select(left)}
            if over in readable:
                # The supervisor has ended. What is still in the pipe is taken, for a short time
                # only, whether or not something goes on writing to it.
                waiting.unregister(over)
                deadline = min(deadline, time.monotonic() + DRAIN_SECONDS)
            if report in readable:
                part = os.read(report, 65536)
                if not part:
                    return b"".join(parts)
                parts.append(part)
        return b"".join(parts) if over not in waiting.get_map() else None


def read_all(descriptor, seconds):
    """Everything written to the descriptor until it is closed, or None when that takes too long."""
    parts = []
    with selectors.DefaultSelector() as waiting:
        waiting.register(descriptor, selectors.EVENT_READ)
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            if waiting.select(left):
                part = os.read(descriptor, 65536)
                if not part:
                    return b"".join(parts)
                parts.append(part)
    return None


def publish_recheck_policies(queue, projects, state, settings):
    policies = {}
    if settings is not None:
        for key, project in projects.items():
            if project.provider == "github":
                try:
                    policies[key] = recheck_policy(project, settings, state)
                except (OSError, ValueError, TypeError, KeyError):
                    log.warning("Could not project the review policy for an evidence-only recheck")
    queue.publish_recheck_policies(settings.identity if settings else "static", policies)


# Failures of an automatic review before it records an attempt, after which that head backs off.
AUTOMATIC_FAILURE_LIMIT = 3
# Seconds such a head then waits after each failure before it is tried again.
AUTOMATIC_FAILURE_BACKOFF = 3600


def run_automatic(projects, automatic_numbers, state, jobs, setup_changed, *, since=None, acknowledge=False):
    # The scan has one time budget across projects, then the next cycle starts after the last
    # project that got a read. A project left without time starts the next scan. A large roster
    # cannot delay queued manual reviews or shepherd commands.
    keys = sorted(automatic_numbers)
    offset = bisect_right(keys, jobs.automatic_project_cursor)
    deadline = time.monotonic() + 10
    for key in keys[offset:] + keys[:offset]:
        if setup_changed():
            break
        try:
            project = projects[key]
            numbers = automatic_numbers[key]
            if project.auto_review.mode == "manual":
                numbers = jobs.subscribed_changes(project, numbers)
            if not discover_automatic(project, numbers, jobs, deadline=deadline):
                break
        except (OSError, sqlite3.Error):
            log.exception("Automatic review discovery failed for %s", key)
        jobs.automatic_project_cursor = key
    if setup_changed() or not (job := jobs.next(automatic=True)):
        return
    key, number, comment = job
    status, head = "ignored", None
    try:
        project = projects.get(key)
        if project is not None and not setup_changed() and jobs.auto_mode(project, number) != "manual":
            with closing(sqlite3.connect(jobs.path)) as db:
                activated = since[key] if since is not None else jobs.activated(key)
                verified = refresh_auto_preferences(project, number, db, activated, acknowledge=acknowledge)
            if verified and not setup_changed() and jobs.auto_mode(project, number) != "manual":
                tier = project.default_tier
                head = jobs.automatic_pin(job)
                status = run_review(project, number, state, tier, comment, automatic_pin=head,
                                    **({"acknowledge": True} if acknowledge else {}))
    except Exception:
        status = "failed"
        log.exception("Automatic review failed for %s #%d", key, number)
    if jobs.finish(job, status) == "failed" and head is not None:
        # A failure before the attempt keeps the head retryable, but only so often: a refusal that
        # repeats, such as an oversized patch, must not take the automatic slot every cycle.
        try:
            failures = jobs.automatic_failed(key, number, head)
        except sqlite3.Error:
            log.exception("Could not count the automatic review failure of %s #%d", key, number)
            return
        if failures >= AUTOMATIC_FAILURE_LIMIT:
            log.warning("Automatic review of %s #%d at %s failed %d times; this head is retried at most once an "
                        "hour, and a new push or a /review comment reviews the change", key, number, head, failures)


def answer_auto_preference(project, state, jobs, number, comment, kind):
    address = f"{project.slug}#{number}"
    _, change = open_change(address, project.change_url(number), project)
    preference = jobs.auto_preference(project, number)
    name = preference[0] if preference else "project default"
    mode = jobs.auto_mode(project, number)
    retry = auto_preferences.RETRY_COMMANDS.get(kind)
    # One read of the list for both answers, so the receipt cannot say permitted and paused at once.
    once = trusted.pinned()
    text = auto_preferences.receipt(comment, name, mode, auto_preferences.permitted(project, once), retry=retry,
                                    paused=trusted.pause(project, once))
    post_comment(project, number, change["headSha"], text, state)
    return "undecided" if retry else "reviewed"


def verify_deferred_preferences(projects, jobs, since, deferred, setup_changed, *, acknowledge=False):
    # GitLab must verify each command with a separate authenticated request. Finish ordinary and
    # shepherd work before doing these optional reads, and share a short budget across projects.
    deadline = time.monotonic() + 5
    thread_key = itemgetter(0, 1)
    ordered = sorted(deferred, key=thread_key)
    offset = bisect_right(ordered, jobs.deferred_preference_cursor, key=thread_key)
    with closing(sqlite3.connect(jobs.path)) as db:
        for key, number, notes in ordered[offset:] + ordered[:offset]:
            if setup_changed() or time.monotonic() >= deadline:
                break
            jobs.deferred_preference_cursor = key, number
            try:
                auto_preference_commands(projects[key], number, notes, db, since[key],
                                         acknowledge=acknowledge, deadline=deadline,
                                         note_cursors=jobs.deferred_note_cursors)
            except (OSError, sqlite3.Error):
                log.exception("Automatic review preference verification failed for %s #%d", key, number)


def dispatch_review(project, state, jobs, job, runner, ack, *, allowed):
    """Start one queued request and settle it. Returns "revalidate" for a native rerun whose
    repository identity could not be read: the caller queues it again for one later cycle."""
    key, number, comment = job
    native = comment < 0  # A signed check rerun has no comment to acknowledge.
    status = "failed"
    outcome = {}
    if not allowed:
        if project is not None:
            log.warning("Review of %s #%d request %d lost requester authorization before inference", *job)
        status = jobs.finish(job, status, queued=True)
    elif jobs.next(job):
        if ack is not None and not native:
            ack.starting(project, number, comment)
        published_head = None
        try:
            if native and not native_rerun.still_authorized(jobs.path, project, job):
                log.warning("Native check rerun %d for %s #%d no longer has an authorized requester or installation",
                            -comment, key, number)
            else:
                tier = jobs.tier(job)
                extra = () if tier == "regular" else (tier,)
                if tier in auto_preferences.KINDS:
                    status = answer_auto_preference(project, state, jobs, number, comment, tier)
                elif runner is not None and not native:
                    status = runner(project, number, state, *extra)
                else:
                    status, published_head = run_review(project, number, state, tier, comment, with_head=True,
                                                        outcome=outcome)
        except native_rerun.RevalidationUnavailable:
            log.warning("Repository identity unavailable for native check rerun %d on %s #%d", -comment, key, number)
            return "revalidate"
        except Exception:
            log.exception("Review failed for %s #%d request %d", key, number, comment)
        # A confirmed report can settle the exact in-flight head if the child's queue write failed.
        status = jobs.finish(job, status, published_head=published_head)
    else:
        return
    # A row the queue kept started has not finished: the next restart settles it.
    if status not in ("queued", "started") and ack is not None and project is not None and not native:
        ack.finished(project, number, comment, status)
    if native and status == "failed" and outcome.get("check_posted") is False:
        # The child reported that it posted no check. A refused rerun, or a child that ended without a
        # report (it may have posted its check, or reported its own failure), changes nothing here.
        # A timed-out or 5xx publication may have created the check: the notice then checks first.
        native_rerun.notify_failure(jobs.path, project, job, "check" if outcome.get("check_failed") else "review",
                                    verify=outcome.get("check_uncertain", False), category=jobs.failure(job))
    return status


def cycle(projects, state, jobs, since, runner=None, ack=None, idle=None, *, setup_changed=lambda: False):
    trusted.remember_configuration(state)  # a list that appeared while running applies from this cycle on
    if ack is not None:
        ack.settle(projects)
    queue = jobs.shepherd
    pending = []
    try:
        if queue is None and jobs.shepherd_directory is not None:
            queue = jobs.shepherd = ShepherdQueue(jobs.shepherd_directory)
        if queue is not None:
            try:
                # Hold the revision lock through the revocation, so a superseded revision cannot
                # end an adoption that a revision accepted meanwhile still allows.
                with locked_settings() as settings:
                    allowed = projects if settings is None else {
                        key: replace(p, requesters=frozenset(i for i in p.requesters if settings.permits(i)))
                        for key, p in projects.items()}
                    queue.reconcile(allowed)
                    publish_recheck_policies(queue, projects, state, settings)
                pending = queue.pending_reviews()
            except SettingsUnavailable as err:
                # Revocations in the bootstrap configuration still apply; private reviews stay paused.
                log.warning("Shepherd settings unavailable: %s", err)
                queue.reconcile(projects)
                queue.publish_recheck_policies("static", {})
    except (sqlite3.Error, OSError, ValueError):
        log.exception("Shepherd handoff unavailable; will retry next cycle")
        queue = None
    polled = [0, 0]
    seen = set()
    automatic_numbers = {}
    deferred_preferences = []
    writer_intake = []
    for project in projects.values():
        try:
            numbers = {row[1] for row in pending if row[0] == project.key}
            options = {"automatic_numbers": automatic_numbers} if auto_preferences.permitted(project) else {}
            counts = poll_project(project, jobs, since[project.key], ack, idle, shepherd=queue,
                                  review_numbers=numbers, seen=seen, deferred_preferences=deferred_preferences,
                                  writer_intake=writer_intake, defer_closures=True, **options)
            if idle is not None:
                polled = [total + count for total, count in zip(polled, counts)]
            LISTING.recovered(project.key)
        except Exception as err:
            category, detail = failures.classify(err)
            # Noted first, also an internal one, so that the same named cause after another is said again.
            fresh = LISTING(project.key, category)
            if category == failures.INTERNAL:
                log.exception("Poll failed for %s; will retry next cycle", project.key)
            elif fresh:
                # An outage repeats every cycle: said once, and again when its cause changes or it lasts.
                log.warning("forge listing failed: %s (%s) project=%s: %s; will retry next cycle",
                            category, project.provider, project.slug, detail)
            # A stop may have been observed but not committed: no private review of this project
            # runs this cycle. Other projects keep their command intake and their reviews.
            seen = {change for change in seen if change[0] != project.key}
            pending = [row for row in pending if row[0] != project.key]
    pending = [row for row in pending if (row[0], row[1]) in seen]
    if idle is not None:
        log.info("Read the comments of %d open changes; %d quiet ones are due in a later cycle", *polled)
    mark_waiting = ack.mark(projects) if ack is not None else None
    revalidations = []
    def requeue(in_flight):
        # Even if a later request fails the loop, a started row must not wait for a restart.
        if not revalidations:
            return
        try:
            jobs.retry_native_validation(revalidations)
        except Exception:
            if not in_flight:
                raise
            # Keep the exception that ended the loop; a restart reclaims the started rows.
            log.exception("Native reruns awaiting revalidation could not be queued again")

    try:
        for key, number, comment, author in jobs.queued():
            project = projects.get(key)
            job = key, number, comment
            if comment < 0:
                # A native rerun is authorized by the numeric requester list, never by a forge role read.
                allowed = project is not None and project.requester_policy == requester_access.ALLOWLIST
                if dispatch_review(project, state, jobs, job, runner, ack, allowed=allowed) == "revalidate":
                    revalidations.append(job)
            else:
                # A setting command was authorized against the numeric requester IDs when it was recorded
                # and calls no model, so it never waits for a forge write-access read.
                setting = jobs.tier(job) in auto_preferences.KINDS
                if project is None or setting or project.requester_policy != requester_access.FORGE_WRITE:
                    allowed = project is not None and (
                        setting or project.requester_policy == requester_access.ALLOWLIST) and (
                        author is None or author in project.requesters)
                    dispatch_review(project, state, jobs, job, runner, ack, allowed=allowed)
    except BaseException:
        requeue(in_flight=True)
        raise
    requeue(in_flight=False)
    if queue is not None:
        try:
            # No private review runs between cycles. A temporary database outage may have
            # prevented the last review from saving its result after spending its reservation.
            queue.interrupted()
            shepherd_reviews(queue, projects, state, pending)
        except (sqlite3.Error, OSError, SettingsUnavailable):
            log.exception("Shepherd review queue unavailable; will retry next cycle")
    # Writer requests, new and queued, need forge reads: they wait until the reviews already queued have
    # run, and share one fair queue with one cap per cycle.
    writers = [(projects[key], (key, number, comment), author) for key, number, comment, author in jobs.queued()
               if comment > 0 and key in projects and projects[key].requester_policy == requester_access.FORGE_WRITE
               and jobs.tier((key, number, comment)) not in auto_preferences.KINDS]
    if writer_intake or writers:
        try:
            writer_reads(jobs, writer_intake, ack is not None, writers,
                         lambda project, job, allowed: dispatch_review(project, state, jobs, job, runner, ack,
                                                                       allowed=allowed),
                         mark_waiting=mark_waiting)
        except Exception:
            log.exception("Writer authorization unavailable; will retry next cycle")
    # Closure reads come after every request has been handled, within one budget for the cycle.
    try:
        jobs.confirm_closures(projects, lambda project, number, **limit: discovery.change_closed(project, number, **limit))
    except Exception:
        log.exception("Closure confirmation failed; will retry next cycle")
    # At most one automatic review can delay the next cycle's commands.
    if deferred_preferences:
        verify_deferred_preferences(projects, jobs, since, deferred_preferences, setup_changed,
                                    acknowledge=ack is not None)
    if any(auto_preferences.permitted(project) for project in projects.values()):
        run_automatic(projects, automatic_numbers, state, jobs, setup_changed, since=since,
                      acknowledge=ack is not None)


@contextmanager
def instance_lock(state, wait=None):
    # A file of its own, not the directory: setup takes shared and exclusive locks on the
    # directory inode, and an exclusive lock there would block the setup wizard.
    global lock_fd
    fd = os.open(state / ".poller.lock", os.O_RDWR | os.O_CREAT, 0o600)
    held = lock_fd
    try:
        deadline = time.monotonic() + (LOCK_WAIT_SECONDS if wait is None else wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        lock_fd = fd
        yield
    finally:
        lock_fd = held
        os.close(fd)


def container_main():
    print(buildinfo.banner(), flush=True)
    if sys.argv[1:2] == ["manage"]:
        from .manager import console
        return console()
    if sys.argv[1:2] == ["setup"]:
        return setup.main(sys.argv[2:])
    if sys.argv[1:2] == ["login"]:
        return setup.login_main(sys.argv[2:])
    if sys.argv[1:2] == ["sync"]:
        from .sync import main as sync
        return sync()
    return main()


def main():
    parser = argparse.ArgumentParser(description="Poll GitHub and GitLab for /review, /review-dropped, /visual-review, /security-review and /help comments")
    parser.add_argument("--state-dir", type=Path, default=setup.state_dir())
    parser.add_argument("--interval", type=int,
                        help="seconds to wait after each cycle (default 120)")
    args = parser.parse_args()
    state = args.state_dir.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            stack.enter_context(instance_lock(state))
        except BlockingIOError:
            parser.exit(2, "Another poller is already running on this state volume.\n")
        except OSError as err:
            # No lock, no poller: without it a second one would repeat the first one's running reviews.
            parser.exit(2, f"Polling lock: {err}\n")
        watch = ConfigurationWatch(state)
        try:
            fresh = not any((state / p).exists() for p in ("setup", "projects.json", "hooks.json"))
            first_install = (fresh and sys.stdin.isatty() and "REVIEW_PROJECTS" not in os.environ
                    and not any(k in os.environ for k in SETUP_INPUTS))
            if first_install:
                setup.configure(state)
            setup.apply_saved_setup(state)
            backend = providers.provider()
            if auth_mode(backend) == "login":
                directory = login_directory(state)
                if os.getenv("REVIEW_LOGIN_PROFILE"):
                    stack.enter_context(setup.locked(directory, fcntl.LOCK_SH))
                ensure_session(backend, directory, interactive=first_install)
            if args.interval is None:
                args.interval = setup.saved_integer(state, "REVIEW_POLL_SECONDS", 120, MAX_INTERVAL_SECONDS)
            integer_setting("--interval", args.interval, MAX_INTERVAL_SECONDS)
            idle_max = setup.saved_integer(state, "REVIEW_POLL_IDLE_MAX_SECONDS", 900, MAX_INTERVAL_SECONDS)
            base_tokens = setup.max_input_tokens(state)
            shepherd_directory = None
            if directory := os.getenv("SHEPHERD_STATE_DIR"):
                resolved = Path(directory).resolve()
                if state.is_relative_to(resolved) or resolved.is_relative_to(state):
                    raise ValueError("SHEPHERD_STATE_DIR and reviewer state must be disjoint directories")
                shepherd_input_tokens(base_tokens)
                shepherd_directory = ShepherdQueue.directory(directory)
            setup.visual_max_input_tokens(state)
            setup.max_findings(state)
            monthly_budget.installation_cap()
            mine_seconds = history.interval()
            projects = load_config(state)
            stack.enter_context(providers.cursor_account())
            stack.enter_context(forge_credentials(projects))
        except (ValueError, KeyError, TypeError, EOFError, OSError, subprocess.TimeoutExpired) as err:
            parser.exit(2, f"Polling configuration: {err}\n")
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        check_security_budget(state, projects)
        # A project whose automatic reviews would review nobody is paused and said so; nothing else stops.
        trusted.warn_paused(projects)
        jobs = Jobs(state)
        trusted.note_configuration(state)  # after Jobs, which creates the state directory
        jobs.shepherd_directory = shepherd_directory
        ack = acknowledge.Acknowledgement(jobs, state)
        since = {key: jobs.activated(key) for key in projects}
        log.info("Polling %s with %d seconds between cycles", ", ".join(projects), args.interval)
        # A cap no longer than the poll interval reads every change on every cycle, as before the schedule.
        idle = (args.interval, idle_max) if idle_max > args.interval else None
        if idle:
            log.info("A quiet change can wait up to %d seconds before it is due for another read", idle_max)
        else:
            # Nothing keeps the schedule up to date while it is off, so none of it may be found
            # again when it is turned back on: a wait saved before would hide a request made since.
            jobs.forget_schedule()
        if mine_seconds:
            threading.Thread(target=history.mine_periodically, args=(projects, state, mine_seconds),
                             name="qualgen-miner", daemon=True).start()
        try:
            while not watch.changed():
                if watch.enabled and any(p.managed and not p.checkout.is_dir() for p in projects.values()):
                    watch.wait(2)
                    continue
                trusted.warn_paused(projects)
                cycle(projects, state, jobs, since, ack=ack, idle=idle, setup_changed=watch.changed)
                watch.wait(args.interval)
        finally:
            if jobs.shepherd is not None:
                try:
                    jobs.shepherd.publish_recheck_policies("static", {})
                except (OSError, sqlite3.Error):
                    log.warning("Could not withdraw the recheck policy projection; it will expire")


if __name__ == "__main__":
    main()
