"""Discover review requests in the current open forge conversations."""
import asyncio
from bisect import bisect_right
from contextlib import closing
from datetime import datetime
from itertools import batched
import json
import logging
from operator import itemgetter
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.parse import quote

import httpx

from . import requester_access
from .gitlab_note import NOTE_BYTES, NOT_FOUND
from .gitlab_tls import client_options
from . import auto_preferences
from .providers import ATTRIBUTION
from .shepherd_settings import SettingsUnavailable, locked_settings
from .source import ReviewError, child_env, eligible_automatic_context, reviewer_token, run_forge

log = logging.getLogger(__name__)
PREFERENCE_NOTE_HELPER = Path(__file__).with_name("gitlab_note.py")
# Forge API requests for writer requests per cycle, for intake and queued requests together.
REQUESTS_PER_CYCLE = 48
# The most forge API requests each kind of check can send. A role check reads the change, the account
# and the role; a missing change reads its project instead and stops there. Author recovery reads the
# change and the comment, or the change and its project when the change is missing.
ROLE_REQUESTS, NOTE_REQUESTS, AUTHOR_REQUESTS = 3, 1, 2
# GitLab note reads per author group turn. Each can take up to NOTE_SECONDS, so the group then goes to the
# back and its other notes wait for its next turn, as a dispatch does.
NOTES_PER_TURN = 4
# Each forge call has its own time limit, so no lookup can use up the time of the next one.
NOTE_SECONDS = 15
# An automatic review's fresh read of one change's conversation before each reservation and write.
COMMAND_LIST_SECONDS = 15
# A request is a comment whose first line is exactly one of these commands. The value is the review tier, or
# "visual" for the comment that explains the change instead of looking for defects in it, or
# "security" for the advisory security review, which only projects with security_review accept.
# "help" is the comment that lists these commands, which no model takes part in.
# "dropped-<tier>" reruns a review at that tier and explains why its findings failed validation.
# The queue stores the requested mode alongside the tier.
DROPPED_COMMANDS = {"regular": "/review-dropped", "mid": "/review-dropped mid", "max": "/review-dropped max"}
COMMANDS = {"/review": "default", "/review-regular": "regular", "/review-mid": "mid", "/review-max": "max", "/review-f1": "f1",
            "/visual-review": "visual",
            "/security-review": "security",
            **{command: "dropped-" + tier for tier, command in DROPPED_COMMANDS.items()},
            **auto_preferences.COMMANDS,
            "/help": "help"}
# What the /help comment says of each kind. The facts are the README's: keep the two in step.
HELP = {
    "default": "Uses the project's default depth (regular for projects with no default).",
    "regular": "Reviews the patch and scanner evidence in one model call within the configured token limit, "
               "asking for up to REVIEW_MAX_FINDINGS findings (12 by default).",
    "mid": "Reviews more context and verifies findings at 2 times the regular limit, in up to 2 model calls.",
    "max": "Adds a deep pass over changed files, tests and earlier comments, then verifies findings. "
           "Up to 3 calls at 10 times the regular limit.",
    "f1": "Opt-in Assay F1 review: independent passes over the frozen change that can read the rest of the repository, "
          "without an input-token budget. With Claude, a last pass checks every finding.",
    "visual": "Explains where the diff is, what changed and what to check in at most one call with its own limit.",
    "security": "Advisory security review of the patch, scanner candidates and the target's trust boundary, in at most "
                "one call with its own limit. Never a merge gate. Answered only where the project enables it.",
    "dropped-regular": "Reruns a regular review of the current head to explain rejected findings after findings-dropped.",
    "dropped-mid": "Reruns a mid review to explain rejected findings, at the cost of /review-mid.",
    "dropped-max": "Reruns a max review to explain rejected findings, at the cost of /review-max.",
    "auto-subscribe": "Subscribes this change to automatic review within project policy. The command calls no model.",
    "auto-unsubscribe": "Stops automatic reviews on this change. The command calls no model.",
    "auto-status": "Shows this change's automatic review setting. The command calls no model.",
    "help": "Posts this list. It calls no model.",
}
HELP_HEADING = "Assay PR Agent commands"
# The whole answer to /review-f1 where F1 is off. The comment can be public, so it says nothing of the setup.
F1_OFF = f"F1 is switched off.\n\n{ATTRIBUTION}\n"


def command(body):
    """The line of a comment that can be a command: its first, without the space around it. What follows it, such as
    the line a tool signs its comments with, is not read as a command."""
    return body.strip().partition("\n")[0].rstrip()


def retry_command(tier):
    return next((name for name, value in COMMANDS.items() if value == tier), "/review")


def f1_enabled():
    return os.getenv("REVIEW_F1_ENABLED") == "1"


def help_text(f1=None):
    """The /help comment. Fixed text: nothing of the change or of what a requester wrote is in it.
    It lists /review-f1 only where F1 is enabled, or as f1 says."""
    f1 = f1_enabled() if f1 is None else f1
    rows = [f"- `{command}`: {HELP[kind]}" for command, kind in COMMANDS.items() if kind != "f1" or f1]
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


# The least time worth starting an eligibility read with.
AUTOMATIC_READ_MIN_SECONDS = 1


def automatic_head(project, number, *, timeout=5):
    """Return an eligible current head. No forge read is made in manual mode."""
    if project.auto_review.mode == "manual":
        return None
    context = run_forge("automatic-review-context", project, numbers=[number], timeout=timeout)
    if eligible_automatic_context(project, number, context):
        return context["headSha"]


def discover_automatic(project, numbers, jobs, *, deadline=None):
    """Return False when no time was left for this project's first read, so it keeps its turn."""
    # Resume after the previous candidate even when that read failed or a change closed.
    # Give comment discovery the earlier part of each cycle and bound this optional work.
    numbers = sorted(numbers)
    offset = bisect_right(numbers, jobs.automatic_cursor.get(project.key, 0))
    order = numbers[offset:] + numbers[:offset]
    deadline = time.monotonic() + 10 if deadline is None else deadline
    for index, number in enumerate(order[:16]):
        remaining = deadline - time.monotonic()
        if remaining < AUTOMATIC_READ_MIN_SECONDS:
            # Too little time for a read: the change keeps its turn for the next cycle.
            return index > 0
        jobs.automatic_cursor[project.key] = number
        mode = jobs.auto_mode(project, number)
        if mode == "manual":
            continue
        once = mode == "once-when-ready"
        if once and jobs.automatic_spent(project.key, number):
            continue
        try:
            head = automatic_head(auto_preferences.as_project(project, mode), number, timeout=min(5, remaining))
        except Exception:
            log.exception("Could not verify automatic review eligibility for %s #%d", project.key, number)
            continue
        if head:
            jobs.enqueue_automatic(project.key, number, head, once=once)
    return True


def change_closed(project, number, *, timeout=5):
    """One read of the change's own state: True when it is closed, False when open, None if unknown."""
    try:
        change = run_forge("change", project, numbers=[number], timeout=timeout)
    except Exception:
        log.warning("Could not confirm whether %s #%d closed; its automatic review setting is kept", project.key, number)
        return None
    if not isinstance(change, dict) or change.get("url") != project.change_url(number):
        return None
    # Only a state known to be final closes it: an unknown, transient or malformed one keeps the setting.
    state = change.get("state")
    return {"open": False, "opened": False, "closed": True, "merged": True}.get(state) if isinstance(state, str) else None


def comment_threads(project, numbers, *, verb="comments", timeout=120):
    result = run_forge(verb, project, numbers=numbers, timeout=timeout)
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
            or command(note["body"]) not in commands or not note.get("createdAt")
            or note["createdAt"] != note.get("updatedAt")):
        return False
    if (commands is COMMANDS and COMMANDS[command(note["body"])] == "security"
            and not getattr(project, "security_review", False)):
        # Opt-in per project: elsewhere the command is an ordinary comment, never queued or answered.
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


def gitlab_notes(project, number, *, deadline=None):
    base = os.environ.get("GITLAB_API_BASE", "").rstrip("/")
    if base != project.url.removesuffix("/" + project.slug) + "/api/v4":
        raise ReviewError("GITLAB_API_BASE must match the project's HTTPS instance /api/v4")
    token = reviewer_token("gitlab", project.slug, project.checkout, deadline=deadline)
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


def bounded_gitlab_note(url, token, deadline):
    request = json.dumps({"url": url, "token": token}).encode()
    env = child_env()
    if "REVIEW_FORGE_DIR" in os.environ:
        env["REVIEW_FORGE_DIR"] = os.environ["REVIEW_FORGE_DIR"]
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("GitLab preference verification deadline expired")
    # The parent owns the deadline and reaps the child even if its DNS resolver is blocked.
    try:
        result = subprocess.run([sys.executable, "-I", str(PREFERENCE_NOTE_HELPER)], input=request, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=remaining)
    except subprocess.TimeoutExpired:
        raise TimeoutError("GitLab preference verification deadline expired") from None
    # A child that exited within its timeout finished its read; its answer stands.
    if result.returncode == NOT_FOUND:
        return None
    if result.returncode or len(result.stdout) > NOTE_BYTES:
        raise ReviewError("Could not read the GitLab preference note")
    latest = json.loads(result.stdout)
    if not isinstance(latest, dict):
        raise ReviewError("Invalid GitLab preference note response")
    return latest


def verified_gitlab_note(project, number, note, *, seconds=None, deadline=None):
    """GitLab's own copy of a listed command note, or None unless it is a public, unedited note by the same human."""
    # The list adapter omits note visibility and rounds GitLab timestamps to
    # seconds. Check both on this single candidate before a public response.
    # A bounded read also bounds its token wait, as a role check does.
    token_deadline = None
    if seconds is not None or deadline is not None:
        token_deadline = time.monotonic() + requester_access.TOKEN_SECONDS
        if deadline is not None:
            token_deadline = min(token_deadline, deadline)  # A shared pass deadline bounds the wait too.
    notes_url, token = gitlab_notes(project, number, deadline=token_deadline)
    url = f"{notes_url}/{note['databaseId']}"
    if deadline is not None:
        latest = bounded_gitlab_note(url, token, deadline)
    elif seconds is not None:
        # The time limit starts after the token is in hand, so a credential wait cannot use it up.
        latest = asyncio.run(requester_access.gitlab_note(url, token, time.monotonic() + seconds))
    else:
        response = httpx.get(url, headers={"PRIVATE-TOKEN": token}, follow_redirects=False, timeout=15, **client_options())
        if response.status_code == 404:
            return None
        response.raise_for_status()
        latest = response.json()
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


def exact_gitlab_time(project, number, note, since, *, deadline=None):
    """The verified note's full-precision creation time, or None if it is not public or predates since."""
    latest = verified_gitlab_note(project, number, note, deadline=deadline)
    if latest is None:
        return None
    try:
        created = datetime.fromisoformat(latest["created_at"])
    except (TypeError, ValueError):
        return None
    return created.timestamp() if created.tzinfo is not None and created >= since else None


def auto_preference_commands(project, number, notes, db, since, *, acknowledge=False, deadline=None,
                             note_cursors=None, settings_only=False):
    changed = False
    verified = True
    reopening = auto_preferences.boundary_pending(db, project, number)
    if reopening:
        identifiers = [note.get("databaseId") for note in notes]
        if any(type(comment) is not int or not 0 < comment < 2**63 for comment in identifiers):
            return False, False
        auto_preferences.observe_boundary(db, project, number, max(identifiers, default=0))
    # Both forges list whole seconds, so the activation's own second counts as after it, as for
    # shepherd commands. GitLab then re-verifies the full note timestamp against the exact cutoff.
    listed = since.replace(microsecond=0)
    candidates = [note for note in notes if is_request(project, number, note, listed, auto_preferences.COMMANDS)
                  and 0 < note["databaseId"] < 2**63
                  and not (settings_only and auto_preferences.COMMANDS[command(note["body"])] == "auto-status")]
    thread = project.key, number
    if note_cursors is not None:
        # A single slow note can use this conversation's entire allotted verification time.
        # Resume after that note when the poller returns to the conversation.
        by_id = itemgetter("databaseId")
        candidates.sort(key=by_id)
        offset = bisect_right(candidates, note_cursors.get(thread, 0), key=by_id)
        candidates = candidates[offset:] + candidates[:offset]
    # A status command changes no setting. It is read after the setting commands, so it never holds
    # back the reopening boundary, and one that runs out of time waits for the next pass.
    candidates.sort(key=lambda note: auto_preferences.COMMANDS[command(note["body"])] == "auto-status")
    sealed = interrupted = False
    unresolved = []  # Setting commands whose verification failed in this pass.

    def seal():
        nonlocal sealed
        if not sealed and reopening and verified and (deadline is None or time.monotonic() < deadline):
            auto_preferences.seal_boundary(db, project, number)
            sealed = True

    for note in candidates:
        status = auto_preferences.COMMANDS[command(note["body"])] == "auto-status"
        if status:
            seal()
        if deadline is not None and time.monotonic() >= deadline:
            if status:
                interrupted = True  # The next pass resumes after the note read last.
                break
            return changed, False
        comment = note["databaseId"]
        if auto_preferences.recorded(db, project, number, comment):
            continue
        if project.provider == "gitlab":
            if note_cursors is not None:
                note_cursors[thread] = comment
            try:
                note_deadline = time.monotonic() + 15 if deadline is None else deadline
                created = exact_gitlab_time(project, number, note, since, deadline=note_deadline)
            except (OSError, ValueError, ReviewError, httpx.HTTPError) as error:
                log.exception("Could not verify automatic review command for %s #%d", project.key, number)
                # Running out of the pass's shared time is not a failed verification of the note.
                try:
                    listed = datetime.fromisoformat(note["createdAt"]).timestamp()
                except (TypeError, ValueError, KeyError):
                    listed = None
                kind = auto_preferences.COMMANDS[command(note["body"])]
                # A command at or below the reopening boundary, before or after the boundary seals, may
                # predate the closure and can only be undecided: it has a bounded number of tries, and a
                # subscribe never holds the change back.
                carried = comment <= auto_preferences.boundary_high_water(db, project, number)
                dropped = auto_preferences.unverified(db, (project.key, number, comment), status=kind == "auto-status",
                                                      counted=not isinstance(error, TimeoutError), listed=listed,
                                                      carried=carried)
                # A status command changes no setting: it is retried, but never holds back a review
                # or the reopening boundary.
                if kind != "auto-status" and not dropped and not (carried and kind == "auto-subscribe"):
                    unresolved.append(note)
                    verified = False  # Until the stored setting is shown to be newer, after the loop.
                continue
            if created is None:
                with db:
                    auto_preferences.ignore(db, (project.key, number, comment))
                continue
        else:
            created = datetime.fromisoformat(note["createdAt"]).timestamp()
        kind = auto_preferences.COMMANDS[command(note["body"])]
        changed |= auto_preferences.record(db, project, number, comment, kind, note["authorId"], created,
                                           acknowledge=acknowledge)
    # An unresolved command still matters unless the stored setting is certainly newer than it.
    def superseded(note):
        try:
            listed = datetime.fromisoformat(note["createdAt"]).timestamp()
        except (TypeError, ValueError, KeyError):
            return False
        return auto_preferences.supersedes(db, project, number, note["databaseId"], listed)

    if unresolved and all(superseded(note) for note in unresolved):
        verified = True
    seal()
    if verified and not interrupted and note_cursors is not None:
        note_cursors.pop(thread, None)
    return changed, verified


def refresh_auto_preferences(project, number, db, since, *, acknowledge=False):
    # The previous poll may have waited behind manual jobs. Check the change again before allowing
    # its automatic review to proceed, even when its last scheduled thread read was complete.
    # Listing a long conversation has its own limit; the verification budget starts after it.
    notes = comment_threads(project, [number], timeout=COMMAND_LIST_SECONDS)[0].get(number)
    if notes is None:
        return False
    deadline = time.monotonic() + 5
    # A status command changes no setting. The poll answers it; it never holds back a review.
    _, verified = auto_preference_commands(project, number, notes, db, since,
                                           acknowledge=acknowledge, deadline=deadline, settings_only=True)
    return verified and time.monotonic() < deadline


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
        verified.append((note["databaseId"], note["authorId"], command(note["body"])))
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
                public = verified_gitlab_note(project, number, note, seconds=NOTE_SECONDS) is not None
        except (OSError, ValueError, ReviewError, httpx.HTTPError, RecursionError, subprocess.SubprocessError, KeyError,
                TypeError, AttributeError):
            # A slow or malformed token mint is as unknown as a failed note read.
            log.exception("Could not verify GitLab note %s!%d/%d", project.slug, number, comment)
            return None
        if not public:
            jobs.enqueue(project.key, number, comment, "ignored")
            return False
    tier = COMMANDS[command(note["body"])]
    if tier == "default":
        tier = project.default_tier
    # Marked by the cycle once the reading is done, within a time budget: see Acknowledgement.mark.
    # The author is kept under either policy, so a later switch to forge write access can check it.
    jobs.enqueue(project.key, number, comment, tier=tier, acknowledge=acknowledge, author=note["authorId"])
    return True


def writer_reads(jobs, intake, acknowledge, queued=(), dispatch=None, *, mark_waiting=None):
    """Check current writer access for new and queued writer requests, in one fair queue with one cap.

    intake holds (project, candidates, listed, still_open) per project read this cycle; queued holds
    (project, job, author) for rows already queued. Work is grouped by (project, change, author), the
    identity a permission read decides. Items are served by when each was last attempted, a new item
    counting from when it was first seen, and every item that gets a read moves to the back. At most
    REQUESTS_PER_CYCLE forge API requests run, each check charged the most requests it can send: role checks,
    author recoveries and GitLab note reads. The rest wait
    for the next cycle. dispatch(project, job, allowed) settles or starts a queued request.
    mark_waiting marks the requests this turn accepted before it dispatches a new one."""
    order = jobs.read_order
    present, notes = {}, {}  # Dicts, so arrival turns follow the listing order.
    for project, candidates, _, _ in intake:
        for (number, author, comment), note in candidates.items():
            present.setdefault((project.key, number, author), (project, {}))[1][comment] = note
            if project.provider == "gitlab":
                # Each GitLab note read is its own item within its author's group, so notes whose
                # verification keeps failing cannot hold back a later one.
                notes[project.key, number, author, comment] = None
    for project, job, author in queued:
        # A row queued before authors were stored is its own item until its author is read again.
        present.setdefault((project.key, job[1], author if author is not None else ("comment", job[2])),
                           (project, {}))
    read = {project.key: (listed, still_open) for project, _, listed, still_open in intake}
    for key in list(order):
        if key not in present and key not in notes and key[0] in read:
            listed, still_open = read[key[0]]
            if key[1] in listed or (still_open is not None and key[1] not in still_open):
                del order[key]  # Its change was read and nothing is left of it, or the change is closed.
    for key in (*present, *notes):
        order.setdefault(key, jobs.next_read_turn())
    reads = 0
    for key in sorted(present, key=order.__getitem__):
        project, comments = present[key]
        _, number, author = key
        if type(author) is not int:
            cost = AUTHOR_REQUESTS
        else:
            # A role read without room for one of its notes would be spent for nothing.
            cost = ROLE_REQUESTS + (NOTE_REQUESTS if project.provider == "gitlab" and comments else 0)
        if reads + cost > REQUESTS_PER_CYCLE:
            # The item keeps its place, so it comes first next cycle; cheaper work may use what is left.
            continue
        order[key] = jobs.next_read_turn()
        reads += AUTHOR_REQUESTS if type(author) is not int else ROLE_REQUESTS
        try:
            if type(author) is not int:
                job = project.key, number, author[1]
                recovered = requester_access.comment_author(project, number, author[1])
                if recovered is False and dispatch is not None:
                    dispatch(project, job, False)
                elif type(recovered) is int:
                    jobs.set_requester(job, recovered)  # Checked as its author's item from the next cycle.
                if recovered is not None:
                    del order[key]
                continue
            decision = requester_access.allowed(project, number, author)
            settled = decision is not None
            gitlab = project.provider == "gitlab"

            def dispatch_queued():
                # A denial fails every queued request at once. A passed read starts one review per turn:
                # the group then goes to the back, so other groups interleave and each further review
                # gets its own fresh read in a later turn.
                nonlocal settled, ran
                queued = jobs.queued_for(project.key, number, author)
                for job in queued if decision is False else queued[:1]:
                    dispatch(project, job, decision)
                if decision is True and queued:
                    ran = True
                    settled = settled and len(queued) == 1

            # GitLab note reads can take minutes, so queued requests are dispatched on the role read first;
            # a request a note read records here is dispatched on a fresh read next cycle.
            ran = False  # Whether a review ran on a passed read, after which that read is out of date.
            if gitlab and decision is not None and dispatch is not None:
                dispatch_queued()
            # Within the group, notes are served by when each was last read, new ones from their arrival.
            ordered = sorted(comments, key=lambda comment: order[key + (comment,)]) if gitlab else list(comments)
            noted = 0
            accepted = []
            for comment in ordered:
                note_key = key + (comment,)
                if decision is False:
                    jobs.enqueue(project.key, number, comment, "ignored")
                    order.pop(note_key, None)
                elif decision is True:
                    if ran:
                        settled = False  # Recorded on a fresh read next cycle.
                        continue
                    if gitlab:
                        if noted >= NOTES_PER_TURN or reads + NOTE_REQUESTS > REQUESTS_PER_CYCLE:
                            settled = False
                            continue
                        noted += 1
                        reads += NOTE_REQUESTS
                        order[note_key] = jobs.next_read_turn()
                    recorded = record_review(project, jobs, number, comments[comment], acknowledge, bounded=True)
                    if recorded is None:
                        settled = False
                    else:
                        order.pop(note_key, None)
                        if recorded:
                            accepted.append((project, number, comment))
                            if gitlab:
                                # The new review waits for its own read: the group keeps its turn as a dispatch
                                # item instead of arriving again behind newer work.
                                settled = False
            if accepted and mark_waiting is not None:
                mark_waiting(accepted)
            if not gitlab and decision is not None and dispatch is not None:
                dispatch_queued()
            if settled:
                del order[key]
        except Exception:
            log.exception("Writer authorization failed for %s #%d; will retry next cycle", project.key, number)


def poll_project(project, jobs, since, ack=None, idle=None, *, shepherd=None, review_numbers=(), seen=None,
                 writer_intake=None, automatic_numbers=None, deferred_preferences=None, defer_closures=False):
    """Read new requests; return how many open changes were read and how many were left for a later cycle.

    idle is (poll interval, cap). A change whose complete read found nothing new waits twice as long
    before its next read, up to the cap. New comments or a request return it to the poll interval.

    review_numbers are changes with a queued private review. Each one whose commands this read
    verified is added to seen; only those may have their private review dispatched this cycle.

    With writer_intake, a list, the forge permission checks of new writer requests are added to it for
    the caller to run with the queued writer requests after the reviews already queued, instead of here.
    """
    numbers, listing_complete = open_changes(project)
    opened = numbers
    if automatic_numbers is not None and auto_preferences.permitted(project):
        # Automatic discovery needs only the open changes: a failed comment read or intake does not hold it up.
        automatic_numbers[project.key] = opened
    waiting = (jobs.waiting(project.key, numbers, time.time(), idle[1], listing_complete)
               if idle is not None else set())
    # Within a cycle, closure reads wait until the requests have been handled; a lone poll makes them now.
    confirm = None if defer_closures else (lambda number, **limit: change_closed(project, number, **limit))
    waiting.difference_update(jobs.subscribed_changes(project, numbers, listing_complete, confirm=confirm))
    # A reopened change stays out of automatic review until a read seals its boundary: read it now.
    waiting.difference_update(jobs.reopened_changes(project, numbers))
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
    candidates, listed = {}, set()
    for numbers in batched(due, 16):
        try:
            threads, complete = comment_threads(project, numbers)
        except Exception:
            log.exception("Comment read failed for %s changes %s", project.key, numbers)
            continue
        read += len(threads)
        listed.update(threads)
        active = set()
        for number, notes in threads.items():
            with closing(sqlite3.connect(jobs.path)) as db:
                if project.provider == "gitlab" and deferred_preferences is not None:
                    if (auto_preferences.boundary_pending(db, project, number)
                            or any(is_request(project, number, note, since.replace(microsecond=0),
                                              auto_preferences.COMMANDS) and 0 < note["databaseId"] < 2**63
                                   and not auto_preferences.recorded(db, project, number, note["databaseId"])
                                   for note in notes)):
                        deferred_preferences.append((project.key, number, notes))
                        active.add(number)
                else:
                    changed, verified = auto_preference_commands(project, number, notes, db, since,
                                                                  acknowledge=ack is not None)
                    if changed or not verified:
                        active.add(number)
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
                tier = COMMANDS[command(note["body"])]
                if tier in auto_preferences.KINDS:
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
    if project.requester_policy == requester_access.FORGE_WRITE:
        intake = project, candidates, listed, set(opened) if listing_complete else None
        if writer_intake is None:
            writer_reads(jobs, [intake], ack is not None)
        else:
            writer_intake.append(intake)
    if handoff_failed:
        # Public requests from this read have been recorded. A discovered stop may still
        # be uncommitted, so the caller must defer this project's private inference until the next read.
        raise ReviewError("Incomplete shepherd command handoff")
    return read, len(waiting)
