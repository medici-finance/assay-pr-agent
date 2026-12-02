"""Refresh only service-managed checkouts with upstream Kubernetes git-sync."""
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from . import code_intel_warm, failures
from .manager import ConfigurationWatch
from .gitlab_tls import local_url
from .config import MAX_INTERVAL_SECONDS, load_config
from .credentials import forge_credentials
from .setup import apply_saved_setup, saved_integer, state_dir
from .source import complete_history, git, reviewer_token_file, ReviewError

log = logging.getLogger(__name__)
SYNC = failures.Throttle()
# History fetched with a change head, so its merge base with the synced branch can be found.
CHANGE_DEPTH = 50


def sync_ref(provider, url, root, ref, depth, password, cwd):
    root.mkdir(parents=True, exist_ok=True)
    username = "x-access-token" if provider == "github" else "oauth2"
    # A new token lookup each cycle keeps installation tokens fresh. Only its path goes to git-sync.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY") if k in os.environ}
    if provider == "gitlab" and "REVIEW_GITLAB_LOCAL_CA" in os.environ:
        url = local_url(url)
        env.update(GIT_SSL_CAINFO=os.environ["REVIEW_GITLAB_LOCAL_CA"], NO_PROXY="127.0.0.1")
    cmd = ["git-sync", "--one-time", "--repo", url + ".git", "--root", str(root),
           "--ref", ref, "--link", "current", "--depth", str(depth), "--submodules", "off",
           "--stale-worktree-timeout", "1h", "--sync-timeout", "10m",
           "--username", username, "--password-file", str(password)]
    subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=630, check=True)


def sync_project(project, state):
    if project.managed:
        password = reviewer_token_file(project.provider, project.slug, state)
        sync_ref(project.provider, project.url, project.checkout.parent, "HEAD", 0, password, state)


@contextmanager
def scan_checkout(root, project, number, head, *, full_history=False):
    """Obtain missing PR/MR source for immutable blob scans without writing the shared volume."""
    if project is None or not project.managed:
        yield root
        return
    try:
        git(root, "--no-replace-objects", "cat-file", "-e", head + "^{commit}")
    except (OSError, ReviewError, subprocess.SubprocessError):
        pass
    else:
        if not full_history or complete_history(root, time.monotonic() + 5):
            yield root
            return
    namespace = "pull" if project.provider == "github" else "merge-requests"
    with tempfile.TemporaryDirectory(prefix="review-change-") as tmp:
        directory = Path(tmp)
        candidate = directory / "current"
        try:
            password = reviewer_token_file(project.provider, project.slug, root)
            sync_ref(project.provider, project.url, directory, f"refs/{namespace}/{number}/head",
                     0 if full_history else CHANGE_DEPTH, password, root)
            if (git(candidate, "--no-replace-objects", "rev-parse", "HEAD^{commit}").decode().strip() == head
                    and (not full_history or complete_history(candidate, time.monotonic() + 5))):
                root = candidate
        except (OSError, subprocess.SubprocessError, ReviewError):
            log.warning("Change checkout unavailable for %s #%s", project.key, number)
        yield root


def on_branch_history(repo, commit):
    try:
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", commit, "HEAD")
    except (OSError, ReviewError, subprocess.SubprocessError):
        return False
    return True


@contextmanager
def target_checkout(root, checkout, project, target_ref, target_sha):
    """Use local target history or fetch the authorized ref without writing the shared checkout."""
    for repo in dict.fromkeys((checkout, root)):
        if not complete_history(repo, time.monotonic() + 5):
            continue
        try:
            resolved = git(repo, "--no-replace-objects", "rev-parse", "--verify", "--end-of-options",
                           target_sha + "^{commit}").decode().strip()
        except (OSError, ReviewError, subprocess.SubprocessError):
            continue
        if resolved == target_sha:
            yield repo
            return
    if not project.managed:
        raise ReviewError("Automatic review target commit or full history is missing from the local checkout")
    ref = "refs/heads/" + target_ref
    git(root, "check-ref-format", ref)
    with tempfile.TemporaryDirectory(prefix="review-target-") as tmp:
        directory = Path(tmp)
        candidate = directory / "current"
        password = reviewer_token_file(project.provider, project.slug, root)
        try:
            sync_ref(project.provider, project.url, directory, ref, 0, password, root)
            checked = git(candidate, "--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        except (OSError, subprocess.SubprocessError, ReviewError) as err:
            raise ReviewError("Automatic review target could not be fetched") from err
        # GitHub's recorded base can trail the branch tip: the target must be on the fetched branch's history.
        if checked != target_sha and not on_branch_history(candidate, target_sha):
            raise ReviewError("Automatic review target moved during fetch")
        if not complete_history(candidate, time.monotonic() + 5):
            raise ReviewError("Automatic review fetched target has incomplete history")
        yield candidate


def main():
    state = state_dir().resolve()
    marker = Path("/tmp/sync-ready")
    marker.unlink(missing_ok=True)
    # The watch starts before any setting is read, so a save made meanwhile is either read or seen as a change.
    watch = ConfigurationWatch(state)
    try:
        seconds = saved_integer(state, "REVIEW_SYNC_SECONDS", 120, MAX_INTERVAL_SECONDS)
    except ValueError as err:
        print(f"Sync configuration: {err}", file=sys.stderr)
        return 2
    apply_saved_setup(state, sync_only=True)
    try:
        projects = load_config(state)
    except ValueError as err:
        print(f"Sync configuration: {err}", file=sys.stderr)
        return 2
    # Off unless configured: each synced head is then handed to code-intel to index ahead of review.
    warmer = code_intel_warm.warmer()
    with forge_credentials(projects):
        while not watch.changed():
            for project in projects.values():
                try:
                    sync_project(project, state)
                    SYNC.recovered(project.key)
                    if warmer is not None and project.managed:
                        warmer.submit(project, code_intel_warm.head(project.checkout))
                except (OSError, subprocess.SubprocessError, ReviewError) as err:
                    # The detail names the cause: a ReviewError carries the forge helper's reason. An outage
                    # fails every cycle, so it is said once, and again when its cause changes or it lasts.
                    category, detail = failures.classify(err)
                    # An unnamed failure is logged every time, as before: its cause may change from one to the next.
                    # Each failure is noted, so that the same cause after another one is said again.
                    if SYNC(project.key, category) or category == failures.INTERNAL:
                        log.warning("Repository sync failed for %s: %s (%s); retrying", project.key, category, detail)
            if all(p.checkout.is_dir() for p in projects.values()):
                marker.touch(mode=0o600)
            watch.wait(seconds)
