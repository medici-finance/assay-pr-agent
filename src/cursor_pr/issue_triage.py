"""Poll GitHub issue comments for the opt-in, read-only triage report."""
import asyncio
from bisect import bisect_right
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3
import subprocess
import time

import httpx

from . import requester_access, source, triage

log = logging.getLogger(__name__)
API = "https://api.github.com"
PAGE_SIZE = 100
PAGES_PER_TURN = 3
DISCOVERY_SECONDS = 15
REPORT_SECONDS = 20
CHECKPOINT_OVERLAP = timedelta(seconds=15)
# A GitHub list page includes comment bodies. Keep the response bounded separately from the page count.
LIST_BYTES = 8 * 1024 * 1024
VISIBILITY = {"private": 0, "internal": 1, "public": 2}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS issue_triage_cursor (
        project TEXT PRIMARY KEY, since TEXT NOT NULL, policy TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS issue_triage_requests (
        project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL,
        author INTEGER NOT NULL, created TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        consumed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(project, comment)
    )""",
)
ERRORS = (httpx.HTTPError, source.ReviewError, triage.TriageError, OSError, ValueError, KeyError,
          TypeError, AttributeError, RecursionError, subprocess.SubprocessError)


def repo_path(project):
    return f"/repos/{project.slug}"


def timestamp(value):
    if not isinstance(value, str) or len(value) != 20 or not value.endswith("Z"):
        raise ValueError("Invalid GitHub timestamp")
    return datetime.fromisoformat(value)


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def request(project, note, since):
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
        if timestamp(note.get("created_at")) < since:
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


async def discover(client, project, since):
    """Read oldest updates first. Overlap the final second of capped reads so timestamp ties survive."""
    started = now()
    candidates = []
    for page in range(1, PAGES_PER_TURN + 1):
        rows = await requester_access.get(client, f"{repo_path(project)}/issues/comments", limit=LIST_BYTES,
                                          response_type=list, params={"per_page": PAGE_SIZE, "page": page,
                                          "sort": "updated", "direction": "asc",
                                          "since": since.strftime("%Y-%m-%dT%H:%M:%SZ")})
        if len(rows) > PAGE_SIZE:
            raise ValueError("Invalid GitHub comment page")
        candidates.extend(candidate for note in rows if (candidate := request(project, note, since)) is not None)
        if len(rows) < PAGE_SIZE:
            return candidates, max(since, started - CHECKPOINT_OVERLAP)
    if not isinstance(rows[-1], dict):
        raise ValueError("Invalid GitHub comment row")
    next_since = timestamp(rows[-1].get("updated_at")) - timedelta(seconds=1)
    if next_since <= since:
        log.warning("Issue triage comment listing reached its page limit for %s", project.key)
    return candidates, max(since, min(started, next_since))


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


async def publish(client, project, job, body, claim, setup_changed):
    number, comment, _, created = job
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
    if request(project, note, timestamp(created)) != job:
        return False
    if setup_changed() or not claim():
        return None
    # The claim is durable before the POST: a lost response cannot publish a second copy on restart.
    # An explicit new /triage is the retry after an ambiguous write.
    async with client.stream("POST", f"{repo}/issues/{number}/comments", json={"body": body}) as response:
        response.raise_for_status()
    return True


def reconcile(path, projects):
    """A changed allowlist or disabled project ends its pending requests."""
    with closing(sqlite3.connect(path)) as db, db:
        if not projects and db.execute("SELECT 1 FROM sqlite_master WHERE name='issue_triage_cursor'").fetchone() is None:
            return
        for statement in SCHEMA:
            db.execute(statement)
        policies = dict(db.execute("SELECT project, policy FROM issue_triage_cursor"))
        for key, previous in policies.items():
            if projects.get(key) != previous:
                db.execute("UPDATE issue_triage_requests SET consumed=1 WHERE project=? AND consumed=0", (key,))
                db.execute("DELETE FROM issue_triage_cursor WHERE project=?", (key,))
        db.executemany("INSERT OR IGNORE INTO issue_triage_cursor VALUES (?, ?, ?)",
                       ((key, now().isoformat(), policy) for key, policy in projects.items()))


def process(path, project, setup_changed):
    try:
        with closing(sqlite3.connect(path)) as db:
            since, = db.execute("SELECT since FROM issue_triage_cursor WHERE project=?", (project.key,)).fetchone()
            try:
                candidates, checkpoint = github(project, discover, datetime.fromisoformat(since), seconds=DISCOVERY_SECONDS)
                with db:
                    db.executemany("""INSERT OR IGNORE INTO issue_triage_requests (project, number, comment, author, created)
                        VALUES (?, ?, ?, ?, ?)""", ((project.key, *job) for job in candidates))
                    db.execute("UPDATE issue_triage_cursor SET since=? WHERE project=?", (checkpoint.isoformat(), project.key))
            except ERRORS as err:
                log.warning("Issue triage discovery failed for %s (%s)", project.key, type(err).__name__)
            job = db.execute("""SELECT number, comment, author, created FROM issue_triage_requests
                WHERE project=? AND consumed=0 AND attempts<3 ORDER BY attempts, comment LIMIT 1""",
                             (project.key,)).fetchone()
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
                    return db.execute("""UPDATE issue_triage_requests SET consumed=1
                        WHERE project=? AND comment=? AND consumed=0""", (project.key, comment)).rowcount == 1

            try:
                if setup_changed():
                    return
                if author in project.requesters:
                    result = github(project, publish, job, summary(number, report), claim, setup_changed,
                                    seconds=requester_access.REQUEST_SECONDS)
                    if result is not False:
                        return
                claim()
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
    if setup_changed():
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
