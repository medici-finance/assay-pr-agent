"""The queue that `review` and `poll` share: claiming a head for a writer, and settling a claim after the run.

Moved unchanged from cli.py (#321). cli.py re-exports every name here. The SIGTERM handler and
its flag stay in cli.py: main reads and resets the same module variable."""

import json
import sqlite3
import sys
import httpx
from contextlib import closing
from . import auto_preferences, failures, native_rerun, requester_access, usage
from .source import ReviewError, replacement_receipt


class WriterRecheckDeferred(ReviewError):
    """The first unpaid writer permission check was inconclusive and the request is back in the queue."""


def request_row(args):
    project, number, comment = args.request
    return project, int(number), int(comment)


def open_queue(args):
    # The poller's queue as it is. A wrong path is an error, not a new empty database.
    return closing(sqlite3.connect(args.queue.resolve().as_uri() + "?mode=rw", uri=True))


def claim_head(args, head, provider=None):
    # The row of the request under review takes the head before any other work. A repeat of the
    # request finds the head of its interrupted start there and is refused at another. Read and
    # written in one transaction on the row the poller reads, so the two cannot disagree.
    try:
        try:
            return claim_row(args, head, provider)
        except usage.TransactionEnded as err:
            # The usage write ended the transaction. The claim does not depend on it: claim again without it.
            print(f"cursor-review: review usage was not recorded: {err}", file=sys.stderr)
            return claim_row(args, head, None)
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err


def reserve_automatic_attempt(args, head):
    """Commit the automatic review's exact head just before its first model call or summary."""
    project, number, comment = request_row(args)
    attempt = project, number, head
    if comment != 0 or not getattr(args, "own_row", False):
        raise ReviewError("Automatic review was disabled or did not own its queued request")
    try:
        with open_queue(args) as db, db:
            db.execute("BEGIN IMMEDIATE")
            mode = auto_preferences.mode(db, args.forge_project, number)
            if mode == "manual":
                raise ReviewError("Automatic review was disabled before reservation")
            if getattr(args, "automatic_attempt_reserved", None) == attempt:
                return False
            inserted = db.execute("""INSERT OR IGNORE INTO automatic_review_attempts
                SELECT ?1, ?2, ?3 WHERE EXISTS (
                    SELECT 1 FROM requests WHERE project=?1 AND number=?2 AND comment=0
                    AND head=?3 AND status='started')
                AND (NOT ?4 OR NOT EXISTS (
                    SELECT 1 FROM automatic_review_attempts WHERE project=?1 AND number=?2))""",
                (*attempt, mode == "once-when-ready"))
            if not inserted.rowcount:
                raise ReviewError("Automatic review is no longer running or was already attempted")
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err
    args.automatic_attempt_reserved = attempt
    return True


def release_unspent_automatic_attempt(args):
    attempt = args.automatic_attempt_reserved
    try:
        with open_queue(args) as db, db:
            deleted = db.execute("""DELETE FROM automatic_review_attempts
                WHERE project=?1 AND number=?2 AND head=?3
                AND EXISTS (SELECT 1 FROM requests WHERE project=?1 AND number=?2 AND comment=0
                    AND head=?3 AND status='started')""", attempt)
        if deleted.rowcount:
            args.automatic_attempt_reserved = None
    except sqlite3.Error:
        # Keep the attempt if release cannot be confirmed. The original allowance
        # finding must still reach the report.
        pass


def claim_row(args, head, provider):
    with open_queue(args) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT head, prepared, fallback_head, fallback_status FROM requests
            WHERE project=? AND number=? AND comment=?
            AND status='started'""", request_row(args)).fetchone()
        if row is None:
            raise ReviewError("The queue has no running request for this review")
        if row[0] and row[0] != head:
            raise ReviewError(f"Change is at {head}, not at {row[0]}, the head of its interrupted start")
        if request_row(args)[2] == 0 and row[0] != head:
            raise ReviewError("Automatic review has no queued source head")
        args.confirmed_summary = (row[2], row[3]) if row[1] is not None else None
        db.execute("UPDATE requests SET head=? WHERE project=? AND number=? AND comment=?",
                   (head, *request_row(args)))
        if provider is not None and row[1] is None:
            # A fresh execution is admitted with the head it claims. A prepared replay keeps its own
            # and never consults the provider setting.
            try:
                name = provider()
            except ValueError:
                name = None  # The review reports the setting itself; the claim stands without usage.
            if name is not None and (attempt := usage.start(db, request_row(args), name)) is not None:
                args.usage_attempt = attempt
        return row[1]


def remember_published_summary(args, head, state):
    """Keep the latest confirmed summary for recovery if the replacement is interrupted."""
    try:
        with open_queue(args) as db, db:
            updated = db.execute("""UPDATE requests SET fallback_head=?, fallback_status=?
                WHERE project=? AND number=? AND comment=? AND status='started' AND head=?""",
                                 (head, state, *request_row(args), head))
            return updated.rowcount == 1
    except sqlite3.Error as err:
        print(f"cursor-review: could not record the published summary for replacement: {err}", file=sys.stderr)
        return False


def retarget_request(args, previous, head, *, summary_posted=False):
    """Use the request's remaining attempt to replace its head and discard its prepared report."""
    try:
        with open_queue(args) as db, db:
            # The superseded head marks the row as a replacement, which recovery may replay once on its own head.
            updated = db.execute("""UPDATE requests SET head=?, prepared=NULL, attempts=attempts+1, replaced_head=head
                WHERE project=? AND number=? AND comment=? AND status='started' AND head=? AND attempts=1
                AND (NOT ? OR (fallback_head=head AND fallback_status IS NOT NULL))""",
                                 (head, *request_row(args), previous, summary_posted))
            return updated.rowcount == 1
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err


def confirm_queued_writer(args):
    project = getattr(args, "forge_project", None)
    if not getattr(args, "request", None) or project is None or project.requester_policy != requester_access.FORGE_WRITE:
        return
    job = request_row(args)
    with open_queue(args) as db:
        row = db.execute("""SELECT requester FROM requests WHERE project=? AND number=? AND comment=?
            AND status='started'""", job).fetchone()
    decision = requester_access.allowed(project, job[1], row[0]) if row is not None else False
    if decision is True:
        # Once a pass has been authorized, it may have reserved tokens even if it produced no result.
        args.writer_pass_authorized = True
        return
    if (decision is None and job[2] > 0 and getattr(args, "own_row", False)
            and not getattr(args, "writer_pass_authorized", False)):
        with open_queue(args) as db, db:
            # A prior interrupted start can also have spent. Restore the attempt counter only on
            # this process's first definitely unpaid start, and record the deferral across restarts.
            deferred = db.execute("""UPDATE requests SET status='queued', attempts=attempts-1,
                writer_recheck_deferred=1 WHERE project=? AND number=? AND comment=? AND status='started'
                AND requester=? AND attempts=1 AND head!='' AND prepared IS NULL AND writer_recheck_deferred=0""",
                                  (*job, row[0])).rowcount
        if deferred:
            raise WriterRecheckDeferred("The requester's permission check was unavailable. The request was queued again.")
    raise ReviewError("The requester could not be authorized before inference")


def prepare_publication(args, report, code, *, publication=True):
    # A restart can retry the same publication without repeating a model call or changing its text.
    # The execution's usage settles in the same transaction, so a saved publication is never unaccounted.
    try:
        try:
            save_prepared(args, report, code, publication, getattr(args, "usage_attempt", None))
        except usage.TransactionEnded as err:
            # The usage write ended the transaction. The publication does not depend on it: save it without usage.
            print(f"cursor-review: review usage was not recorded: {err}", file=sys.stderr)
            if publication:
                save_prepared(args, report, code, publication, None)
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err


def save_prepared(args, report, code, publication, attempt):
    with open_queue(args) as db, db:
        if publication:
            db.execute("""UPDATE requests SET prepared=? WHERE project=? AND number=? AND comment=?
                AND status='started' AND head=? AND prepared IS NULL""",
                       (json.dumps([report, code]), *request_row(args), report["head"]))
        # Only a fresh execution carries an attempt. A replay's usage was settled with its publication.
        if attempt:
            usage.record(db, request_row(args), attempt, report)


def confirm_repository(args, head):
    """A signed rerun acts only on the repository it was signed for: a same-named replacement with the
    same pull request number and head is refused."""
    expected = getattr(args, "expected_repository_id", None)
    if expected is None:
        return
    project = getattr(args, "forge_project", None)
    if project is None or project.provider != "github":
        raise ReviewError("--expected-repository-id requires a configured GitHub change")
    try:
        binding = native_rerun.pull_binding(project, int(args.change.rsplit("#", 1)[1]), expected)
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError) as err:
        raise ReviewError("The change's repository could not be confirmed") from err
    if binding[0] != expected:
        raise ReviewError("The change's repository is not the one the rerun was signed for")
    if binding[1] != head:
        raise ReviewError(MOVED)


MOVED = "Forge change moved from the requested head"


def settle_published(args):
    if not getattr(args, "own_row", False):
        return
    try:
        with open_queue(args) as db, db:
            db.execute("""UPDATE requests SET status=fallback_status, head=fallback_head, prepared=NULL,
                fallback_head=NULL, fallback_status=NULL
                WHERE project=? AND number=? AND comment=? AND status='started' AND fallback_status IS NOT NULL""",
                       request_row(args))
    except (sqlite3.Error, ValueError, OSError) as err:
        print(f"cursor-review: could not record how the review ended: {err}", file=sys.stderr)


def settle_failure(args, error=None, category=None):
    """Record a failed review. A native rerun whose replacement check already posted keeps a published
    summary, as a comment request does; one that posted no check says on the pull request that it failed."""
    native = request_row(args)[2] < 0
    posted = getattr(args, "check_posted", False)
    if native and posted:
        # Its check is on the pull request: settle to the published summary now, so a poller that gets no
        # report from this process cannot mark the rerun failed.
        settle_published(args)
    settle(args, "failed", require_check=native and not posted, failure=category)
    if native and getattr(args, "own_row", False) and not posted:
        # Only this process knows it posted no check.
        native_rerun.notify_failure(args.queue, getattr(args, "forge_project", None), request_row(args),
                                    "moved" if str(error) == MOVED else "review",
                                    verify=getattr(args, "forge_status_certain", None) is False, category=category)


def confirm_publication(args, report, code):
    """The repository may have been replaced under its name while the review ran. Only a rerun pinned to
    a repository is checked; a /help answer or a map report has no head to check."""
    if getattr(args, "expected_repository_id", None) is None or report.get("head") is None:
        return  # A report without a head publishes nothing to check.
    try:
        confirm_repository(args, report["head"])
    except ReviewError:
        # The review ran: its spend counts even though nothing is published.
        if args.request and getattr(args, "usage_attempt", None):
            try:
                prepare_publication(args, report, code, publication=False)
            except (ReviewError, OSError, RuntimeError, sqlite3.Error) as err:  # RuntimeError: a symlink loop.
                print(f"cursor-review: could not record review usage: {err}", file=sys.stderr)
        raise


def settle(args, status, *, head=None, require_check=False, failure=None):
    # How the review ended, on the request's row and before the lock is released, so that a poller
    # that has stopped reading finds it there. The first one stands: a report that only failed to
    # print did not fail. If a replay or replacement fails, the poller can recover a confirmed
    # summary before settling, except for a native rerun (require_check), which a summary alone does not
    # complete. Never raises, because it also runs while a failure is being reported.
    if not getattr(args, "own_row", False):
        return  # Not shown to be this review's row. The failure being reported is what stands.
    try:
        with open_queue(args) as db, db:
            updated = db.execute("""UPDATE requests SET status=?, head=COALESCE(?, head), prepared=NULL,
                fallback_head=NULL, fallback_status=NULL
                WHERE project=? AND number=? AND comment=? AND status='started'
                AND (? != 'failed' OR fallback_status IS NULL OR ?)""",
                                 (status, head, *request_row(args), status, require_check))
            settled = db.execute("SELECT head, attempts FROM requests WHERE project=? AND number=? AND comment=?",
                                 request_row(args)).fetchone() if updated.rowcount == 1 else None
            settled_head = settled and settled[:1]
        if updated.rowcount == 1 and status == "failed" and failure in failures.PLAIN:
            # Read by the poller for the failure notice: the category only, never the detail. A transaction
            # of its own, so that no failure to keep it can undo how the review ended.
            try:
                with open_queue(args) as db, db:
                    failures.ensure_schema(db)
                    # Under the attempt this process settled, read in the settling transaction: a start the poller
                    # makes in between has its own count, under which this category is never read.
                    db.execute("""INSERT OR REPLACE INTO request_failures (project, number, comment, category, attempt)
                        VALUES (?,?,?,?,?)""", (*request_row(args), failure, settled[1]))
            except (sqlite3.Error, ValueError, OSError) as err:
                print(f"cursor-review: could not record why the review failed: {err}", file=sys.stderr)
        if updated.rowcount == 1 and (attempt_receipt := getattr(args, "replacement_receipt", None)):
            attempt_receipt.unlink(missing_ok=True)
        if require_check and settled_head and settled_head[0]:
            # A native rerun that failed before publication has not recorded its receipt path yet.
            replacement_receipt(args.queue.parent, request_row(args), settled_head[0]).unlink(missing_ok=True)
    except (sqlite3.Error, ValueError, OSError) as err:
        print(f"cursor-review: could not record how the review ended: {err}", file=sys.stderr)
