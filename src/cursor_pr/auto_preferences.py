"""Per-change automatic review preferences and their project policy ceiling."""
from dataclasses import replace
from datetime import datetime

from . import trusted

COMMANDS = {"/review subscribe": "auto-subscribe", "/review unsubscribe": "auto-unsubscribe",
            "/review status": "auto-status"}
RETRY_COMMANDS = {"auto-retry-subscribe": "/review subscribe", "auto-retry-unsubscribe": "/review unsubscribe"}
KINDS = frozenset((*COMMANDS.values(), *RETRY_COMMANDS))
RECEIPT_HEADING = "Automatic review setting · request "
RECEIPT_RULES = ("The project needs explicit contributor and target branch allowlists to enable subscriptions.",
                 "The project’s contributor, target, readiness, and same-repository rules still apply.")

SCHEMA = """CREATE TABLE IF NOT EXISTS automatic_review_preferences (
    project TEXT NOT NULL, number INTEGER NOT NULL, preference TEXT NOT NULL,
    actor INTEGER NOT NULL, created REAL NOT NULL, comment INTEGER NOT NULL,
    PRIMARY KEY(project, number))"""
CLOSURES = """CREATE TABLE IF NOT EXISTS automatic_review_conversations (
    project TEXT NOT NULL, number INTEGER NOT NULL, is_open INTEGER NOT NULL,
    needs_boundary INTEGER NOT NULL DEFAULT 0, note_high_water INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(project, number))"""
UNVERIFIED = """CREATE TABLE IF NOT EXISTS automatic_review_unverified (
    project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
    listed REAL, status INTEGER, PRIMARY KEY(project, number, comment))"""
# Failed verifications after which a status command, which changes no setting, gets no reply.
STATUS_TRIES = 3


def retry_line(command):
    return (f"The command is undecided after closure. Post `{command}` again after the reopened "
            "conversation has been checked.")


def pause_line(reason):
    return f"Automatic reviews are paused: {trusted.PAUSES[reason]}."


def receipt(comment, preference, mode, allowed, *, retry=None, paused=None):
    lines = [f"{RECEIPT_HEADING}{comment}", "", f"Change preference is {preference}.",
             f"Effective scheduling is `{mode}`.", RECEIPT_RULES[allowed]]
    if paused:
        lines.append(pause_line(paused))
    if retry:
        lines.append(retry_line(retry))
    return "\n".join(lines) + "\n"


def is_receipt(body):
    lines = body.removesuffix("\n").split("\n")
    if len(lines) not in (5, 6, 7):
        return False
    extra = lines[5:]
    if extra and extra[0] in {pause_line(reason) for reason in trusted.PAUSES}:
        extra = extra[1:]
    heading, blank, preference, mode, rules = lines[:5]
    comment = heading.removeprefix(RECEIPT_HEADING)
    return (comment != heading and comment.isascii() and comment.isdecimal() and comment[0] != "0"
            and not blank and preference in {
                f"Change preference is {name}." for name in ("subscribed", "stopped", "undecided", "project default")}
            and mode in {f"Effective scheduling is `{name}`." for name in ("on-push", "once-when-ready", "manual")}
            and rules in RECEIPT_RULES
            and (not extra or (len(extra) == 1
                               and extra[0] in {retry_line(command) for command in RETRY_COMMANDS.values()})))


def permitted(project, environ=None):
    return bool(trusted.automatic_contributors(project, environ) and project.auto_review.target_branches)


def read(db, project, number):
    return db.execute("""SELECT preference, actor FROM automatic_review_preferences
                         WHERE project=? AND number=?""", (project.key, number)).fetchone()


def boundary_pending(db, project, number):
    row = db.execute("""SELECT needs_boundary FROM automatic_review_conversations
                        WHERE project=? AND number=?""", (project.key, number)).fetchone()
    return bool(row and row[0])


def observe_boundary(db, project, number, high_water):
    with db:
        # Only the first read of the reopened conversation sets it: a command posted after that read
        # was posted after the reopening, even if a later pass still fails to verify another note.
        db.execute("""UPDATE automatic_review_conversations SET note_high_water=?
                      WHERE project=? AND number=? AND is_open=1 AND needs_boundary=1 AND note_high_water<0""",
                   (high_water, project.key, number))


def seal_boundary(db, project, number):
    with db:
        db.execute("""UPDATE automatic_review_conversations SET needs_boundary=0
                      WHERE project=? AND number=? AND is_open=1 AND needs_boundary=1""", (project.key, number))


def activation(db, project):
    row = db.execute("SELECT since FROM activations WHERE project=?", (project.key,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def recorded(db, project, number, comment):
    return db.execute("SELECT 1 FROM requests WHERE project=? AND number=? AND comment=?",
                      (project.key, number, comment)).fetchone() is not None


def ignore(db, job):
    db.execute("""INSERT OR IGNORE INTO requests (project, number, comment, status)
                  VALUES (?, ?, ?, 'ignored')""", job)
    db.execute("DELETE FROM automatic_review_unverified WHERE project=? AND number=? AND comment=?", job)


def unverified(db, job, *, status=False, counted=True, listed=None, carried=False):
    """Keep a command whose verification failed for another try, and return whether it was given up.

    A status command, and a command carried over a closure (carried), are given up after STATUS_TRIES
    failures, so a note that can never be verified stops costing a forge read each poll and cannot hold
    a reopened change back for good. listed is its creation time as the conversation list gives it,
    kept so a closure can tell whether the stored setting has already superseded it."""
    with db:
        tries = db.execute("""INSERT INTO automatic_review_unverified (project, number, comment, tries, listed, status)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(project, number, comment) DO UPDATE SET tries=tries+excluded.tries,
            listed=COALESCE(excluded.listed, listed), status=excluded.status
            RETURNING tries""", (*job, int(counted), listed, int(status))).fetchone()[0]
    if (status or carried) and tries >= STATUS_TRIES:
        with db:
            ignore(db, job)
        return True
    return False


def boundary_high_water(db, project, number):
    row = db.execute("""SELECT note_high_water FROM automatic_review_conversations
                        WHERE project=? AND number=?""", (project.key, number)).fetchone()
    return row[0] if row else -1


def record(db, project, number, comment, kind, actor, created, *, acknowledge=False):
    """Store a verified command and its preference together in the caller's database."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        job = project.key, number, comment
        boundary = db.execute("""SELECT note_high_water, is_open FROM automatic_review_conversations
                                 WHERE project=? AND number=?""", job[:2]).fetchone()
        # A command present at the reopening boundary could have preceded the close, and one read
        # while the change is confirmed closed did.
        undecided = (boundary and (comment <= boundary[0] or not boundary[1])
                     and kind in ("auto-subscribe", "auto-unsubscribe"))
        if undecided:
            kind = "auto-retry-" + kind.removeprefix("auto-")
        # The author is kept, so a requester removed before the answer is posted gets none.
        if not db.execute("""INSERT OR IGNORE INTO requests (project, number, comment, status, requester)
            VALUES (?, ?, ?, 'queued', ?)""", (*job, actor)).rowcount:
            return False
        db.execute("INSERT INTO tiers VALUES (?,?,?,?)", (*job, kind))
        db.execute("DELETE FROM automatic_review_unverified WHERE project=? AND number=? AND comment=?", job)
        if acknowledge:
            db.execute("INSERT INTO acknowledgements (project, number, comment) VALUES (?,?,?)", job)
        preference = {"auto-unsubscribe": "stopped", "auto-subscribe": "subscribed",
                      "auto-retry-unsubscribe": "undecided"}.get(kind)
        if preference in ("stopped", "undecided") or (preference == "subscribed" and permitted(project)):
            db.execute("""INSERT INTO automatic_review_preferences VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project, number) DO UPDATE SET
                    preference=excluded.preference, actor=excluded.actor,
                    created=excluded.created, comment=excluded.comment
                WHERE CASE WHEN 'undecided' IN (excluded.preference, automatic_review_preferences.preference)
                    THEN excluded.comment > automatic_review_preferences.comment
                    ELSE (excluded.created, excluded.comment) >
                         (automatic_review_preferences.created, automatic_review_preferences.comment)
                    END""",
                       (project.key, number, preference, actor, created, comment))
        return True


def closure_candidates(db, project, numbers):
    """Changes recorded as open that a complete listing no longer shows."""
    return {row[0] for row in db.execute("""SELECT number FROM automatic_review_conversations
                                            WHERE project=? AND is_open=1""", (project.key,))} - set(numbers)


def with_setting(db, project, numbers):
    """The changes among numbers that have a stored setting or a command still to verify."""
    held = {row[0] for row in db.execute("""SELECT number FROM automatic_review_preferences WHERE project=?
        UNION SELECT number FROM automatic_review_unverified WHERE project=?""", (project.key, project.key))}
    return held & set(numbers)


def reconcile_open(db, project, numbers, complete, *, confirmed=None):
    """Remember closure independently of preference and command dedupe rows.

    confirmed, when given, is the set of missing changes whose own state read showed them closed:
    only those are closed. A change a listing left out but that is still open keeps its setting."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = {row[0] for row in db.execute("""SELECT number FROM automatic_review_conversations
                                                   WHERE project=? AND is_open=1""", (project.key,))}
        db.executemany("""INSERT INTO automatic_review_conversations (project, number, is_open)
                          VALUES (?, ?, 1) ON CONFLICT(project, number) DO UPDATE SET is_open=1""",
                       [(project.key, number) for number in numbers - previous])
        if complete:
            missing = previous - numbers
            close_changes(db, project, missing if confirmed is None else missing & confirmed)


def close_changes(db, project, numbers):
    """Record the closure of changes still recorded as open, inside the caller's transaction."""
    still = {row[0] for row in db.execute("""SELECT number FROM automatic_review_conversations
                                             WHERE project=? AND is_open=1""", (project.key,))}
    closed = [(project.key, number) for number in sorted(set(numbers) & still)]
    # A status request still to verify asked about the closed conversation: it is not answered after a
    # reopening. A command still to verify that the stored setting already supersedes can never win:
    # drop it, or it would come back as an undecided stop after a reopening.
    # A kept command starts its tries afresh: after the reopening it has STATUS_TRIES of its own.
    db.executemany("UPDATE automatic_review_unverified SET tries=0 WHERE project=? AND number=?", closed)
    for key, number in closed:
        # A row from before the upgrade (NULL kind) is settled as ignored too, as it was then.
        for (comment,) in db.execute("""SELECT comment FROM automatic_review_unverified
                WHERE project=? AND number=? AND (status IS NULL OR status=1)""", (key, number)).fetchall():
            ignore(db, (key, number, comment))
        for comment, listed in db.execute("""SELECT comment, listed FROM automatic_review_unverified
                WHERE project=? AND number=? AND listed IS NOT NULL""", (key, number)).fetchall():
            if supersedes(db, project, number, comment, listed):
                ignore(db, (key, number, comment))
    # -1: the reopened conversation has not been read yet. Its first read sets the boundary.
    db.executemany("""UPDATE automatic_review_conversations SET is_open=0, needs_boundary=1,
                      note_high_water=-1 WHERE project=? AND number=?""", closed)
    db.executemany("DELETE FROM automatic_review_preferences WHERE project=? AND number=?", closed)
    # The other commands not yet verified stay pending. They predate the closure, so once verified after
    # a reopening they fall at or below its boundary and count as undecided: a stop still pauses.


def close_confirmed(db, project, numbers):
    with db:
        db.execute("BEGIN IMMEDIATE")
        close_changes(db, project, numbers)


def supersedes(db, project, number, comment, listed):
    """Whether the stored setting is certainly newer than an unresolved command.

    listed is the command's creation time as the conversation list gives it, in whole seconds. The
    command is older by both orders a newer command can win by: its comment ID and its creation time."""
    row = db.execute("""SELECT comment, created FROM automatic_review_preferences
                        WHERE project=? AND number=?""", (project.key, number)).fetchone()
    return bool(row) and comment < row[0] and listed + 1 <= row[1]


def effective(project, preference):
    if not permitted(project) or (preference and preference[0] in ("stopped", "undecided")):
        return "manual"
    if project.auto_review.mode != "manual":
        return project.auto_review.mode
    if preference and preference[0] == "subscribed" and preference[1] in project.requesters:
        return "on-push"
    return "manual"


def mode(db, project, number):
    row = db.execute("""SELECT is_open, needs_boundary FROM automatic_review_conversations
                        WHERE project=? AND number=?""", (project.key, number)).fetchone()
    if row and (not row[0] or row[1]):
        return "manual"
    return effective(project, read(db, project, number))


def as_project(project, mode):
    return project if project.auto_review.mode == mode else replace(
        project, auto_review=replace(project.auto_review, mode=mode))
