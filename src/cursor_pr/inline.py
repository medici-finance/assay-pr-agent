"""Post optional inline comments on the reviewed head after a successful summary.

The write goes through the forge helper's review-comments verb, which calls Assay's
forgechange.PublishReviewComments: the head check before each write, the visibility and
content checks of the summary comment, the duplicate marker and the audit record are the
library's. This module chooses what to post, names the reviewer identity GitHub needs,
keeps the receipts, names the file the helper appends the library's audit records to,
and reports the outcome.
"""
from dataclasses import dataclass
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

import httpx

from . import forge_status, providers, severity
from .credentials import private_file
from .scanners import fence, redact, safe_path
from .setup import state_dir
from .source import ReviewError, publication, reviewer_token, run_forge, valid_sha, withheld_identifiers

log = logging.getLogger(__name__)
# Caps for the two code spans; the summary comment carries each finding in full.
CAPS = (255, 2000)
PAGES = 20
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
KEY = re.compile(r"[0-9a-f]{24}")
# How the library names the one comment it refused a whole call for, before any write.
REFUSED = re.compile(r"inline comment ([1-9][0-9]*): ")
RESULTS = ("posted", "already-present", "unplaceable")
# A run reads the head before each write and may post each comment as a review of its own.
TIMEOUT = 180


class Stale(ReviewError):
    """The change moved on since the review, so its lines may no longer be the same code."""


@dataclass
class Progress:
    posted: int = 0
    refused: int = 0


def comments(value, *, withheld=()):
    """(path, line, body, display prefix) per placeable model finding, plus the refusal count."""
    rows, seen, placed, left = [], set(), set(), 0
    # The cap is the line-comment budget: a finding past it is in the summary and its follow-ups only.
    # A finding the forge helper refused in the summary is not sent again here.
    for f in sorted((f for f in value["findings"] if not f.get("beyond_cap") and not f.get("refused")),
                    key=severity.rank):
        line = f["line"]
        # An F1 finding whose path the forge cannot represent is reported only in the summary.
        if not (f.get("anchored", True) and safe_path(f["path"]) and type(line) is int and line > 0
                and isinstance(f["title"], str) and f["title"].strip()
                and isinstance(f["message"], str) and f["message"].strip()):
            left += 1
            continue
        body = "\n\n".join(fence(redact(part, withheld), cap) for part, cap in zip((f["title"], f["message"]), CAPS))
        identity = (f["path"], line, body)
        # Two findings can read the same on one line, for example when only their end lines differ
        # or titles share the capped prefix. A severity label does not create a new thread. A twin
        # whose own title and message the placed comment already carries is neither refused nor
        # left out; one whose text was cut to match is left out.
        text = (f["path"], line, *(fence(redact(part, withheld)) for part in (f["title"], f["message"])))
        if identity in seen:
            left += text not in placed
            placed.add(text)
            continue
        seen.add(identity)
        placed.add(text)
        rows.append((*identity, severity.label(f, withheld=withheld)))
    return rows, left


def github_comments(client, headers, endpoint):
    """The change's comments, newest page first, up to PAGES pages.

    The summary is among the newest comments, so a long conversation must not push it past the
    pages read. Only the page number is taken from the last-page link; each request is built here.
    """
    def read(page):
        response = client.get(endpoint, params={"page": page, "per_page": 100}, headers=headers)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ReviewError("Invalid GitHub comment list")
        return [row for row in rows if isinstance(row, dict)], response

    rows, response = read(1)
    link = (response.links.get("last") or {}).get("url", "")
    last = parse_qs(urlsplit(link).query).get("page", ["1"])[-1]
    if not re.fullmatch(r"[1-9][0-9]{0,6}", last):
        raise ReviewError("Invalid GitHub comment list")
    last = int(last)
    for page in range(last, max(last - PAGES, 0), -1):
        yield from rows if page == 1 else read(page)[0]
    if last > PAGES:
        raise ReviewError("Too many GitHub comments to check for the reviewer identity")


def reviewer(project, address, value):
    """The GitHub account the App posts as: the library needs it, and an installation token cannot read it.

    The summary just posted is the App's own comment. GitHub names the App that posted a comment
    independently of its text, and the same configured App ID mints the reviewer credential.
    """
    app_id = os.getenv("REVIEW_FORGE_APP_ID", "")
    if not re.fullmatch(r"[1-9][0-9]*", app_id):
        raise ReviewError("Could not identify the reviewer identity on the change")
    first = f"{providers.LABELS[value.get('provider', 'cursor')]} review of {value['head']}"
    number = int(address.rsplit("#", 1)[1])
    with forge_status.connection(address, value["source"], project.checkout) as (client, _, slug, _, headers):
        endpoint = f"https://api.github.com/repos/{slug}/issues/{number}/comments"
        for row in github_comments(client, headers, endpoint):
            integration, author = row.get("performed_via_github_app") or {}, row.get("user") or {}
            if (type(integration.get("id")) is int and integration["id"] == int(app_id) and author.get("type") == "Bot"
                    and type(author.get("id")) is int and author["id"] > 0
                    and str(row.get("body") or "").split("\n", 1)[0] == first):
                return author["id"]
    raise ReviewError("Could not identify the reviewer identity on the change")


def settled(answer, rows):
    """The helper's outcomes, checked against what was asked.

    The library settles the comments it need not write before those it writes, so the outcomes
    are matched to the comments by place, not by position.
    """
    outcomes = answer.get("outcomes") if isinstance(answer, dict) else None
    if not isinstance(outcomes, list) or len(outcomes) > len(rows) or not isinstance(answer.get("audit"), list):
        raise ReviewError("Invalid inline comment publication answer")
    asked = [(path, line) for path, line, _, _ in rows]
    for outcome in outcomes:
        place = (outcome.get("path"), outcome.get("line")) if isinstance(outcome, dict) else None
        if (place not in asked or outcome.get("result") not in RESULTS or not isinstance(outcome.get("key"), str)
                or not KEY.fullmatch(outcome["key"])):
            raise ReviewError("Invalid inline comment publication answer")
        asked.remove(place)
    return outcomes


def appended(path, offset, slug, number, head):
    """The inline-comment records for this change and head appended to the audit file since offset."""
    try:
        with path.open("rb") as audit:
            audit.seek(offset)
            lines = audit.read().splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (isinstance(record, dict) and record.get("operation") == "inline-comment" and record.get("number") == number
                and record.get("head") == head and str(record.get("repository", "")).lower() == slug.lower()
                and isinstance(record.get("key"), str) and KEY.fullmatch(record["key"])):
            records.append(record)
    return records


def keep(outcomes, held, receipts, progress):
    """Count the settled comments, then save a receipt for each that is on the forge."""
    # Counted first: what the forge shows is posted, also if its receipt cannot be saved.
    progress.posted += sum(o["result"] == "posted" for o in outcomes)
    progress.refused += sum(o["result"] == "unplaceable" for o in outcomes)
    landed = {o["key"] for o in outcomes if o["result"] in ("posted", "already-present")}
    if landed - held:
        private_file(receipts, "\n".join(sorted(held | landed)))
        held.update(landed)


def post(address, value, project, state, rows, progress, *, before_post=None):
    head, url = value["head"], value["source"]
    if not isinstance(head, str) or not SHA.fullmatch(head):
        raise ReviewError("The reviewed head is not a commit SHA")
    number = int(address.rsplit("#", 1)[1])
    provider, slug, _ = forge_status.change(address, url)
    if not project or project.provider != provider or project.slug != slug or project.change_url(number) != url:
        raise ReviewError("The inline comment target is not a configured review project")
    directory = state / "inline-publications"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(json.dumps([project.key, number, head]).encode()).hexdigest()
    # The library takes the receipt lookup as the caller's to serialize.
    with (directory / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # GitLab's library reads the account from the token itself.
        author = reviewer(project, address, value) if provider == "github" else 0
        # A receipt says this account posted the comment: another account on the same state volume
        # must not take it for its own. GitLab's account is read by the library, not here, so its
        # receipts belong to the credential; a new token starts afresh, and the library's own
        # marker then finds what it posted.
        account = author if provider == "github" else hashlib.sha256(
            ("gitlab-credential\0" + reviewer_token(provider, slug, project.checkout)).encode()).hexdigest()
        receipts = directory / (hashlib.sha256(json.dumps([project.key, number, head, account]).encode()).hexdigest() + ".receipts")
        # One audit file per change and head, under the lock this run holds: the helper's repair
        # of a torn record and its appends cannot interleave with another run's, and what is
        # appended to it during a call is that call's.
        audit = directory / (key + ".audit.jsonl")
        held = set(receipts.read_text().split()) if receipts.is_file() else set()
        policy = publication(project, number, head, "")
        def publish_batch(batch, deadline):
            while batch:
                review = dict(Number=number, Head=head, MaxVisibility=policy["MaxVisibility"], AuthorID=author,
                              HumanLogins=policy["HumanLogins"], PrivateRepositories=policy["PrivateRepositories"],
                              WithheldIdentifiers=policy["WithheldIdentifiers"],
                              Comments=[dict(Path=path, Line=line, Body=body,
                                             **({"DisplayPrefix": prefix} if prefix else {}))
                                        for path, line, body, prefix in batch])
                offset = audit.stat().st_size if audit.exists() else 0
                timeout = TIMEOUT
                if before_post is not None:
                    try:
                        before_post()
                    except ReviewError as error:
                        raise Stale(str(error)) from error
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        raise ReviewError("Automatic inline publication exceeded its time limit")
                try:
                    answer = run_forge("review-comments", project, review=review, receipts=sorted(held),
                                       audit_file=audit, timeout=timeout)
                except Exception:
                    # A helper stopped without an answer, by the timeout or otherwise, still appended a
                    # record of each comment it settled. Those are counted and given receipts; the
                    # helper's own failure stays the one reported.
                    try:
                        logged = appended(audit, offset, slug, number, head)
                        keep([row for row in logged if row["result"] in RESULTS], held, receipts, progress)
                    except OSError as error:
                        log.warning("Inline comment receipts for %s were not saved (%s)", address, type(error).__name__)
                    raise
                # The library refuses the whole call, before any write, for one comment it will not
                # send, and names it. That finding is left out, so it costs only itself, and the rest
                # are sent again. The summary may have carried less of its text than the comment does.
                refused = REFUSED.match(str(answer.get("error") or "")) if isinstance(answer, dict) else None
                if not (refused and answer.get("outcomes") == [] and 1 <= int(refused[1]) <= len(batch)):
                    break
                log.warning("Inline comment %s for %s was refused by the library's checks and left out", refused[1], address)
                batch = batch[:int(refused[1]) - 1] + batch[int(refused[1]):]
                progress.refused += 1
            if not batch:
                return None  # Every row was refused and counted; nothing of it was sent.
            outcomes = settled(answer, batch)
            keep(outcomes, held, receipts, progress)
            if error := answer.get("error"):
                try:
                    current = run_forge("change", project, numbers=[number]).get("headSha")
                except Exception:
                    current = None
                if valid_sha(current) and current != head:
                    raise Stale("the change moved on since the review")
                raise ReviewError(str(error))
            return len(outcomes) == len(batch) and all(o["result"] == "already-present" for o in outcomes)

        # The helper itself checks the exact source head before each write. Automatic reviews
        # additionally recheck authorization before every individual helper write.
        batches = ([row] for row in rows) if before_post is not None else (rows,)
        deadline = time.monotonic() + TIMEOUT
        # A run is already present only when something was sent and all of it was there.
        results = []
        for batch in batches:
            if (result := publish_batch(batch, deadline)) is not None:
                results.append(result)
        all_present = bool(results) and all(results)
    if progress.posted:
        return "posted"
    return "already-present" if all_present else "failed"


def requested(args):
    return (args.change and args.post and not args.estimate
            and (getattr(args, "inline_comments", False) or os.getenv("REVIEW_INLINE_COMMENTS") == "1"))


def outcome(args, value, *, before_post=None):
    """Keys for the report. Inline comments never change the review's own result or exit code."""
    if not requested(args) or value.get("publication") != "posted-or-already-present":
        return {"inline_publication": "skipped"}
    progress = Progress()
    interrupted = False
    try:
        project = getattr(args, "forge_project", None)
        rows, progress.refused = comments(value, withheld=withheld_identifiers(project.visibility) if project else ())
        # Findings none of which could be placed are not a run that was off.
        result = "failed" if progress.refused else "skipped"
        if rows:
            state = getattr(args, "forge_state", None) or state_dir()
            result = post(args.change, value, project, state, rows, progress,
                          before_post=before_post)
    except Stale as error:
        log.warning("Inline comments for %s were not posted (%s)", args.change, error)
        result = "stale"
    except Exception as error:
        reason = str(error) if isinstance(error, ReviewError) else (
            f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__)
        log.warning("Inline comment publication for %s stopped (%s)", args.change, reason)
        result = "failed"
        interrupted = isinstance(error, subprocess.TimeoutExpired)
    if progress.refused:
        log.warning("Inline comments for %s: %d posted, %d refused by the forge or left out",
                    args.change, progress.posted, progress.refused)
    report = {"inline_publication": result, "inline_posted": progress.posted, "inline_refused": progress.refused}
    if interrupted:
        report["inline_publication_interrupted"] = True
    return report
