"""Per-change automatic review preferences and their project policy ceiling."""
from dataclasses import replace
from datetime import datetime
import time

COMMANDS = {"/review subscribe": "auto-subscribe", "/review unsubscribe": "auto-unsubscribe",
            "/review status": "auto-status"}
KINDS = frozenset(COMMANDS.values())
RECEIPT_HEADING = "Automatic review setting · request "

SCHEMA = """CREATE TABLE IF NOT EXISTS automatic_review_preferences (
    project TEXT NOT NULL, number INTEGER NOT NULL, preference TEXT NOT NULL,
    actor INTEGER NOT NULL, created REAL NOT NULL, comment INTEGER NOT NULL,
    PRIMARY KEY(project, number))"""
CLOSURES = """CREATE TABLE IF NOT EXISTS automatic_review_conversations (
    project TEXT NOT NULL, number INTEGER NOT NULL, is_open INTEGER NOT NULL, closed_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(project, number))"""


def permitted(project):
    policy = project.auto_review
    return bool(policy.contributors and policy.target_branches)


def read(db, project, number):
    return db.execute("""SELECT preference, actor FROM automatic_review_preferences
                         WHERE project=? AND number=?""", (project.key, number)).fetchone()


def activation(db, project):
    row = db.execute("SELECT since FROM activations WHERE project=?", (project.key,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def recorded(db, project, number, comment):
    return db.execute("SELECT 1 FROM requests WHERE project=? AND number=? AND comment=?",
                      (project.key, number, comment)).fetchone() is not None


def ignore(db, job):
    db.execute("""INSERT OR IGNORE INTO requests (project, number, comment, status)
                  VALUES (?, ?, ?, 'ignored')""", job)


def record(db, project, number, comment, kind, actor, created, *, acknowledge=False):
    """Store a verified command and its preference together in the caller's database."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        job = project.key, number, comment
        cutoff = db.execute("""SELECT closed_at FROM automatic_review_conversations
                               WHERE project=? AND number=?""", job[:2]).fetchone()
        if cutoff and created <= cutoff[0]:
            ignore(db, job)
            return False
        if not db.execute("""INSERT OR IGNORE INTO requests (project, number, comment, status)
            VALUES (?, ?, ?, 'queued')""", job).rowcount:
            return False
        db.execute("INSERT INTO tiers VALUES (?,?,?,?)", (*job, kind))
        if acknowledge:
            db.execute("INSERT INTO acknowledgements (project, number, comment) VALUES (?,?,?)", job)
        preference = {"auto-unsubscribe": "stopped", "auto-subscribe": "subscribed"}.get(kind)
        if preference == "stopped" or (preference == "subscribed" and permitted(project)):
            db.execute("""INSERT INTO automatic_review_preferences VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project, number) DO UPDATE SET
                    preference=excluded.preference, actor=excluded.actor,
                    created=excluded.created, comment=excluded.comment
                WHERE (excluded.created, excluded.comment) >
                      (automatic_review_preferences.created, automatic_review_preferences.comment)""",
                       (project.key, number, preference, actor, created, comment))
        return True


def reconcile_open(db, project, numbers, complete):
    """Remember closure independently of preference and command dedupe rows."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = {row[0] for row in db.execute("""SELECT number FROM automatic_review_conversations
                                                   WHERE project=? AND is_open=1""", (project.key,))}
        db.executemany("""INSERT INTO automatic_review_conversations (project, number, is_open)
                          VALUES (?, ?, 1) ON CONFLICT(project, number) DO UPDATE SET is_open=1""",
                       [(project.key, number) for number in numbers - previous])
        if complete:
            closed = [(project.key, number) for number in previous - numbers]
            cutoff = time.time()
            db.executemany("""UPDATE automatic_review_conversations SET is_open=0, closed_at=max(closed_at, ?)
                              WHERE project=? AND number=?""", [(cutoff, *job) for job in closed])
            db.executemany("DELETE FROM automatic_review_preferences WHERE project=? AND number=?", closed)


def effective(project, preference):
    if not permitted(project) or (preference and preference[0] == "stopped"):
        return "manual"
    if project.auto_review.mode != "manual":
        return project.auto_review.mode
    if preference and preference[0] == "subscribed" and preference[1] in project.requesters:
        return "on-push"
    return "manual"


def as_project(project, mode):
    return project if project.auto_review.mode == mode else replace(
        project, auto_review=replace(project.auto_review, mode=mode))
