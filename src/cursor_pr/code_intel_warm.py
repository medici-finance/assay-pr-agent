"""Ask the code-intel service to index synced heads ahead of review (warming).

Off unless REVIEW_CODE_INTEL_URL (the service's base URL) and REVIEW_CODE_INTEL_TOKEN (the path of
a projected token for the service's audience) are both set. A warm request asks the service to
queue the head behind every review-time request, in at most half its queue, and never to retry a
head that failed: warming cannot take the room a review needs. Nothing here raises: a refused,
failed or unreachable request is logged and dropped, never retried, and the next sync or the
nightly run asks again.
"""
import argparse
import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
from urllib.parse import urlsplit

import httpx

from . import failures
from .source import ReviewError, git

log = logging.getLogger(__name__)
URL = "REVIEW_CODE_INTEL_URL"
TOKEN = "REVIEW_CODE_INTEL_TOKEN"
# Each phase of one request (connect, send, read) has this long: warming never waits on a slow service.
SECONDS = 5
# Heads waiting to be asked for; more are dropped, not queued without bound.
WAITING = 16
# A refusal or an outage repeats every sync: it is said once per repository and cause, and again
# when the cause changes, it lasts, or the repository was accepted in between.
SAID = failures.Throttle()


def settings():
    """(base URL, token path) when warming is configured, else None."""
    url, token = os.environ.get(URL, "").strip(), os.environ.get(TOKEN, "").strip()
    if not url or not token:
        return None
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and parts.netloc and not parts.query and not parts.fragment
        parts.port  # an out-of-range or non-numeric port raises here
    except ValueError:
        valid = False
    if not valid:
        log.warning("Code-intel warming is off: %s must be an http(s) base URL", URL)
        return None
    return url.rstrip("/"), Path(token)


def repo_name(project):
    """The repository's name as code-intel's repos.json lists it: host and path, as in github.com/o/r,
    the path the checkout is synced under."""
    parts = urlsplit(project.url)
    return f"{parts.netloc.rsplit('@', 1)[-1]}/{parts.path.strip('/')}"


def head(checkout):
    """The synced checkout's HEAD commit, or None when it cannot be read."""
    try:
        sha = git(checkout, "--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    except (OSError, ReviewError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    return sha if len(sha) in (40, 64) and all(c in "0123456789abcdef" for c in sha) else None


def request(config, project, sha):
    """Ask for one head, warm. The service's state for it, or None when it was not asked or refused."""
    url, token_path = config
    name = repo_name(project)
    try:
        token = token_path.read_text().strip()
        # No proxy from the environment: the service is in the cluster, and the token goes to it alone.
        response = httpx.post(url + "/v1/index", json={"repo": name, "sha": sha, "warm": True},
                              headers={"Authorization": "Bearer " + token}, timeout=SECONDS,
                              follow_redirects=False, trust_env=False)
    except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL) as err:
        if SAID(name, type(err).__name__):
            log.warning("Code-intel warming skipped %s: %s", name, type(err).__name__)
        return None
    if response.status_code not in (200, 202):
        # 429: the warm half of the queue is full, or the index volume is short of room; 404: the
        # service does not list the repository. The next sync or the nightly run asks again.
        if SAID(name, f"HTTP {response.status_code}"):
            log.warning("Code-intel warming refused for %s: HTTP %s", name, response.status_code)
        return None
    try:
        state = response.json().get("state")
    except (ValueError, AttributeError):
        return None
    if isinstance(state, str):
        SAID.recovered(name)
        return state
    return None


class Warmer:
    """Asks for synced heads from a thread of its own, so a slow service never holds the sync loop."""

    def __init__(self, config):
        self.config = config
        self.waiting = queue.Queue(maxsize=WAITING)
        self.lock = threading.Lock()
        self.asked = {}  # project key: the head the service last accepted
        self.pending = set()  # (project key, head) handed over and not yet answered
        self.thread = threading.Thread(target=self.run, name="code-intel-warm", daemon=True)
        self.thread.start()

    def submit(self, project, sha):
        """Hand over a head unless the service accepted it already or it waits: one the service
        refused, or that could not be asked, is handed over again on the next sync."""
        with self.lock:
            if sha is None or self.asked.get(project.key) == sha or (project.key, sha) in self.pending:
                return
            try:
                self.waiting.put_nowait((project, sha))
            except queue.Full:
                return  # dropped, and handed over again on the next sync
            self.pending.add((project.key, sha))

    def run(self):
        while True:
            project, sha = self.waiting.get()
            state = None
            try:
                state = request(self.config, project, sha)
            except Exception as err:  # noqa: BLE001  Warming must never stop the sync service.
                log.warning("Code-intel warming failed for %s: %s", repo_name(project), type(err).__name__)
            with self.lock:
                self.pending.discard((project.key, sha))
                if state is not None:
                    self.asked[project.key] = sha


def warmer():
    """A started Warmer when warming is configured, else None."""
    config = settings()
    return Warmer(config) if config else None


def main(argv=None):
    """Nightly: ask once, warm, for each managed project's synced head."""
    cli = argparse.ArgumentParser(description=main.__doc__)
    cli.add_argument("--projects", type=Path, required=True, help="the reviewer's projects.json")
    options = cli.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config = settings()
    if config is None:
        print(f"code-intel warming is off: set {URL} and {TOKEN}", file=sys.stderr)
        return 2
    from .config import parse_projects
    try:
        rows = json.loads(options.projects.read_text())["projects"]
        managed = [row for row in rows if isinstance(row, dict) and row.get("managed") is True]
        projects = parse_projects(managed).values() if managed else []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        print(f"projects unreadable: {type(err).__name__}", file=sys.stderr)
        return 2
    for project in projects:
        sha = head(project.checkout)
        if sha is None:
            print(f"{repo_name(project)}: no synced head")
            continue
        print(f"{repo_name(project)}: {sha} {request(config, project, sha) or 'not asked'}")
    return 0
