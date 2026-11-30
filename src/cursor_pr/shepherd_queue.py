"""Private, durable handoff between the poller and its separately credentialed shepherd."""
from contextlib import closing, contextmanager
from copy import copy
from datetime import datetime, timezone
import json
import re
import sqlite3
import time

from .credentials import private_directory
from .shepherd_client import PUSH_ABSENT, PUSH_UNKNOWN, recovery_receipt
from .source import valid_sha


def bound(binding, base, revision, policy):
    # The review records the effective guidance it applied. A review without one is never bound.
    return (isinstance(binding, dict) and set(binding) == {"base", "revision", "policy", "guidance", "default_branch"}
            and (binding["base"], binding["revision"], binding["policy"]) == (base, revision, policy)
            and isinstance(binding["guidance"], str) and re.fullmatch("[0-9a-f]{64}", binding["guidance"]) is not None
            and isinstance(binding["default_branch"], str) and binding["default_branch"] != "")


class ShepherdQueue:
    directory = staticmethod(private_directory)

    def __init__(self, directory):
        self.path = self.directory(directory) / "shepherd.sqlite3"
        self.connection = None
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS activations(project TEXT PRIMARY KEY, since TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS commands(project TEXT, number INTEGER, last INTEGER,
                    PRIMARY KEY(project,number));
                CREATE TABLE IF NOT EXISTS runs(project TEXT, number INTEGER, comment INTEGER,
                    actor INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    tokens INTEGER NOT NULL DEFAULT 0, finished REAL, PRIMARY KEY(project,number,comment));
                CREATE TABLE IF NOT EXISTS handoff_runs(project TEXT, number INTEGER, comment INTEGER,
                    deadline REAL NOT NULL, holder TEXT, PRIMARY KEY(project,number,comment));
                CREATE TRIGGER IF NOT EXISTS handoff_deadline AFTER INSERT ON runs BEGIN
                    INSERT INTO handoff_runs(project,number,comment,deadline)
                    VALUES(NEW.project,NEW.number,NEW.comment,unixepoch()+86400);
                END;
                CREATE TABLE IF NOT EXISTS repair_reservations(project TEXT, number INTEGER, comment INTEGER,
                    head TEXT, PRIMARY KEY(project,number,comment,head));
                CREATE TABLE IF NOT EXISTS handoff_pushes(project TEXT, number INTEGER, comment INTEGER,
                    head TEXT, candidate TEXT, kind TEXT, PRIMARY KEY(project,number,comment,head));
                CREATE TABLE IF NOT EXISTS handoff_rechecks(project TEXT, number INTEGER, comment INTEGER,
                    candidate TEXT, attempts INTEGER, next_probe REAL, disposition TEXT,
                    PRIMARY KEY(project,number,comment,candidate));
                CREATE TABLE IF NOT EXISTS handoff_grants(project TEXT, number INTEGER, comment INTEGER,
                    verb TEXT, operation TEXT, fingerprint TEXT, PRIMARY KEY(project,number,comment,verb,operation));
                CREATE TABLE IF NOT EXISTS handoff_push_receipts(project TEXT, number INTEGER, comment INTEGER,
                    candidate TEXT, kind TEXT, message TEXT, delivery TEXT DEFAULT 'pending',
                    PRIMARY KEY(project,number,comment,candidate));
                CREATE TABLE IF NOT EXISTS handoff_review_policies(
                    project TEXT PRIMARY KEY, revision TEXT NOT NULL, policy TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS handoff_evidence(project TEXT, number INTEGER, comment INTEGER,
                    obligation TEXT NOT NULL, watermark INTEGER NOT NULL, revision TEXT NOT NULL, policy TEXT NOT NULL,
                    state TEXT NOT NULL, expires REAL NOT NULL, result TEXT, PRIMARY KEY(project,number,comment));
                CREATE TABLE IF NOT EXISTS handoff_recovery_receipts(project TEXT, number INTEGER, comment INTEGER,
                    candidate TEXT, kind TEXT, delivery TEXT DEFAULT 'pending',
                    PRIMARY KEY(project,number,comment,candidate,kind));
                CREATE TABLE IF NOT EXISTS handoff_receipts(project TEXT, number INTEGER, comment INTEGER,
                    head TEXT, delivery TEXT DEFAULT 'pending', PRIMARY KEY(project,number,comment));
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
                CREATE TABLE IF NOT EXISTS ledger_marks(name TEXT PRIMARY KEY, value INTEGER NOT NULL);
                -- Reviews stored before the policy-finding count was kept: the first open of this
                -- version records the highest existing review, once.
                INSERT OR IGNORE INTO ledger_marks SELECT 'policy_counted_after', COALESCE(MAX(rowid), 0) FROM reviews;
            """)

    @contextmanager
    def _db(self, *, immediate=False):
        if self.connection is not None:
            yield self.connection
            return
        with closing(sqlite3.connect(self.path)) as db, db:
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def transaction(self):
        """Bind authorization, ownership, debits and their results to one SQLite transaction."""
        with self._db(immediate=True) as db:
            queue = copy(self)
            queue.connection = db
            yield queue

    def expire_handoffs(self):
        # Pre-API adoptions have no trusted start time or worker identity. Preserve
        # their history and spent budget and require a fresh human adoption at cutover.
        rows = self.connection.execute("""SELECT project,number,comment FROM runs
            WHERE status='active' AND NOT EXISTS (SELECT 1 FROM handoff_runs h
                WHERE h.project=runs.project AND h.number=runs.number AND h.comment=runs.comment
                AND h.deadline>?)""", (time.time(),)).fetchall()
        for job in rows:
            if self.finish(job, "blocked", reason="Handoff deadline expired or predates the API. A new adoption is required."):
                self.connection.execute("""UPDATE handoff_evidence SET state='available'
                    WHERE project=? AND number=? AND comment=? AND state='observed'""", job)

    def hold_check(self, job, obligation, revision, policy):
        head = obligation["head"]
        review = self.review_result(job, head)
        if (self.requester(job) is None or not review or review.get("head") != head
                or review.get("state") not in ("empty", "reviewed")
                or review.get("findings") != [] or review.get("omitted_findings") or review.get("policy_findings")
                or not bound(review.get("recheck_binding"), obligation["base"], revision, policy)
                or self.latest_push(job) != (head, 1)):
            return False
        raw = json.dumps(obligation, sort_keys=True)
        stored = self.connection.execute("""SELECT obligation FROM handoff_evidence
            WHERE project=? AND number=? AND comment=? AND state='observed' AND revision=? AND policy=?""",
                                         (*job, revision, policy)).fetchone()
        if stored is not None:
            old_raw, = stored
            old_head = json.loads(old_raw)["head"]
            if old_head == head:
                return old_raw == raw
            # The new head is the latest confirmed push checked above. Require the old one
            # still to be an earlier confirmed admission, then replace only its observation.
            earlier = self.connection.execute("""SELECT 1 FROM pushes
                WHERE project=? AND number=? AND comment=? AND candidate=? AND confirmed=1""",
                                              (*job, old_head)).fetchone()
            if not earlier:
                return False
            return bool(self.connection.execute("""UPDATE handoff_evidence SET obligation=?
                WHERE project=? AND number=? AND comment=? AND state='observed' AND obligation=?
                AND EXISTS(SELECT 1 FROM handoff_runs h WHERE h.project=handoff_evidence.project
                    AND h.number=handoff_evidence.number AND h.comment=handoff_evidence.comment AND h.deadline>?)""",
                                                (raw, *job, old_raw, time.time())).rowcount)
        # A policy change revokes the earlier observation. A later head that a review bound
        # under the current policy replaces only that revoked row; a finished one stays.
        return bool(self.connection.execute("""INSERT INTO handoff_evidence
            SELECT project,number,comment,?,?,?,?,'observed',deadline+86400,NULL FROM handoff_runs
            WHERE project=? AND number=? AND comment=? AND deadline>?
            ON CONFLICT(project,number,comment) DO UPDATE SET obligation=excluded.obligation,
                watermark=excluded.watermark, revision=excluded.revision, policy=excluded.policy,
                state='observed', expires=excluded.expires, result=NULL
            WHERE handoff_evidence.state='revoked'""",
                                            (raw, self.watermark(*job[:2]), revision, policy, *job, time.time())).rowcount)

    def recheck(self, job, project, settings, policy, result=None):
        row = self.connection.execute("""SELECT r.actor,r.status,e.state,e.obligation,e.watermark,e.revision,
                e.policy,e.expires,e.result FROM handoff_evidence e JOIN runs r USING(project,number,comment)
            WHERE e.project=? AND e.number=? AND e.comment=?""", job).fetchone()
        if row is None:
            return None
        actor, status, state, raw, watermark, revision, original_policy, expires, previous = row
        obligation = json.loads(raw)
        if (status != "blocked" or self.latest_push(job) != (obligation["head"], 1) or actor not in project.requesters or not settings.permits(actor)
                or revision != settings.identity or original_policy != policy
                or watermark != self.watermark(*job[:2]) or time.time() >= expires):
            return None
        if result is None and state == "done":
            return {"result": "historical", "historical_result": previous, "obligation": obligation}
        if result is None and state == "available":
            self.connection.execute("""UPDATE handoff_evidence SET state='reading'
                WHERE project=? AND number=? AND comment=?""", job)
            review = self.review_result(job, obligation["head"]) or {}
            return {"obligation": obligation, "watermark": watermark,
                    "default_branch": (review.get("recheck_binding") or {}).get("default_branch")}
        if result is not None and state == "reading":
            review = self.review_result(job, obligation["head"])
            if result == "passed" and (not isinstance(review, dict) or review.get("policy_findings")):
                result = "unconfirmed"  # A governance finding on the head is never certified clean.
            self.connection.execute("""UPDATE handoff_evidence SET state='done',result=?
                WHERE project=? AND number=? AND comment=?""", (result, *job))
            return {"result": result, "obligation": obligation}
        return None

    def publish_recheck_policies(self, revision, policies, *, ttl=600):
        """The reviewer projects only versioned nonsecret digests into the shared ledger."""
        with self._db(immediate=True) as db:
            db.execute("DELETE FROM handoff_review_policies")
            expires = time.time() + ttl
            db.executemany("INSERT INTO handoff_review_policies VALUES (?,?,?,?)",
                           [(key, revision, digest, expires) for key, digest in policies.items()])
            db.execute("""UPDATE handoff_evidence SET state='revoked'
                WHERE state IN ('observed','available','reading') AND EXISTS (
                    SELECT 1 FROM handoff_review_policies p WHERE p.project=handoff_evidence.project
                    AND (p.revision!=handoff_evidence.revision OR p.policy!=handoff_evidence.policy))""")

    def recheck_policy(self, project, revision):
        row = self.connection.execute("""SELECT policy FROM handoff_review_policies
            WHERE project=? AND revision=? AND expires>?""", (project, revision, time.time())).fetchone()
        return row[0] if row else None

    def available(self, project, holder):
        return self.connection.execute("""SELECT project,number,comment,actor FROM runs
            JOIN handoff_runs USING(project,number,comment) WHERE project=? AND status='active'
            AND (holder IS NULL OR holder=?) ORDER BY runs.rowid""", (project, holder)).fetchall()

    def claim(self, job, holder):
        return bool(self.connection.execute("""UPDATE handoff_runs SET holder=?
            WHERE project=? AND number=? AND comment=? AND (holder IS NULL OR holder=?)
            AND EXISTS(SELECT 1 FROM runs WHERE project=? AND number=? AND comment=? AND status='active')""",
                                            (holder, *job, holder, *job)).rowcount)

    def owns(self, job, holder):
        return self.connection.execute("""SELECT 1 FROM handoff_runs WHERE project=? AND number=?
            AND comment=? AND holder=?""", (*job, holder)).fetchone() is not None

    def grant(self, job, verb, operation, fingerprint, mutation):
        # A grant can replay only in the same live caller operation after its fresh authorization.
        # A restarted worker uses a new operation and cannot repeat the model or forge side effect.
        key = (*job, verb, operation)
        row = self.connection.execute("""SELECT fingerprint FROM handoff_grants WHERE project=? AND
            number=? AND comment=? AND verb=? AND operation=?""", key).fetchone()
        if row is not None:
            return row[0] == fingerprint
        if not mutation():
            return False
        self.connection.execute("INSERT INTO handoff_grants VALUES(?,?,?,?,?,?)", (*key, fingerprint))
        return True

    def landed(self, job, candidate, authorized):
        row = self.connection.execute("""SELECT kind FROM handoff_pushes WHERE project=? AND number=?
            AND comment=? AND candidate=?""", (*job, candidate)).fetchone()
        if not row:
            return False
        kind, = row
        # Confirm the push and queue its review in the same transaction: a review of the candidate
        # is accepted only once it is observed on the forge.
        self.settle_push(job, candidate)
        self.supersede_receipt(self.connection, job, candidate, PUSH_ABSENT)
        review_pending = authorized and self.can_request_head(job, candidate)
        if review_pending:
            self.request_review(job, candidate)
        disposition = "Independent review requested." if review_pending else "Adoption ended."
        undo = "git revert " + ("-m 1 " if kind == "merge" else "") + candidate
        message = f"Pushed {kind} commit `{candidate}`. {disposition} Undo with `{undo}`."
        self.connection.execute("""INSERT OR IGNORE INTO handoff_push_receipts
            (project,number,comment,candidate,kind,message) VALUES(?,?,?,?,?,?)""",
                                (*job, candidate, kind, message))
        return True

    def pending_receipts(self, project, holder):
        return self.connection.execute("""SELECT number,comment,t.kind,t.message,t.candidate FROM handoff_push_receipts t
            JOIN handoff_runs h USING(project,number,comment) WHERE project=? AND holder=? AND delivery='pending'
            UNION ALL SELECT number,comment,r.status,o.reason,t.head FROM handoff_receipts t
            JOIN runs r USING(project,number,comment) JOIN outcomes o USING(project,number,comment)
            JOIN handoff_runs h USING(project,number,comment) WHERE project=? AND holder=? AND delivery='pending'
            LIMIT 50""", (project, holder, project, holder)).fetchall()

    def pending_recovery_receipts(self, project, holder):
        # A separate listing: a worker that predates recovery receipts never asks for it, so it
        # cannot mistake one for a terminal receipt.
        self.expire_probes(project, time.time())
        # The absence notice resolves the unknown one only when that notice is known to be
        # posted. Its grant may have committed with no forge request after it.
        return self.connection.execute("""SELECT number,comment,t.kind,
                CASE WHEN t.kind=? THEN
                    'Push outcome was unknown when automatic reconciliation ended for candidate `' || t.candidate ||
                    '`. Maintainer inspection is required while the outcome remains unknown.'
                WHEN EXISTS(SELECT 1 FROM handoff_recovery_receipts u WHERE u.project=t.project
                    AND u.number=t.number AND u.comment=t.comment AND u.candidate=t.candidate
                    AND u.kind=? AND u.delivery='delivered') THEN
                    'The final probe report confirmed candidate `' || t.candidate ||
                    '` was absent. This resolves the earlier unknown outcome.'
                ELSE 'The final probe report confirmed candidate `' || t.candidate ||
                    '` was absent after automatic reconciliation ended. If a notice reported this outcome '
                    || 'as unknown, this supersedes it.' END,t.candidate
            FROM handoff_recovery_receipts t JOIN handoff_runs h USING(project,number,comment)
            WHERE project=? AND holder=? AND delivery IN ('pending','claimed')
            LIMIT 50""", (PUSH_UNKNOWN, PUSH_UNKNOWN, project, holder)).fetchall()

    def take_receipt(self, job, event):
        if recovery_receipt(event) is None:
            return self.set_delivery(job, event, "pending", "uncertain")
        # A restarted worker may resume this claim. Only the later freshness grant may post.
        return (self.set_delivery(job, event, "pending", "claimed")
                or self.set_delivery(job, event, "claimed", "claimed"))

    def receipt_current(self, job, event):
        if (receipt := recovery_receipt(event)) is None:
            return False
        kind, candidate = receipt
        # A successful claim can race a delayed final probe report before the forge request starts.
        return self.connection.execute("""SELECT 1 FROM handoff_recovery_receipts r
            JOIN pushes p USING(project,number,comment,candidate)
            LEFT JOIN handoff_push_receipts l USING(project,number,comment,candidate)
            WHERE r.project=? AND r.number=? AND r.comment=? AND r.candidate=? AND r.kind=? AND r.delivery IN ('claimed','uncertain')
            AND ((r.kind=? AND p.confirmed=0) OR (r.kind=? AND p.confirmed=1 AND l.candidate IS NULL))""",
                                       (*job, candidate, kind, PUSH_UNKNOWN, PUSH_ABSENT)).fetchone() is not None

    def set_delivery(self, job, event, old, new):
        if (receipt := recovery_receipt(event)) is not None:
            kind, candidate = receipt
            return bool(self.connection.execute("""UPDATE handoff_recovery_receipts SET delivery=?
                WHERE project=? AND number=? AND comment=? AND candidate=? AND kind=? AND delivery=?""",
                                                (new, *job, candidate, kind, old)).rowcount)
        if event == "terminal":
            return bool(self.connection.execute("""UPDATE handoff_receipts SET delivery=?
                WHERE project=? AND number=? AND comment=? AND delivery=?""", (new, *job, old)).rowcount)
        return bool(self.connection.execute("""UPDATE handoff_push_receipts SET delivery=?
            WHERE project=? AND number=? AND comment=? AND candidate=? AND delivery=?""",
                                            (new, *job, event, old)).rowcount)

    def reserve_head(self, job, head, tokens, *, token_limit, attempt_limit):
        if self.connection.execute("SELECT 1 FROM repair_reservations WHERE project=? AND number=? AND comment=? AND head=?",
                                   (*job, head)).fetchone():
            return False
        if not self.reserve(job, tokens, token_limit=token_limit, attempt_limit=attempt_limit):
            return False
        self.connection.execute("INSERT INTO repair_reservations VALUES(?,?,?,?)", (*job, head))
        return True

    def admit_candidate(self, job, head, candidate, kind):
        db = self.connection
        if kind == "repair":
            eligible = db.execute("""SELECT 1 FROM repair_reservations WHERE project=? AND number=?
                AND comment=? AND head=?""", (*job, head)).fetchone()
            if not eligible:
                return False
        elif db.execute("SELECT 1 FROM handoff_pushes WHERE project=? AND number=? AND comment=? AND kind='merge'",
                        job).fetchone():
            return False
        previous = db.execute("""SELECT candidate, confirmed FROM pushes
            WHERE project=? AND number=? AND comment=? ORDER BY rowid DESC LIMIT 1""", job).fetchone()
        if previous and previous != (head, 1):
            return False
        if not self.admit_push(job, head, candidate):
            return False
        db.execute("INSERT INTO handoff_pushes VALUES(?,?,?,?,?,?)", (*job, head, candidate, kind))
        return True

    def can_request_head(self, job, head):
        # A worker can request the first review and then precisely the next admitted candidate.
        # Replays of previously requested reviews are harmless and cannot enqueue a second run.
        db = self.connection
        previous = db.execute("""SELECT candidate, confirmed FROM pushes WHERE project=? AND number=? AND comment=?
            ORDER BY rowid DESC LIMIT 1""", job).fetchone()
        if previous:
            # An admitted candidate the forge has not been seen to carry cannot be reviewed yet.
            return previous[0] == head and previous[1] == 1
        first = db.execute("""SELECT head FROM reviews WHERE project=? AND number=? AND comment=?
            ORDER BY rowid LIMIT 1""", job).fetchone()
        return first is None or first[0] == head

    def latest_push(self, job):
        return self.connection.execute("""SELECT candidate,confirmed FROM pushes
            WHERE project=? AND number=? AND comment=? ORDER BY rowid DESC LIMIT 1""", job).fetchone()

    def can_finish_head(self, job, head):
        previous = self.latest_push(job)
        return previous is None or previous == (head, 1)

    def activated(self, project):
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO activations VALUES (?,?)", (project, datetime.now(timezone.utc).isoformat()))
            return datetime.fromisoformat(db.execute("SELECT since FROM activations WHERE project=?", (project,)).fetchone()[0])

    def watermark(self, project, number):
        with self._db() as db:
            row = db.execute("SELECT last FROM commands WHERE project=? AND number=?", (project, number)).fetchone()
            return row[0] if row else 0

    def commands(self, project, number, verified, *, created=None, settings=None):
        """Apply one read atomically. Duplicate starts while active preserve the original run and its spend."""
        with self._db() as db:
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
        with self.transaction() as queue:
            queue.expire_handoffs()
            for key, number, comment, actor in queue.connection.execute(
                    "SELECT project,number,comment,actor FROM runs WHERE status='active'").fetchall():
                if key not in projects or actor not in projects[key].requesters:
                    queue.finish((key, number, comment), "blocked", reason="The adoption was disabled or its requester was revoked.")
            for key, number, comment, actor in queue.connection.execute("""SELECT e.project,e.number,e.comment,r.actor
                    FROM handoff_evidence e JOIN runs r USING(project,number,comment)
                    WHERE e.state IN ('observed','available','reading')""").fetchall():
                if key not in projects or actor not in projects[key].requesters:
                    queue.connection.execute("""UPDATE handoff_evidence SET state='revoked'
                        WHERE project=? AND number=? AND comment=?""", (key, number, comment))

    def active(self):
        with self._db() as db:
            return db.execute("SELECT project,number,comment FROM runs WHERE status='active' ORDER BY rowid").fetchall()

    def requester(self, job):
        with self._db() as db:
            row = db.execute("SELECT actor FROM runs WHERE project=? AND number=? AND comment=? AND status='active'",
                             job).fetchone()
            return row[0] if row else None

    def finish(self, job, status, *, reason=None, head=None):
        if status not in ("ready", "blocked", "failed"):
            raise ValueError("Unknown shepherd outcome")
        with self._db(immediate=True) as db:
            changed = db.execute("""UPDATE runs SET status=?,finished=? WHERE project=? AND number=?
                    AND comment=? AND status='active'""", (status, time.time(), *job)).rowcount
            if changed and reason is not None:
                db.execute("INSERT INTO outcomes VALUES(?,?,?,?)", (*job, reason))
                db.execute("""INSERT INTO handoff_receipts(project,number,comment,head)
                    SELECT project,number,comment,? FROM handoff_runs WHERE project=? AND number=? AND comment=?
                    AND holder IS NOT NULL""", (head, *job))
            return bool(changed)

    def usage(self, job):
        with self._db() as db:
            return db.execute("SELECT attempts,tokens FROM runs WHERE project=? AND number=? AND comment=?", job).fetchone()

    def reserve(self, job, tokens, *, token_limit, attempt_limit, head=None):
        if any(type(n) is not int or not 0 < n < 2**63 for n in (tokens, token_limit, attempt_limit)):
            raise ValueError("Expected positive shepherd budget and attempt counts")
        with self._db() as db:
            return bool(db.execute("""UPDATE runs SET attempts=attempts+1,tokens=tokens+?
                WHERE project=? AND number=? AND comment=? AND status='active' AND attempts<? AND tokens<=?""",
                                   (tokens, *job, attempt_limit, token_limit - tokens)).rowcount)

    def admit_push(self, job, head, candidate, *, kind=None):
        """Admit an in-flight push atomically with respect to stop and requester revocation."""
        if not valid_sha(head) or not valid_sha(candidate):
            raise ValueError("Expected exact push revisions")
        with self._db() as db:
            return bool(db.execute("""INSERT OR IGNORE INTO pushes(project,number,comment,head,candidate)
                       SELECT project,number,comment,?,? FROM runs
                       WHERE project=? AND number=? AND comment=? AND status='active'""",
                       (head, candidate, *job)).rowcount)

    def admitted(self, job, candidate):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM pushes WHERE project=? AND number=? AND comment=? AND candidate=?",
                              (*job, candidate)).fetchone() is not None

    def inactive_pushes(self, project):
        with self._db() as db:
            return db.execute("""SELECT number,comment,candidate FROM pushes JOIN runs USING(project,number,comment)
                       WHERE project=? AND status!='active' AND confirmed=0""", (project,)).fetchall()

    def expire_probes(self, project, now):
        self.connection.execute("""UPDATE handoff_rechecks SET disposition='needs-human'
            WHERE project=? AND attempts>=3 AND next_probe<=? AND disposition='pending'
            AND EXISTS(SELECT 1 FROM pushes p WHERE p.project=handoff_rechecks.project
                AND p.number=handoff_rechecks.number AND p.comment=handoff_rechecks.comment
                AND p.candidate=handoff_rechecks.candidate AND p.confirmed=0)""", (project, now))
        # The ledger already has the exact candidate primary key. The worker's optional journal
        # can be corrupt, missing or behind without losing the exhausted candidate's receipt.
        self.connection.execute("""INSERT OR IGNORE INTO handoff_recovery_receipts
            (project,number,comment,candidate,kind) SELECT project,number,comment,candidate,? FROM handoff_rechecks
            JOIN pushes USING(project,number,comment,candidate)
            WHERE project=? AND disposition='needs-human' AND confirmed=0""", (PUSH_UNKNOWN, project))

    def pending_probes(self, project, holder):
        now = time.time()
        self.expire_probes(project, now)
        return self.connection.execute("""SELECT p.number,p.comment,p.candidate FROM pushes p
            JOIN runs r USING(project,number,comment) JOIN handoff_runs h USING(project,number,comment)
            LEFT JOIN handoff_rechecks t USING(project,number,comment,candidate)
            WHERE p.project=? AND h.holder=? AND r.status!='active' AND p.confirmed=0
            AND (t.attempts IS NULL OR (t.attempts<3 AND t.next_probe<=?))""",
                                       (project, holder, now)).fetchall()

    def reserve_probe(self, job, candidate):
        """Reserve the next forge probe; return its number (1-3), or 0 when none is left or due."""
        now = time.time()
        reserved = bool(self.connection.execute("""INSERT INTO handoff_rechecks
            SELECT p.project,p.number,p.comment,p.candidate,1,?,'pending' FROM pushes p
            JOIN runs r USING(project,number,comment) WHERE p.project=? AND p.number=? AND p.comment=?
            AND p.candidate=? AND p.confirmed=0 AND r.status!='active'
            ON CONFLICT(project,number,comment,candidate) DO UPDATE
            SET attempts=attempts+1,next_probe=excluded.next_probe
            WHERE attempts<3 AND next_probe<=?""", (now+60, *job, candidate, now)).rowcount)
        if not reserved:
            return 0
        return self.connection.execute("""SELECT attempts FROM handoff_rechecks WHERE project=? AND number=?
            AND comment=? AND candidate=?""", (*job, candidate)).fetchone()[0]

    def settle_absent(self, job, candidate):
        probes = self.connection.execute("""SELECT attempts FROM handoff_rechecks
            WHERE project=? AND number=? AND comment=? AND candidate=?""", (*job, candidate)).fetchone()
        if probes != (3,) or self.requester(job) is not None:
            return False
        self.settle_push(job, candidate)
        # An unknown notice already claimed may have reached the forge. Record the authoritative
        # negative outcome once, regardless of whether that notice's acknowledgement arrived.
        self.connection.execute("""INSERT OR IGNORE INTO handoff_recovery_receipts
            (project,number,comment,candidate,kind)
            SELECT project,number,comment,candidate,? FROM handoff_recovery_receipts r
            LEFT JOIN handoff_push_receipts l USING(project,number,comment,candidate)
            WHERE r.project=? AND r.number=? AND r.comment=? AND r.candidate=? AND r.kind=?
            AND r.delivery IN ('uncertain','delivered') AND l.candidate IS NULL""",
                                (PUSH_ABSENT, *job, candidate, PUSH_UNKNOWN))
        return True

    @staticmethod
    def supersede_receipt(db, job, candidate, kind):
        db.execute("""UPDATE handoff_recovery_receipts SET delivery='superseded'
                   WHERE project=? AND number=? AND comment=? AND candidate=? AND kind=? AND delivery IN ('pending','claimed')""",
                   (*job, candidate, kind))

    def settle_push(self, job, candidate):
        with self._db() as db:
            self.supersede_receipt(db, job, candidate, PUSH_UNKNOWN)
            db.execute("""UPDATE handoff_rechecks SET disposition='settled' WHERE project=? AND number=?
                AND comment=? AND candidate=?""", (*job, candidate))
            db.execute("UPDATE pushes SET confirmed=1 WHERE project=? AND number=? AND comment=? AND candidate=?",
                       (*job, candidate))

    def request_review(self, job, head):
        if not valid_sha(head):
            raise ValueError("Expected an exact review head")
        with self._db() as db:
            return bool(db.execute("""INSERT OR IGNORE INTO reviews(project,number,comment,head,status)
                SELECT project,number,comment,?,'queued' FROM runs
                WHERE project=? AND number=? AND comment=? AND status='active'""", (head, *job)).rowcount)

    def review_result(self, job, head):
        with self._db() as db:
            row = db.execute("""SELECT r.rowid, r.result, m.value FROM reviews r
                LEFT JOIN ledger_marks m ON m.name='policy_counted_after'
                WHERE r.project=? AND r.number=? AND r.comment=? AND r.head=?""", (*job, head)).fetchone()
            if not row or not row[1]:
                return None
            result = json.loads(row[1])
            # A review stored before the count was kept cannot show it had no policy finding.
            if isinstance(result, dict) and "policy_findings" not in result and row[0] <= (row[2] or 0):
                result["policy_findings"] = "unrecorded"
            return result

    def pending_reviews(self):
        """Queued reviews of active jobs, oldest first. The poller runs at most one per cycle: the
        first whose change it has just read completely, both in discovery and again just before
        dispatch, so one unreadable change blocks no other."""
        with self._db() as db:
            return db.execute("""SELECT project,number,comment,head,actor FROM reviews
                JOIN runs USING(project,number,comment) WHERE runs.status='active' AND reviews.status='queued'
                ORDER BY reviews.rowid""").fetchall()

    def closed(self, project, open_numbers):
        """End the adoptions of changes a complete listing no longer shows as open. Their threads
        are no longer read, so no stop could reach them: queued reviews settle as closed and the
        run is blocked, which ends its budget. A reopened change needs a new /shepherd."""
        open_numbers = set(open_numbers)
        with self.transaction() as queue:
            for number, comment in queue.connection.execute(
                    "SELECT number,comment FROM runs WHERE project=? AND status='active'", (project,)).fetchall():
                if number in open_numbers:
                    continue
                queue.connection.execute("""UPDATE reviews SET status='done', result=json_object('state','closed',
                    'head',head,'findings',json_array()) WHERE project=? AND number=? AND comment=? AND status='queued'""",
                                         (project, number, comment))
                queue.finish((project, number, comment), "blocked",
                             reason="The change was closed. A reopened change needs a new /shepherd.")

    def start_review(self, job, head, base, limit):
        """Only the locked poller calls this. A failed reservation is a durable answer to the worker."""
        with self._db() as db:
            row = db.execute("""UPDATE reviews SET status='running' WHERE project=? AND number=? AND comment=?
                AND head=? AND status='queued'""", (*job, head))
            if not row.rowcount:
                return False
            charged = db.execute("""UPDATE runs SET tokens=tokens+? WHERE project=? AND number=? AND comment=?
                AND status='active' AND tokens<=? AND EXISTS(SELECT 1 FROM handoff_runs h
                WHERE h.project=runs.project AND h.number=runs.number AND h.comment=runs.comment
                AND h.deadline>?)""", (base, *job, limit-base, time.time()))
            if charged.rowcount:
                return True
            self._result(db, job, head, dict(state="over-budget", head=head, findings=[]))
            return False

    @staticmethod
    def _result(db, job, head, result):
        db.execute("""UPDATE reviews SET status='done',result=? WHERE project=? AND number=? AND comment=?
            AND head=? AND status='running'""", (json.dumps(result), *job, head))

    def reviewed(self, job, head, result):
        with self._db() as db:
            self._result(db, job, head, result)

    def interrupted(self):
        """The poller owns its instance lock and has ended outstanding reviewer children on restart."""
        with self._db() as db:
            db.execute("""UPDATE reviews SET status='done',
                result=json_object('state','interrupted','head',head,'findings',json_array()) WHERE status='running'""")
