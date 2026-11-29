"""Discover review requests in the current open forge conversations."""
import asyncio
from datetime import datetime
from itertools import batched
import logging
import os
import sqlite3
import time
from urllib.parse import quote

import httpx

from . import requester_access
from .gitlab_tls import client_options
from .providers import ATTRIBUTION
from .shepherd_settings import SettingsUnavailable, locked_settings
from .source import ReviewError, reviewer_token, run_forge

log = logging.getLogger(__name__)
ROLE_LOOKUPS_PER_PROJECT = 16
NOTE_READS_PER_PROJECT = 16
# Each forge call has its own time limit, so no lookup can use up the time of the next one.
NOTE_SECONDS = 15
# A writer check that passed at intake is kept briefly, so retrying a note read does not repeat it.
# Only intake uses it: dispatch and every model pass check the current role again.
ROLE_CACHE_SECONDS = 60
# A request is a comment holding exactly one of these commands. The value is the review tier, or
# "visual" for the comment that explains the change instead of looking for defects in it.
# "help" is the comment that lists these commands, which no model takes part in.
# "dropped-<tier>" reruns a review at that tier and explains why its findings failed validation.
# The queue stores the requested mode alongside the tier.
DROPPED_COMMANDS = {"regular": "/review-dropped", "mid": "/review-dropped mid", "max": "/review-dropped max"}
COMMANDS = {"/review": "regular", "/review-mid": "mid", "/review-max": "max", "/visual-review": "visual",
            **{command: "dropped-" + tier for tier, command in DROPPED_COMMANDS.items()},
            "/help": "help"}
# What the /help comment says of each kind. The facts are the README's: keep the two in step.
HELP = {
    "regular": "Looks for defects in the patch, with the scanner evidence, in one model call within the configured "
               "token limit. The cheapest of the three reviews for defects.",
    "mid": "A deeper review at 2 times that limit, in up to 2 model calls. It adds context from outside the patch "
           "and a second call that verifies the findings.",
    "max": "The deepest review, at 10 times the limit and in up to 3 model calls. It adds a deep pass over the whole "
           "changed files, existing tests and earlier comments, then verifies the findings. The most expensive of the three.",
    "visual": "Explains the change instead of looking for defects: where the diff is, what changed and what to check. "
              "At most one model call, with a token limit of its own.",
    "dropped-regular": "After a review ends as findings-dropped, reruns the regular review on the current head and "
                       "says why each rejected finding failed the checks. It costs what /review costs.",
    "dropped-mid": "The same diagnostic rerun at the mid tier, at the cost of /review-mid.",
    "dropped-max": "The same diagnostic rerun at the max tier, at the cost of /review-max.",
    "help": "Posts this list. It calls no model.",
}
HELP_HEADING = "Assay PR Agent commands"


def help_text():
    """The /help comment. Fixed text: nothing of the change or of what a requester wrote is in it."""
    rows = [f"- `{command}`: {HELP[kind]}" for command, kind in COMMANDS.items()]
    return "\n".join([HELP_HEADING, "", "Post a new comment that holds one of these commands and nothing else. "
                      "Only the accounts configured as requesters are answered.", "", *rows, "", ATTRIBUTION]) + "\n"


def open_changes(project):
    result = run_forge("open", project, timeout=120)
    numbers = result.get("numbers")
    if (not isinstance(numbers, list)
            or any(type(number) is not int or number < 1 for number in numbers)
            or len(set(numbers)) != len(numbers)):
        raise ReviewError("Invalid open change list")
    complete = result.get("capped") is False
    if not complete:
        # Keep polling the returned changes, and surface the coverage limit.
        log.warning("Open change list capped for %s", project.key)
    return numbers, complete


def comment_threads(project, numbers, *, verb="comments"):
    result = run_forge(verb, project, numbers=numbers, timeout=120)
    threads = {}
    for row in result["items"]:
        number = row["number"]
        if (type(number) is not int or number not in numbers or number in threads
                or not isinstance(row.get("comments"), list)):
            raise ReviewError("Mismatched change comment item")
        threads[number] = row["comments"]
    # The helper reads each change on its own and returns its thread only when that whole read
    # succeeded: a failed or capped read is listed in partial and its thread left out. So every
    # returned thread is complete by itself, and complete says whether all the asked-for ones came back.
    partial = result.get("partial") or []
    if (not isinstance(partial, list) or any(type(number) is not int or number not in numbers
                                             or number in threads for number in partial)):
        raise ReviewError("Mismatched partial change list")
    complete = not partial and set(threads) == set(numbers)
    if not complete:
        log.warning("Incomplete comment read for %s; missing threads will be polled again", project.key)
    return threads, complete


def signature(notes):
    # What tells a conversation with new comments from an unchanged one. The times are only compared.
    return (len(notes), max((note["createdAt"] for note in notes
                             if isinstance(note.get("createdAt"), str) and len(note["createdAt"]) <= 64), default=""))


def is_request(project, number, note, since, commands=COMMANDS):
    author, comment = note.get("authorId"), note.get("databaseId")
    live_policy = commands is COMMANDS and project.requester_policy == requester_access.FORGE_WRITE
    if (type(author) is not int or not 0 < author < 2**63 or (not live_policy and author not in project.requesters)
            or type(comment) is not int or not 0 < comment < 2**63 or not isinstance(note.get("body"), str)
            or note["body"].strip() not in commands or not note.get("createdAt")
            or note["createdAt"] != note.get("updatedAt")):
        return False
    try:
        created = datetime.fromisoformat(note["createdAt"])
        if created.tzinfo is None or created < since:
            return False
    except (TypeError, ValueError):
        return False
    if project.provider == "github":
        return (note.get("authorType") == "User"
                and note.get("url") == f"{project.change_url(number)}#issuecomment-{comment}")
    # GitLab's conversation list has an immutable account ID but no actor type.
    return note.get("authorType") in (None, "", "User")


def gitlab_notes(project, number):
    base = os.environ.get("GITLAB_API_BASE", "").rstrip("/")
    if base != project.url.removesuffix("/" + project.slug) + "/api/v4":
        raise ReviewError("GITLAB_API_BASE must match the project's HTTPS instance /api/v4")
    token = reviewer_token("gitlab", project.slug, project.checkout)
    return f"{base}/projects/{quote(project.slug, safe='')}/merge_requests/{number}/notes", token


def visible_gitlab_note(note, number):
    return (note.get("internal") is False and not note.get("confidential")
            and note.get("system") is False and note.get("noteable_type") == "MergeRequest"
            and note.get("noteable_iid") == number)


def context_comments(project, number):
    """Read visible context comments from authorized review requesters."""
    if project.provider == "github":
        notes = comment_threads(project, [number], verb="context-comments")[0].get(number)
        if notes is None:
            return None
        return [note for note in notes if type(note.get("authorId")) is int
                and note["authorId"] in project.requesters and note.get("authorType") == "User"
                and type(note.get("databaseId")) is int and note["databaseId"] > 0
                and note.get("url") == f"{project.change_url(number)}#issuecomment-{note['databaseId']}"]
    url, token = gitlab_notes(project, number)
    response = httpx.get(url, headers={"PRIVATE-TOKEN": token}, follow_redirects=False, timeout=15,
                         params={"per_page": 20, "activity_filter": "only_comments",
                                 "sort": "desc", "order_by": "created_at"},
                         **client_options())
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        raise ReviewError("Invalid GitLab note list")
    return [row for row in reversed(rows) if isinstance(row, dict) and visible_gitlab_note(row, number)
            and isinstance(author := row.get("author"), dict) and type(author.get("id")) is int
            and author["id"] in project.requesters and not author.get("bot")]


def verified_gitlab_note(project, number, note, *, deadline=None):
    """GitLab's own copy of a listed command note, or None unless it is a public, unedited note by the same human."""
    # The list adapter omits note visibility and rounds GitLab timestamps to
    # seconds. Check both on this single candidate before a public response.
    notes_url, token = gitlab_notes(project, number)
    url = f"{notes_url}/{note['databaseId']}"
    if deadline is None:
        response = httpx.get(url, headers={"PRIVATE-TOKEN": token}, follow_redirects=False, timeout=15, **client_options())
        if response.status_code == 404:
            return None
        response.raise_for_status()
        latest = response.json()
    else:
        latest = asyncio.run(requester_access.gitlab_note(url, token, deadline))
    if not isinstance(latest, dict):
        return None
    author, body = latest.get("author"), latest.get("body")
    if (visible_gitlab_note(latest, number) and type(latest.get("id")) is int and latest["id"] == note["databaseId"]
            and isinstance(author, dict) and type(author.get("id")) is int and author["id"] == note["authorId"]
            and not author.get("bot") and isinstance(body, str) and body.strip() == note["body"].strip()
            and bool(latest.get("created_at")) and latest["created_at"] == latest.get("updated_at")):
        return latest
    return None


def public_gitlab_request(project, number, note):
    return verified_gitlab_note(project, number, note) is not None


def exact_gitlab_time(project, number, note, since):
    """The verified note's full-precision creation time, or None if it is not public or predates since."""
    latest = verified_gitlab_note(project, number, note)
    if latest is None:
        return None
    try:
        created = datetime.fromisoformat(latest["created_at"])
    except (TypeError, ValueError):
        return None
    return created.timestamp() if created.tzinfo is not None and created >= since else None


SHEPHERD_COMMANDS = {"/shepherd", "/shepherd stop"}


def shepherd_commands(queue, project, number, notes, since, complete):
    # Both forges' conversation lists give whole seconds, while activation is stored to the microsecond.
    # Screen the list at its own precision, so a command in the activation's second is not lost.
    # On GitHub that second counts as after activation, as it has no finer time. On GitLab the
    # single-note lookup, which has GitLab's full timestamp, is then held to the exact activation,
    # and that full timestamp is also what the restart cutoff compares with the exact end of a run.
    listed = since.replace(microsecond=0)
    candidates = [note for note in notes if is_request(project, number, note, listed, SHEPHERD_COMMANDS)]
    if not candidates:
        return False, complete
    last = queue.watermark(project.key, number)
    verified = []
    created = {}
    for note in candidates:
        if note["databaseId"] <= last:
            continue
        posted = datetime.fromisoformat(note["createdAt"]).timestamp()
        if project.provider == "gitlab":
            try:
                posted = exact_gitlab_time(project, number, note, since)
            except (OSError, ValueError, ReviewError, httpx.HTTPError):
                log.exception("Could not verify GitLab shepherd command %s!%d/%d", project.slug, number, note["databaseId"])
                complete = False
                continue
            if posted is None:
                continue
        verified.append((note["databaseId"], note["authorId"], note["body"].strip()))
        created[note["databaseId"]] = posted
    if not complete:
        # An unread command could be a stop. Apply known stops, defer starts until a complete read.
        verified = [row for row in verified if row[2] == "/shepherd stop"]
    try:
        # The revision lock is held through the command transaction, so a revision accepted
        # meanwhile cannot make a superseded one consume a start for good.
        with locked_settings() as settings:
            queue.commands(project.key, number, verified, created=created, settings=settings)
    except SettingsUnavailable:
        # Honor stops while private inference and new admissions wait for a valid projection.
        verified = [row for row in verified if row[2] == "/shepherd stop"]
        complete = False
        queue.commands(project.key, number, verified, created=created, settings=None)
    return bool(verified) or not complete, complete


def refresh_shepherd_commands(queue, project, number):
    """Read one adopted change's commands again just before its private review is dispatched, so a
    stop posted while the cycle's public reviews ran takes effect first. True only for a complete read."""
    notes = comment_threads(project, [number])[0].get(number)
    if notes is None:
        return False
    # A returned thread was read completely (see comment_threads).
    return shepherd_commands(queue, project, number, notes, queue.activated(project.key), True)[1]


def record_review(project, jobs, number, note, acknowledge, *, bounded=False):
    """Queue a confirmed review, return None for a retry or False for a refused note."""
    comment = note["databaseId"]
    if project.provider == "gitlab":
        try:
            if not bounded:
                public = public_gitlab_request(project, number, note)
            else:
                public = verified_gitlab_note(project, number, note,
                                              deadline=time.monotonic() + NOTE_SECONDS) is not None
        except (OSError, ValueError, ReviewError, httpx.HTTPError, RecursionError):
            log.exception("Could not verify GitLab note %s!%d/%d", project.slug, number, comment)
            return None
        if not public:
            jobs.enqueue(project.key, number, comment, "ignored")
            return False
    tier = COMMANDS[note["body"].strip()]
    if tier != "regular":
        jobs.set_tier(project.key, number, comment, tier)
    # The author is kept under either policy, so a later switch to forge write access can check it.
    jobs.enqueue(project.key, number, comment, acknowledge=acknowledge, author=note["authorId"])
    return True


def record_writer_reviews(project, jobs, candidates, acknowledge):
    # Notes not reached yet keep the front, new notes come next, and notes whose check or read was
    # unavailable go last, so neither new requests nor retries can hold back the others for good.
    # Each poll looks up at most ROLE_LOOKUPS_PER_PROJECT identities and reads at most
    # NOTE_READS_PER_PROJECT GitLab notes; the rest wait in this order for the next poll.
    waiting, retried = jobs.role_pending.get(project.key, ((), ()))
    known = {*waiting, *retried}
    order = [key for key in waiting if key in candidates] + [key for key in candidates if key not in known]
    order += [key for key in retried if key in candidates]
    retried = set(retried)
    checked, skipped, retry, lookups, reads = {}, [], [], 0, 0
    for key in order:
        number, author, comment = key
        identity = number, author
        if identity not in checked:
            if jobs.role_cached(project.key, number, author):
                checked[identity] = True
            elif lookups >= ROLE_LOOKUPS_PER_PROJECT:
                (retry if key in retried else skipped).append(key)
                continue
            else:
                lookups += 1
                checked[identity] = requester_access.allowed(project, number, author)
                jobs.cache_role(project.key, number, author, checked[identity])
        decision = checked[identity]
        if decision is True and project.provider == "gitlab":
            if reads >= NOTE_READS_PER_PROJECT:
                (retry if key in retried else skipped).append(key)
                continue
            reads += 1
        if decision is False:
            jobs.enqueue(project.key, number, comment, "ignored")
        elif decision is not True or record_review(
                project, jobs, number, candidates[key], acknowledge, bounded=True) is None:
            retry.append(key)
    jobs.role_pending[project.key] = tuple(skipped), tuple(retry)


def poll_project(project, jobs, since, ack=None, idle=None, *, shepherd=None, review_numbers=(), seen=None):
    """Read new requests; return how many open changes were read and how many were left for a later cycle.

    idle is (poll interval, cap). A change whose complete read found nothing new waits twice as long
    before its next read, up to the cap. New comments or a request return it to the poll interval.

    review_numbers are changes with a queued private review. Each one whose commands this read
    verified is added to seen; only those may have their private review dispatched this cycle.
    """
    numbers, listing_complete = open_changes(project)
    waiting = (jobs.waiting(project.key, numbers, time.time(), idle[1], listing_complete)
               if idle is not None else set())
    review_numbers = set(review_numbers)
    waiting.difference_update(review_numbers)
    handoff_failed = False
    if shepherd is not None:
        try:
            shepherd_since = shepherd.activated(project.key)
            # A change with an active adoption is read every cycle: its stop must not wait for the
            # idle schedule while the worker can still spend.
            waiting.difference_update(number for key, number, _ in shepherd.active() if key == project.key)
            if listing_complete:
                # A complete listing confirms which adopted changes are no longer open.
                shepherd.closed(project.key, numbers)
        except (sqlite3.Error, OSError):
            log.exception("Shepherd activation unavailable for %s; will retry next cycle", project.key)
            shepherd = None
            handoff_failed = True
    due = [number for number in numbers if number not in waiting]
    read = 0
    candidates = {}
    for numbers in batched(due, 16):
        try:
            threads, complete = comment_threads(project, numbers)
        except Exception:
            log.exception("Comment read failed for %s changes %s", project.key, numbers)
            continue
        read += len(threads)
        active = set()
        for number, notes in threads.items():
            if shepherd is not None:
                try:
                    # Completeness is per change: a returned thread was read completely even when
                    # another change in this batch failed, and a change that failed has no thread here.
                    changed, verified = shepherd_commands(shepherd, project, number, notes, shepherd_since, True)
                    if number in review_numbers and verified and seen is not None:
                        seen.add((project.key, number))
                    if changed:
                        active.add(number)
                except (sqlite3.Error, OSError):
                    log.exception("Shepherd handoff unavailable for %s; will retry next cycle", project.key)
                    active.add(number)
                    shepherd = None
                    handoff_failed = True
            for note in notes:
                if not is_request(project, number, note, since):
                    continue
                comment = note["databaseId"]
                if jobs.recorded(project.key, number, comment):
                    continue
                if project.requester_policy == requester_access.FORGE_WRITE:
                    candidates[number, note["authorId"], comment] = note
                    active.add(number)  # Keep deferred writer checks on the next poll after this read.
                elif record_review(project, jobs, number, note, ack is not None) is not False:
                    active.add(number)
        # An incomplete read says nothing about the changes it asked for, so it never advances the schedule.
        # A request it did return is the exception: it is recorded now and will not count as new again,
        # so its change goes back to the poll interval here or never.
        if idle is not None:
            jobs.observed(project.key, [(number, *signature(notes), number in active)
                                        for number, notes in threads.items() if complete or number in active],
                          time.time(), *idle)
    if candidates:
        record_writer_reviews(project, jobs, candidates, ack is not None)
    if handoff_failed:
        # Public requests from this read have been recorded. A discovered stop may still
        # be uncommitted, so the caller must defer this project's private inference until the next read.
        raise ReviewError("Incomplete shepherd command handoff")
    return read, len(waiting)
