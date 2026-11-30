"""Queue authorized GitHub check reruns from signed App deliveries."""
import argparse
from contextlib import closing
import hashlib
import fcntl
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

import httpx
import logging

from .config import load_config
from .credentials import APP_ID, INSTALL_ID
from .forge_status import NAME as CHECK_NAME
from .requester_access import ALLOWLIST
from .setup import apply_saved_setup, state_dir
from .source import ReviewError, reviewer_token, valid_sha

MAX_DELIVERY_BYTES = 2 * 1024 * 1024
log = logging.getLogger(__name__)


class RevalidationUnavailable(Exception):
    """The repository identity could not be revalidated because its lookup was interrupted."""


def positive(value):
    return type(value) is int and 0 < value < 2**63


def authenticate(body, signature, secret):
    if not secret or len(body) > MAX_DELIVERY_BYTES:
        raise ValueError("GitHub delivery is missing authentication or exceeds the supported size")
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not isinstance(signature, str) or not signature.isascii() or not hmac.compare_digest(signature, expected):
        raise ValueError("GitHub delivery signature did not match")
    return json.loads(body)


def request(payload, projects, app, installation):
    """Bind the signed event to this one configured check, repository, and immutable source."""
    if (not isinstance(payload, dict) or payload.get("action") != "rerequested"
            or not positive(app) or not positive(installation)):
        raise ValueError("GitHub check rerun does not match this installation")
    try:
        repository = payload["repository"]["full_name"]
        repository_id = payload["repository"]["id"]
        matches = [project for project in projects.values()
                   if project.provider == "github" and project.url.casefold() == "https://github.com/" + repository.casefold()]
        if len(matches) != 1:
            raise ValueError("GitHub check rerun does not identify a configured repository")
        project = matches[0]
        run = payload["check_run"]
        sender = payload["sender"]
        actor, login = sender["id"], sender.get("login")
        check = run["id"]
        head = run["head_sha"]
        details = run["details_url"]
        configured_app, configured_installation = run["app"]["id"], payload["installation"]["id"]
    except (KeyError, TypeError):
        raise ValueError("GitHub check rerun does not identify a configured review") from None
    if (project.provider != "github" or project.slug.casefold() != repository.casefold() or not positive(repository_id)
            or not positive(configured_app) or configured_app != app
            or not positive(configured_installation) or configured_installation != installation
            or run.get("name") != CHECK_NAME or not positive(check) or not valid_sha(head)
            or project.requester_policy != ALLOWLIST or not positive(actor) or actor not in project.requesters
            or sender.get("type") != "User" or not isinstance(login, str) or login.casefold() in ("", "ghost")):
        raise ValueError("GitHub check rerun is outside the configured requester or check scope")
    prefix = project.url + "/pull/"
    number = details[len(prefix):] if isinstance(details, str) and details.casefold().startswith(prefix.casefold()) else ""
    if not re.fullmatch(r"[1-9][0-9]{0,18}", number) or not positive(int(number)):
        raise ValueError("GitHub check rerun lacks an exact configured pull request address")
    return project.key, int(number), check, actor, head, app, installation, repository_id


def enqueue(state, item):
    """One signed rerun per check, using the poller's own head-bound request row."""
    project, number, check, actor, head, app, installation, repository_id = item
    queue = (state / "requests.sqlite3").resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(queue, uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS native_reruns (
            project TEXT NOT NULL, number INTEGER NOT NULL, comment INTEGER NOT NULL, actor INTEGER NOT NULL,
            app INTEGER NOT NULL, installation INTEGER NOT NULL, repository INTEGER NOT NULL, PRIMARY KEY(project, number, comment))""")
        comment = -check  # An internal identity. Forge comment IDs are always positive.
        inserted = db.execute("""INSERT OR IGNORE INTO requests (project, number, comment, status, head)
            VALUES (?,?,?,'queued',?)""", (project, number, comment, head))
        if inserted.rowcount:
            db.execute("INSERT INTO native_reruns VALUES (?,?,?,?,?,?,?)",
                       (project, number, comment, actor, app, installation, repository_id))
            return "queued"
        row = db.execute("SELECT status FROM requests WHERE project=? AND number=? AND comment=?",
                         (project, number, comment)).fetchone()
        if row and row[0] == "failed":
            return "the previous rerun failed or its head moved; use /review to request a fresh review"
        if row and row[0] in ("queued", "started"):
            return "this check already has a recorded rerun, still pending"
        return "this check already has a recorded rerun; use /review to request a fresh review"


def signed_head(database, job):
    """The source head the signed delivery named, kept on the rerun's request row."""
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT head FROM requests WHERE project=? AND number=? AND comment=?", job).fetchone()
    except sqlite3.Error as error:
        raise RevalidationUnavailable from error  # A busy queue is retried like the identity recheck.
    if row is None or not valid_sha(row[0]):
        raise ValueError("A native rerun has no signed head")
    return row[0]


def signed_repository(database, job):
    """The immutable repository ID the signed delivery named."""
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT repository FROM native_reruns WHERE project=? AND number=? AND comment=?",
                             job).fetchone()
    except sqlite3.Error as error:
        raise RevalidationUnavailable from error
    if row is None or not positive(row[0]):
        raise ValueError("A native rerun has no signed repository")
    return row[0]


def by_id(repository_id, path=""):
    """Every call made once the signed repository ID is known addresses the repository by that ID, so a
    rename or a same-named replacement cannot redirect it."""
    if not positive(repository_id):
        raise ValueError("A native rerun needs its signed repository ID")
    return f"https://api.github.com/repositories/{repository_id}{path}"


def instance_held(state):
    """Whether this state's poller instance lock is held, by the poller or the review child it started.
    Every check this instance publishes happens under it, one review at a time."""
    try:
        fd = os.open(state / ".poller.lock", os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def pull_binding(project, number, repository_id):
    """The base repository ID and head of one pull request, from a single read of it by repository ID."""
    token = reviewer_token("github", project.slug, project.checkout)
    response = httpx.get(by_id(repository_id, f"/pulls/{number}"),
                         headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
                         follow_redirects=False, timeout=10)
    response.raise_for_status()
    pull = response.json()
    base = pull["base"]["repo"]
    # The ID alone survives a rename: the name-addressed reads of the review must still reach this repository.
    named = isinstance(base.get("full_name"), str) and base["full_name"].casefold() == project.slug.casefold()
    return (base["id"] if named else None), pull["head"]["sha"]


def failure_check(project, number, head):
    """A failed check on the signed head, so the pull request shows that the rerun did not complete."""
    return {"name": CHECK_NAME, "head_sha": head, "status": "completed", "conclusion": "failure",
            "details_url": project.change_url(number),
            "output": {"title": "Rerun did not complete",
                       "summary": f"The requested rerun of the review of {head} did not complete. "
                                  "Comment /review on the pull request to request a fresh review."}}


def check_runs(project, head, repository_id):
    """Every run of this reviewer's check on the head, as (id, conclusion). All of them, not only the
    newest: a passing check created just before ours would otherwise be hidden behind it."""
    token = reviewer_token("github", project.slug, project.checkout)
    response = httpx.get(by_id(repository_id, f"/commits/{head}/check-runs"),
                         params={"check_name": CHECK_NAME, "filter": "all", "per_page": 100},
                         headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
                         follow_redirects=False, timeout=10)
    response.raise_for_status()
    return [(run["id"], run.get("conclusion")) for run in response.json()["check_runs"] if positive(run.get("id"))]


def latest_check_id(project, head, repository_id):
    """The newest check run of this reviewer's check on the head, or None when there is none."""
    ids = [check for check, _ in check_runs(project, head, repository_id)]
    return max(ids) if ids else None


def superseded_check(head):
    return {"conclusion": "neutral",
            "output": {"title": "Rerun superseded",
                       "summary": f"The requested rerun of the review of {head} did not complete, and was "
                                  "superseded by a later review of this head."}}


def update_check(project, check, body, repository_id):
    token = reviewer_token("github", project.slug, project.checkout)
    response = httpx.patch(by_id(repository_id, f"/check-runs/{check}"), json=body,
                           headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
                           follow_redirects=False, timeout=10)
    response.raise_for_status()


def post_check(project, number, head, body, repository_id):
    token = reviewer_token("github", project.slug, project.checkout)
    response = httpx.post(by_id(repository_id, "/check-runs"), json=body,
                          headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
                          follow_redirects=False, timeout=10)
    response.raise_for_status()
    try:
        created = response.json().get("id")
    except (ValueError, AttributeError):
        return None
    return created if positive(created) else None


def notify_failure(database, project, job):
    """Post the failed check, but only to the repository the delivery was signed for. Never raises."""
    _, number, comment = job
    try:
        if project is None or project.provider != "github":
            return False
        if not instance_held(database.parent):
            # Outside the instance lock a /review could publish between the read below and the post.
            log.warning("Native check rerun %d for %s #%d failed outside the instance lock; no failed check "
                        "was posted", -comment, project.key, number)
            return False
        expected = signed_repository(database, job)
        # The ID must still name the configured repository: a renamed repository is not the one configured.
        if current_repository_id(project, expected) != expected:
            log.warning("Native check rerun %d for %s #%d failed; its repository could not be confirmed, so no "
                        "failed check was posted", -comment, project.key, number)
            return False
        head = signed_head(database, job)
        latest = latest_check_id(project, head, expected)
        if latest is not None and latest > -comment:
            # A newer review of this head, such as a /review, already set the check. Leave it.
            log.warning("Native check rerun %d for %s #%d failed after a newer check of its head; none was posted",
                        -comment, project.key, number)
            return False
        ours = post_check(project, number, head, failure_check(project, number, head), expected)
        reconcile(project, head, expected, ours, max(latest or 0, -comment), job)
        return True
    except Exception:  # A notice is best effort: it must never end the child's report or the poller's cycle.
        log.warning("Native check rerun %d for %s #%d failed and its failed check could not be posted",
                    -comment, project.key, number)
        return False


def reconcile(project, head, repository_id, ours, seen, job):
    """A backstop for reviews outside this instance's lock, such as an operator's direct --post run: if any
    other check of this head was created after the lookup, passing, with findings or still running, it is
    a real review of the head, and ours yields to it as neutral."""
    _, number, comment = job
    if ours is None:
        return
    try:
        if any(check > seen and check != ours for check, _ in check_runs(project, head, repository_id)):
            update_check(project, ours, superseded_check(head), repository_id)
    except Exception:  # Best effort, like the notice it corrects.
        log.warning("Native check rerun %d for %s #%d: its failed check could not be reconciled with later "
                    "checks of its head", -comment, project.key, number)


def still_authorized(database, project, job):
    if project.provider != "github" or project.requester_policy != ALLOWLIST:
        return False  # Only the numeric requester list authorizes a native rerun.
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT actor,app,installation,repository FROM native_reruns WHERE project=? AND number=? AND comment=?",
                             job).fetchone()
    except sqlite3.Error as error:
        # A busy queue (the webhook adapter may hold its write lock) is not a denial.
        raise RevalidationUnavailable from error
    try:
        return (row is not None and row[0] in project.requesters and row[1:3] == configured_scope()
                and row[3] == current_repository_id(project, row[3]))
    except (KeyError, ValueError):
        return False


def current_repository_id(project, repository_id):
    """The signed repository ID when, read by that ID, the repository still has the configured name.
    A renamed repository, or a same-named replacement, gives None."""
    if project.url.casefold() != ("https://github.com/" + project.slug).casefold():
        return None
    try:
        token = reviewer_token("github", project.slug, project.checkout)
        response = httpx.get(by_id(repository_id),
                             headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
                             follow_redirects=False, timeout=5)
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError as error:
            # Not GitHub's answer, for example a proxy's error page.
            raise RevalidationUnavailable from error
        key, name = body["id"], body["full_name"]
        return key if key == repository_id and isinstance(name, str) and name.casefold() == project.slug.casefold() \
            else None
    except httpx.HTTPStatusError as error:
        response = error.response
        if (response.status_code == 429 or response.status_code >= 500
                or (response.status_code == 403 and secondary_limit(response))):
            raise RevalidationUnavailable from error
        return None
    except (ReviewError, httpx.RequestError, OSError) as error:
        raise RevalidationUnavailable from error
    except (ValueError, KeyError, TypeError):
        return None


def secondary_limit(response):
    """GitHub's rate limits answer 403, sometimes without Retry-After, naming the limit in the body."""
    if "Retry-After" in response.headers or response.headers.get("X-RateLimit-Remaining") == "0":
        return True
    try:
        message = response.json().get("message", "")
    except (ValueError, AttributeError):
        return False
    return isinstance(message, str) and "rate limit" in message.casefold()


def configured_scope():
    return int(os.environ[APP_ID]), int(os.environ[INSTALL_ID])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signature", required=True, help="GitHub's X-Hub-Signature-256 header")
    parser.add_argument("--event", required=True, choices=("check_run",), help="GitHub's X-GitHub-Event header")
    parser.add_argument("--secret-file", required=True, type=Path, help="File with this App's webhook secret")
    parser.add_argument("--state-dir", type=Path, default=state_dir())
    args = parser.parse_args(argv)
    try:
        with args.secret_file.open("rb") as secret_file:
            secret = secret_file.read(4097).rstrip(b"\r\n")
        if len(secret) > 4096:
            raise ValueError("GitHub webhook secret is too large")
        payload = authenticate(sys.stdin.buffer.read(MAX_DELIVERY_BYTES + 1), args.signature, secret)
        apply_saved_setup(args.state_dir, sync_only=True)
        projects = load_config(args.state_dir)
        item = request(payload, projects, *configured_scope())
        print(enqueue(args.state_dir, item))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, sqlite3.Error):
        parser.exit(2, "GitHub rerun could not be authenticated, associated with a review, or queued.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
