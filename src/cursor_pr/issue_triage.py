"""Poll GitHub issue comments for the opt-in, read-only triage report."""
import asyncio
from bisect import bisect_right
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import logging
import sqlite3
import subprocess
import time

import httpx

from . import failures, requester_access, source, triage

log = logging.getLogger(__name__)
API = "https://api.github.com"
# Powers of two let a slow or oversized page be retried at the same offset with a smaller page.
PAGE_SIZE = 64
COMMENT_ORDER = "created"
# Each attempt uses one listing read and up to one boundary read.
PAGES_PER_TURN = 3
DISCOVERY_SECONDS = 15
REPORT_SECONDS = 20
CHECKPOINT_OVERLAP = timedelta(seconds=15)
PAGE_RETRY_BACKOFF = timedelta(minutes=1)
REPLY_RETRY_SECONDS = 60
PRUNE_LIMIT = 256
# A GitHub list page includes comment bodies. Keep the response bounded separately from the page count.
LIST_BYTES = 8 * 1024 * 1024
VISIBILITY = {"private": 0, "internal": 1, "public": 2}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS issue_triage_cursor (
        project TEXT PRIMARY KEY, since TEXT NOT NULL, policy TEXT NOT NULL, activated TEXT,
        scan_start TEXT, page INTEGER NOT NULL DEFAULT 1, page_size INTEGER NOT NULL DEFAULT 64,
        retry_after TEXT, sort_order TEXT NOT NULL DEFAULT 'created', anchor INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS issue_triage_requests (
        project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL,
        author INTEGER NOT NULL, created TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        consumed INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(project, comment)
    )""",
    """CREATE INDEX IF NOT EXISTS issue_triage_ready_by_creation ON issue_triage_requests (project, created, comment)
        WHERE consumed=0 AND attempts<3""",
    """CREATE INDEX IF NOT EXISTS issue_triage_terminal ON issue_triage_requests (project, created, comment)
        WHERE consumed=1 OR attempts>=3""",
)
ERRORS = (httpx.HTTPError, source.ReviewError, triage.TriageError, OSError, ValueError, KeyError,
          TypeError, AttributeError, RecursionError, subprocess.SubprocessError)
# A confirmed refusal pauses replies for the project even if its request is consumed or out of tries.
REPLY_COOLDOWN = "SELECT 1 FROM issue_triage_requests WHERE project=?1 AND retry_at>0 AND retry_at>?2"


class ReplyRateLimited(Exception):
    """The forge explicitly rejected the claimed publication without creating a reply."""

    def __init__(self, retry_at):
        self.retry_at = retry_at


@dataclass(frozen=True)
class Scan:
    since: datetime
    started: datetime | None
    page: int = 1
    size: int = PAGE_SIZE
    retry_after: datetime | None = None
    anchor: int | None = None

    @property
    def offset(self):
        return (self.page - 1) * self.size

    def smaller_page(self):
        size = self.size // 2
        # The absolute offset stays the same, so the preceding row is still the anchor.
        return replace(self, page=self.offset // size + 1, size=size)

    def recover_page_size(self):
        size = self.size * 2
        if size > PAGE_SIZE or self.offset % size:
            return self
        return replace(self, page=self.offset // size + 1, size=size)


def forge_time(stamp):
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def repo_path(project):
    return f"/repos/{project.slug}"


def timestamp(value):
    if not isinstance(value, str) or len(value) != 20 or not value.endswith("Z"):
        raise ValueError("Invalid GitHub timestamp")
    result = datetime.fromisoformat(value)
    if forge_time(result) != value:
        raise ValueError("Invalid GitHub timestamp")
    return result


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def request(project, note, after):
    if not isinstance(note, dict) or not isinstance(note.get("body"), str) or note["body"].strip() != "/triage":
        return None
    user = note.get("user")
    author, comment = requester_access.object_id(user), requester_access.object_id(note)
    if (author is None or author not in project.requesters or user.get("type") != "User"
            or comment is None or comment >= 2**63 or note.get("created_at") != note.get("updated_at")):
        return None
    issue_url = note.get("issue_url")
    number = issue_url.rsplit("/", 1)[-1] if isinstance(issue_url, str) else ""
    if (not number.isascii() or not number.isdecimal() or len(number) > 9 or number[0] == "0"
            or not requester_access.same_url(issue_url, f"{API}{repo_path(project)}/issues/{number}")
            or not requester_access.same_url(note.get("html_url"), f"{project.url}/issues/{number}#issuecomment-{comment}")):
        return None
    try:
        if timestamp(note.get("created_at")) <= after:
            return None
    except ValueError:
        return None
    return int(number), comment, author, note["created_at"]


def github(project, operation, *args, seconds):
    deadline = time.monotonic() + seconds
    token = source.reviewer_token("github", project.slug, project.checkout, deadline=deadline)

    async def call():
        async with asyncio.timeout(deadline - time.monotonic()):
            async with httpx.AsyncClient(base_url=API, timeout=requester_access.REQUEST_SECONDS,
                                         headers={"Authorization": "Bearer " + token,
                                                  "Accept": "application/vnd.github+json"},
                                         follow_redirects=False) as client:
                return await operation(client, project, *args)

    return asyncio.run(call())


async def comment_page(client, project, scan, *, page, size):
    # GitHub's since filter uses updated_at even in creation order: editing a matching row
    # keeps it in the query without moving its position ahead of or behind the persisted offset.
    rows = await requester_access.get(client, f"{repo_path(project)}/issues/comments", limit=LIST_BYTES,
                                      response_type=list, params={"per_page": size, "page": page,
                                      "sort": COMMENT_ORDER, "direction": "asc", "since": forge_time(scan.since)})
    if len(rows) > size:
        raise ValueError("Invalid GitHub comment page")
    return rows


async def discover(client, project, scan, activated):
    """Read and validate a page before recording its requests or moving the checkpoint."""
    rows = await comment_page(client, project, scan, page=scan.page, size=scan.size)
    full = len(rows) == scan.size
    anchor = requester_access.object_id(rows[-1]) if full else None
    after = max(activated, scan.since)
    candidates = [candidate for note in rows if (candidate := request(project, note, after)) is not None]
    # Edits can add older comments before the offset. Finding the saved anchor on this
    # page proves the page overlaps the completed prefix. Saved request IDs deduplicate it.
    overlaps = scan.anchor is not None and any(requester_access.object_id(row) == scan.anchor for row in rows)
    if scan.page > 1 and not overlaps:
        # If the page does not overlap, the row directly before it must still be the anchor.
        # Otherwise keep the time boundary and revisit the scan from page one.
        del rows  # Only the bounded request tuples need to coexist with the second page.
        previous = await comment_page(client, project, scan, page=scan.offset, size=1)
        if scan.anchor is None or not previous or requester_access.object_id(previous[0]) != scan.anchor:
            return [], Scan(scan.since, None, size=scan.size)
    if full:
        # Continue the same query even if every record has one timestamp. Finish before moving
        # the time boundary, and overlap the start of the scan so later updates are encountered again.
        if anchor is None or anchor >= 2**63:
            raise ValueError("Invalid GitHub comment page boundary")
        return candidates, replace(scan, page=scan.page + 1, retry_after=None, anchor=anchor)
    return candidates, Scan(max(scan.since, scan.started - CHECKPOINT_OVERLAP), None)


def save_scan(db, key, scan, candidates=()):
    with db:
        db.executemany("""INSERT OR IGNORE INTO issue_triage_requests (project, number, comment, author, created)
            VALUES (?, ?, ?, ?, ?)""", ((key, *job) for job in candidates))
        db.execute("""UPDATE issue_triage_cursor SET since=?, scan_start=?, page=?, page_size=?, retry_after=?, anchor=?
            WHERE project=?""", (scan.since.isoformat(), scan.started.isoformat() if scan.started is not None else None,
                                  scan.page, scan.size,
                                  scan.retry_after.isoformat() if scan.retry_after is not None else None, scan.anchor, key))


def scan_comments(db, project, scan, activated):
    if scan.retry_after is not None and now() < scan.retry_after:
        return scan
    if scan.started is None:
        scan = replace(scan, started=now())
    deadline = time.monotonic() + DISCOVERY_SECONDS
    for _ in range(PAGES_PER_TURN):
        started = time.monotonic()
        remaining = deadline - started
        if remaining < 1:
            break
        try:
            candidates, scan = github(project, discover, scan, activated, seconds=remaining)
        except (requester_access.ResponseTooLarge, httpx.TimeoutException, TimeoutError) as err:
            if scan.size > 1:
                scan = scan.smaller_page()
                save_scan(db, project.key, scan)
                continue
            # No further reduction is possible, and the row may hold a valid request. Keep the
            # position with a cooldown instead of skipping unknown data or polling it every cycle.
            scan = replace(scan, retry_after=now() + PAGE_RETRY_BACKOFF)
            save_scan(db, project.key, scan)
            log.warning("Issue triage singleton comment page could not be read for %s (%s)",
                        project.key, type(err).__name__)
            break
        except ERRORS as err:
            log.warning("Issue triage discovery failed for %s (%s)", project.key, type(err).__name__)
            break
        if scan.page > 1:
            elapsed = time.monotonic() - started
            if elapsed >= requester_access.REQUEST_SECONDS:
                if scan.size > 1:
                    scan = scan.smaller_page()
            else:
                scan = scan.recover_page_size()
        save_scan(db, project.key, scan, candidates)
        if scan.page == 1:
            break
    return scan


def summary(number, report):
    # The operator report includes issue titles, commit subjects, paths, branches and
    # evidence strings. Only booleans, bounded counts and the verified issue number go to GitHub.
    if report is None:
        return f"**Issue triage for #{number}**\n\nThe report was unavailable. Post a new `/triage` to try again."
    delivered = ("Found evidence that this issue was delivered." if report["delivered"]
                 else "Found no evidence that this issue was delivered.")
    incomplete = "\n\nSome checks were incomplete." if report["incomplete"] else ""
    return (f"**Issue triage for #{number}**\n\n{delivered}\n\n"
            f"- Linked merged changes: {len(report['linked_changes'])}\n"
            f"- Commits that reference the issue: {report['commits_total']}"
            f"{incomplete}\n\nThis report is advisory.")


def reply_retry_at(headers, received):
    retry = headers.get("retry-after", "")
    waits = []
    if retry:
        try:
            if retry.isascii() and retry.isdecimal():
                waits.append(received + int(retry))
            else:
                date = parsedate_to_datetime(retry)
                if date.tzinfo is not None:
                    waits.append(date.timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    if headers.get("x-ratelimit-remaining") in (None, "0"):
        try:
            waits.append(float(int(headers.get("x-ratelimit-reset", ""))))
        except (ValueError, OverflowError):
            pass
    return max((wait for wait in waits if wait >= received), default=received + REPLY_RETRY_SECONDS)


async def publish(client, project, job, body, claim, setup_changed, activated):
    number, comment, *_ = job
    repo = repo_path(project)
    expected = f"{project.url}/issues/{number}"
    issue = await requester_access.get(client, f"{repo}/issues/{number}", limit=LIST_BYTES, missing_ok=True)
    if (issue is None or issue.get("state") != "open" or issue.get("locked") is not False
            or "pull_request" in issue or not requester_access.same_url(issue.get("html_url"), expected)
            or type(issue.get("number")) is not int or issue["number"] != number):
        return False
    metadata = await requester_access.get(client, repo, missing_ok=True)
    if (metadata is None or not isinstance(metadata.get("full_name"), str)
            or metadata["full_name"].casefold() != project.slug.casefold()
            or not isinstance(metadata.get("visibility"), str)
            or VISIBILITY.get(metadata["visibility"], 3) > VISIBILITY[project.visibility]):
        return False
    note = await requester_access.get(client, f"{repo}/issues/comments/{comment}", missing_ok=True)
    if request(project, note, activated) != job:
        return False
    if setup_changed() or not claim():
        return None
    # The claim is durable before the POST: a lost response cannot publish a second copy on restart.
    # An explicit new /triage is the retry after an ambiguous write.
    async with client.stream("POST", f"{repo}/issues/{number}/comments", json={"body": body}) as response:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as err:
            # Keep the body unread. A 403 is retryable only if the forge headers identify a rate limit.
            if failures.classify(err)[0] == failures.FORGE_RATE_LIMITED:
                raise ReplyRateLimited(reply_retry_at(response.headers, time.time())) from None
            raise
    return True


def reconcile(path, projects):
    """A changed allowlist or disabled project ends its pending requests."""
    with closing(sqlite3.connect(path)) as db, db:
        if not projects and db.execute("SELECT 1 FROM sqlite_master WHERE name='issue_triage_cursor'").fetchone() is None:
            return
        db.execute("BEGIN IMMEDIATE")
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("DROP INDEX IF EXISTS issue_triage_ready")  # Replaced by the creation-ordered index.
        request_columns = {row[1] for row in db.execute("PRAGMA table_info(issue_triage_requests)")}
        if "retry_at" not in request_columns:
            db.execute("ALTER TABLE issue_triage_requests ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
        db.execute("""CREATE INDEX IF NOT EXISTS issue_triage_cooldowns ON issue_triage_requests (project, retry_at)
            WHERE retry_at>0""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(issue_triage_cursor)")}
        activated = now().isoformat()
        if "activated" not in columns:
            # The old cursor overwrote its original activation time. Treat the upgrade as a new
            # activation rather than trusting unsent comments with an unknown eligibility boundary.
            db.execute("ALTER TABLE issue_triage_cursor ADD COLUMN activated TEXT")
            db.execute("ALTER TABLE issue_triage_cursor ADD COLUMN scan_start TEXT")
            db.execute("ALTER TABLE issue_triage_cursor ADD COLUMN page INTEGER NOT NULL DEFAULT 1")
            db.execute("ALTER TABLE issue_triage_cursor ADD COLUMN page_size INTEGER NOT NULL DEFAULT 64")
            db.execute("ALTER TABLE issue_triage_cursor ADD COLUMN retry_after TEXT")
            db.execute("UPDATE issue_triage_cursor SET since=?, activated=?", (activated, activated))
            db.execute("UPDATE issue_triage_requests SET consumed=1 WHERE consumed=0")
        if "sort_order" not in columns:
            db.execute("ALTER TABLE issue_triage_cursor ADD COLUMN sort_order TEXT NOT NULL DEFAULT 'updated'")
        if "anchor" not in columns:
            db.execute("ALTER TABLE issue_triage_cursor ADD COLUMN anchor INTEGER")
        # A saved offset needs an anchor and the same ordering. Keep the time boundary,
        # recorded requests and any retry cooldown when rewinding an interrupted scan.
        db.execute("""UPDATE issue_triage_cursor SET sort_order=?, scan_start=NULL, page=1, anchor=NULL
            WHERE sort_order<>? OR (page>1 AND anchor IS NULL)""", (COMMENT_ORDER, COMMENT_ORDER))
        policies = dict(db.execute("SELECT project, policy FROM issue_triage_cursor"))
        for key, previous in policies.items():
            if projects.get(key) != previous:
                db.execute("UPDATE issue_triage_requests SET consumed=1 WHERE project=? AND consumed=0", (key,))
                db.execute("DELETE FROM issue_triage_cursor WHERE project=?", (key,))
        db.executemany("""INSERT OR IGNORE INTO issue_triage_cursor
            (project, since, policy, activated, page_size, sort_order) VALUES (?, ?, ?, ?, ?, ?)""",
                       ((key, activated, policy, activated, PAGE_SIZE, COMMENT_ORDER)
                        for key, policy in projects.items()))


def process(path, project, setup_changed):
    try:
        with closing(sqlite3.connect(path)) as db:
            since, activated, started, page, size, retry_after, anchor = db.execute("""SELECT since, activated,
                scan_start, page, page_size, retry_after, anchor FROM issue_triage_cursor WHERE project=?""", (project.key,)).fetchone()
            activation = datetime.fromisoformat(activated)
            scan = Scan(datetime.fromisoformat(since), datetime.fromisoformat(started) if started else None,
                        page, size, datetime.fromisoformat(retry_after) if retry_after else None, anchor)
            scan = scan_comments(db, project, scan, activation)
            reply_now = time.time()
            with db:
                # A completed scan never admits a comment at or before its next boundary, even if a
                # stale forge response returns it. Keep queued rows and terminal rows with live cooldowns.
                db.execute("""DELETE FROM issue_triage_requests WHERE project=? AND comment IN (
                    SELECT comment FROM issue_triage_requests WHERE project=? AND (consumed=1 OR attempts>=3)
                    AND created<=? AND retry_at<=? ORDER BY created, comment LIMIT ?
                )""", (project.key, project.key, forge_time(scan.since), reply_now, PRUNE_LIMIT))
            job = db.execute(f"""SELECT number, comment, author, created FROM issue_triage_requests
                WHERE project=?1 AND consumed=0 AND attempts<3 AND NOT EXISTS ({REPLY_COOLDOWN})
                ORDER BY created, comment LIMIT 1""", (project.key, reply_now)).fetchone()
            if job is None or setup_changed():
                return
            number, comment, author, _ = job
            report = None
            if author in project.requesters:
                deadline = time.monotonic() + REPORT_SECONDS
                try:
                    report = triage.report_issue(project, number, triage.Forge(project, deadline), deadline,
                                                 with_identifiers=False)
                except ERRORS as err:
                    log.warning("Issue triage report unavailable for %s #%d (%s)", project.key, number, type(err).__name__)

            def claim():
                with db:
                    return db.execute(f"""UPDATE issue_triage_requests SET consumed=1
                        WHERE project=?1 AND comment=?3 AND consumed=0 AND attempts<3
                        AND NOT EXISTS ({REPLY_COOLDOWN})""", (project.key, time.time(), comment)).rowcount == 1

            try:
                if setup_changed():
                    return
                if author in project.requesters:
                    result = github(project, publish, job, summary(number, report), claim, setup_changed, activation,
                                    seconds=requester_access.REQUEST_SECONDS)
                    if result is not False:
                        return
                claim()
            except ReplyRateLimited as err:
                with db:
                    db.execute("""UPDATE issue_triage_requests SET attempts=attempts+1, consumed=0, retry_at=?
                        WHERE project=? AND comment=? AND consumed=1""", (err.retry_at, project.key, comment))
                log.warning("Issue triage reply was rate limited for %s #%d", project.key, number)
            except ERRORS as err:
                with db:
                    db.execute("UPDATE issue_triage_requests SET attempts=attempts+1 WHERE project=? AND comment=?",
                               (project.key, comment))
                log.warning("Issue triage reply failed for %s #%d (%s)", project.key, number, type(err).__name__)
    except sqlite3.Error:
        log.warning("Issue triage state unavailable for %s", project.key)


def run(projects, jobs, setup_changed):
    """Only one project's discovery and one issue report can delay the next review cycle."""
    enabled = {key: json.dumps([p.visibility, sorted(p.requesters)]) for key, p in projects.items()
               if p.issue_triage and p.provider == "github" and p.url == "https://github.com/" + p.slug}
    if enabled and setup_changed():
        return
    if enabled != jobs.issue_triage_configuration:
        try:
            reconcile(jobs.path, enabled)
        except sqlite3.Error:
            log.warning("Could not update issue triage configuration")
            return
        jobs.issue_triage_configuration = enabled
    if enabled:
        keys = sorted(enabled)
        key = keys[bisect_right(keys, jobs.issue_triage_cursor) % len(keys)]
        jobs.issue_triage_cursor = key
        process(jobs.path, projects[key], setup_changed)
