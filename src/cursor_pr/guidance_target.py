"""Whether a change targets its project's default branch, which alone may supply review guidance.

Anyone who can push a branch could write guidance on it and target a change there, so guidance is
read only for changes into the default branch. Every unknown answer withholds guidance.
"""
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import quote

import httpx

from .gitlab_tls import client_options
from .source import child_env, reviewer_token

NOT_DEFAULT = "not-default-branch"
UNKNOWN = "default-branch-unknown"
READ_SECONDS = 10


def forge_default_branch(project):
    """The default branch the forge reports for the project, or None."""
    try:
        if project.provider == "github" and project.url != "https://github.com/" + project.slug:
            return None  # The token is only ever sent to the API of the host it belongs to.
        token = reviewer_token(project.provider, project.slug, project.checkout)
        if project.provider == "github":
            url = "https://api.github.com/repos/" + quote(project.slug, safe="/")
            headers, options = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}, {}
        elif project.provider == "gitlab":
            base = os.environ.get("GITLAB_API_BASE", "").rstrip("/")
            if base != project.url.removesuffix("/" + project.slug) + "/api/v4":
                return None
            url = base + "/projects/" + quote(project.slug, safe="")
            headers, options = {"PRIVATE-TOKEN": token}, client_options()
        else:
            return None
        response = httpx.get(url, headers=headers, timeout=READ_SECONDS, follow_redirects=False, **options)
        response.raise_for_status()
        branch = response.json().get("default_branch")
    except Exception:  # noqa: BLE001 - any failure, the credential lookup included, means unknown.
        return None
    return branch if isinstance(branch, str) and branch else None


def ci_branches():
    """The target and default branch names the CI system reports, each None when absent."""
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_EVENT_NAME") == "pull_request":
        try:
            base = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]["base"]
            return base.get("ref"), base["repo"].get("default_branch")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None, None
    if os.getenv("CI_PIPELINE_SOURCE") == "merge_request_event":
        return os.getenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME"), os.getenv("CI_DEFAULT_BRANCH")
    return None, None


def local_default_commit(root):
    """The commit origin/HEAD points to in a local checkout, or None."""
    try:
        result = subprocess.run(["git", "--no-replace-objects", "-C", str(root), "rev-parse", "-q", "--verify",
                                 "refs/remotes/origin/HEAD^{commit}"], env=child_env(), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=READ_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    commit = result.stdout.decode("ascii", "replace").strip()
    return commit if result.returncode == 0 and commit else None


def withheld(args, change, root):
    """None when the change targets the default branch, otherwise why guidance is withheld."""
    if args.change:
        target, default = change.base_ref, forge_default_branch(getattr(args, "forge_project", None))
    elif getattr(args, "ci", False):
        target, default = ci_branches()
    else:
        # Locally the rules come from the base commit itself, so it must be on the history origin/HEAD
        # names: that commit or one before it, as after a fetch that moved origin ahead of local main.
        default = local_default_commit(root)
        if not default or not change.base:
            return UNKNOWN
        return None if on_history(root, change.base, default) else NOT_DEFAULT
    if not default or not target:
        return UNKNOWN
    return None if target == default else NOT_DEFAULT


def on_history(root, commit, tip):
    """Whether commit is tip or one of its ancestors. Any failure answers no."""
    try:
        return subprocess.run(["git", "--no-replace-objects", "-C", str(root), "merge-base", "--is-ancestor",
                               commit, tip], env=child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=READ_SECONDS).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
