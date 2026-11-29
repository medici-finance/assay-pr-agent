"""Private, durable handoff between the poller and its separately credentialed shepherd."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time

from .source import valid_sha


class ShepherdQueue:
    @staticmethod
    def directory(directory):
        directory = Path(directory)
        if not directory.is_absolute():
            raise ValueError("SHEPHERD_STATE_DIR must be absolute")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if directory.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Use a private SHEPHERD_STATE_DIR owned by the service account")
        return directory

    def __init__(self, directory):
        self.path = self.directory(directory) / "shepherd.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS activations(project TEXT PRIMARY KEY, since TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS commands(project TEXT, number INTEGER, last INTEGER,
                    PRIMARY KEY(project,number));
                CREATE TABLE IF NOT EXISTS runs(project TEXT, number INTEGER, comment INTEGER,
                    actor INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    tokens INTEGER NOT NULL DEFAULT 0, finished REAL, PRIMARY KEY(project,number,comment));
                CREATE UNIQUE INDEX IF NOT EXISTS one_active ON runs(project,number) WHERE status='active';
                CREATE TABLE IF NOT EXISTS outcomes(project TEXT, number INTEGER, comment INTEGER, reason TEXT,
                    PRIMARY KEY(project,number,comment));
                CREATE TABLE IF NOT EXISTS pushes(project TEXT, number INTEGER, comment INTEGER, head TEXT,
                    candidate TEXT, confirmed INTEGER DEFAULT 0, PRIMARY KEY(project,number,comment,head));
                CREATE TABLE IF NOT EXISTS reviews(project TEXT, number INTEGER, comment INTEGER, head TEXT,
                    status TEXT NOT NULL, result TEXT, PRIMARY KEY(project,number,comment,head));
                CREATE TRIGGER IF NOT EXISTS settle_reviews AFTER UPDATE OF status ON runs
                    WHEN OLD.status='active' AND NEW.status!='active' BEGIN
                    UPDATE reviews SET status='done', result=json_object(
                        'state',CASE NEW.status WHEN 'ready' THEN 'superseded' ELSE NEW.status END,
                        'head',head,'findings',json_array())
                    WHERE project=NEW.project AND number=NEW.number AND comment=NEW.comment AND status!='done';
                END;
            """)

    def activated(self, project):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO activations VALUES (?,?)", (project, datetime.now(timezone.utc).isoformat()))
            return datetime.fromisoformat(db.execute("SELECT since FROM activations WHERE project=?", (project,)).fetchone()[0])

    def watermark(self, project, number):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT last FROM commands WHERE project=? AND number=?", (project, number)).fetchone()
            return row[0] if row else 0

    def commands(self, project, number, verified, *, created=None, settings=None):
        """Apply one read atomically. Duplicate starts while active preserve the original run and its spend."""
        with closing(sqlite3.connect(self.path)) as db, db:
            for comment, actor, body in sorted(verified):
                changed = db.execute("""INSERT INTO commands VALUES (?,?,?) ON CONFLICT(project,number)
                        DO UPDATE SET last=excluded.last WHERE commands.last < excluded.last""", (project, number, comment))
                if not changed.rowcount:
                    continue
                if body == "/shepherd stop":
                    db.execute("UPDATE runs SET status='stopped' WHERE project=? AND number=? AND status='active'",
                               (project, number))
                elif body == "/shepherd":
                    if settings is not None and not settings.permits(actor):
                        continue  # Consume this command so enabling later cannot replay it.
                    # A duplicate can arrive while a worker is active yet first be polled after
                    # it finishes. A forge timestamp rounded to that second is ambiguous: require
                    # a later command before giving the change a fresh budget.
                    posted = created[comment] if created is not None else time.time()
                    db.execute("""INSERT OR IGNORE INTO runs(project,number,comment,actor,status)
                        SELECT ?,?,?,?,'active' WHERE ? > COALESCE((
                            SELECT finished FROM runs WHERE project=? AND number=? ORDER BY comment DESC LIMIT 1),0)""",
                               (project, number, comment, actor, posted, project, number))
                else:
                    raise ValueError("Unknown shepherd command")

    def reconcile(self, projects):
        """Revoke active jobs whose project or authorized requester was removed by setup."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for key, number, comment, actor in db.execute(
                    "SELECT project,number,comment,actor FROM runs WHERE status='active'").fetchall():
                if key not in projects or actor not in projects[key].requesters:
                    db.execute("UPDATE runs SET status='blocked',finished=? WHERE project=? AND number=? AND comment=?",
                               (time.time(), key, number, comment))

    def active(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT project,number,comment FROM runs WHERE status='active' ORDER BY rowid").fetchall()

    def requester(self, job):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT actor FROM runs WHERE project=? AND number=? AND comment=? AND status='active'",
                             job).fetchone()
            return row[0] if row else None

    def finish(self, job, status, *, reason=None):
        if status not in ("ready", "blocked", "failed"):
            raise ValueError("Unknown shepherd outcome")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE runs SET status=?,finished=? WHERE project=? AND number=?
                    AND comment=? AND status='active'""", (status, time.time(), *job)).rowcount
            if changed and reason is not None:
                db.execute("INSERT INTO outcomes VALUES(?,?,?,?)", (*job, reason))
            return bool(changed)

    def usage(self, job):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT attempts,tokens FROM runs WHERE project=? AND number=? AND comment=?", job).fetchone()

    def reserve(self, job, tokens, *, token_limit, attempt_limit):
        if any(type(n) is not int or not 0 < n < 2**63 for n in (tokens, token_limit, attempt_limit)):
            raise ValueError("Expected positive shepherd budget and attempt counts")
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(db.execute("""UPDATE runs SET attempts=attempts+1,tokens=tokens+?
                WHERE project=? AND number=? AND comment=? AND status='active' AND attempts<? AND tokens<=?""",
                                   (tokens, *job, attempt_limit, token_limit - tokens)).rowcount)

    def admit_push(self, job, head, candidate):
        """Admit an in-flight push atomically with respect to stop and requester revocation."""
        if not valid_sha(head) or not valid_sha(candidate):
            raise ValueError("Expected exact push revisions")
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(db.execute("""INSERT OR IGNORE INTO pushes(project,number,comment,head,candidate)
                       SELECT project,number,comment,?,? FROM runs
                       WHERE project=? AND number=? AND comment=? AND status='active'""",
                       (head, candidate, *job)).rowcount)

    def admitted(self, job, candidate):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM pushes WHERE project=? AND number=? AND comment=? AND candidate=?",
                              (*job, candidate)).fetchone() is not None

    def inactive_pushes(self, project):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT number,comment,candidate FROM pushes JOIN runs USING(project,number,comment)
                       WHERE project=? AND status!='active' AND confirmed=0""", (project,)).fetchall()

    def settle_push(self, job, candidate):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE pushes SET confirmed=1 WHERE project=? AND number=? AND comment=? AND candidate=?",
                       (*job, candidate))

    def request_review(self, job, head):
        if not valid_sha(head):
            raise ValueError("Expected an exact review head")
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(db.execute("""INSERT OR IGNORE INTO reviews(project,number,comment,head,status)
                SELECT project,number,comment,?,'queued' FROM runs
                WHERE project=? AND number=? AND comment=? AND status='active'""", (head, *job)).rowcount)

    def review_result(self, job, head):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT result FROM reviews WHERE project=? AND number=? AND comment=? AND head=?",
                             (*job, head)).fetchone()
            return json.loads(row[0]) if row and row[0] else None

    def pending_reviews(self):
        """Queued reviews of active jobs, oldest first. The poller runs at most one per cycle: the
        first whose change it has just read completely, both in discovery and again just before
        dispatch, so one unreadable change blocks no other."""
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT project,number,comment,head,actor FROM reviews
                JOIN runs USING(project,number,comment) WHERE runs.status='active' AND reviews.status='queued'
                ORDER BY reviews.rowid""").fetchall()

    def closed(self, project, open_numbers):
        """End the adoptions of changes a complete listing no longer shows as open. Their threads
        are no longer read, so no stop could reach them: queued reviews settle as closed and the
        run is blocked, which ends its budget. A reopened change needs a new /shepherd."""
        open_numbers = set(open_numbers)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for number, comment in db.execute("SELECT number,comment FROM runs WHERE project=? AND status='active'",
                                              (project,)).fetchall():
                if number in open_numbers:
                    continue
                db.execute("""UPDATE reviews SET status='done', result=json_object('state','closed','head',head,
                    'findings',json_array()) WHERE project=? AND number=? AND comment=? AND status='queued'""",
                           (project, number, comment))
                db.execute("""UPDATE runs SET status='blocked',finished=? WHERE project=? AND number=? AND comment=?
                    AND status='active'""", (time.time(), project, number, comment))

    def start_review(self, job, head, base, limit):
        """Only the locked poller calls this. A failed reservation is a durable answer to the worker."""
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("""UPDATE reviews SET status='running' WHERE project=? AND number=? AND comment=?
                AND head=? AND status='queued'""", (*job, head))
            if not row.rowcount:
                return False
            charged = db.execute("""UPDATE runs SET tokens=tokens+? WHERE project=? AND number=? AND comment=?
                AND status='active' AND tokens<=?""", (base, *job, limit-base))
            if charged.rowcount:
                return True
            self._result(db, job, head, dict(state="over-budget", head=head, findings=[]))
            return False

    @staticmethod
    def _result(db, job, head, result):
        db.execute("""UPDATE reviews SET status='done',result=? WHERE project=? AND number=? AND comment=?
            AND head=? AND status='running'""", (json.dumps(result), *job, head))

    def reviewed(self, job, head, result):
        with closing(sqlite3.connect(self.path)) as db, db:
            self._result(db, job, head, result)

    def interrupted(self):
        """The poller owns its instance lock and has ended outstanding reviewer children on restart."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""UPDATE reviews SET status='done',
                result=json_object('state','interrupted','head',head,'findings',json_array()) WHERE status='running'""")
