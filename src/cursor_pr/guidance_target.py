"""Whether a change targets its project's default branch, which alone may supply review guidance.

Anyone who can push a branch could write guidance on it and target a change there, so guidance is
read only for changes into the default branch. Every unknown answer withholds guidance.
"""
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import quote, urlsplit

import httpx

from . import review_rules
from .gitlab_tls import client_options
from .source import child_env, reviewer_token, valid_sha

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
    """The target and default branch names the CI system reports, each None when absent.

    The CI default branch is that of the project running the pipeline. In a pipeline across projects,
    such as one from a fork, it need not be the target project's, so no default is trusted there.
    """
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_EVENT_NAME") == "pull_request":
        try:
            pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]
            base, head = pr["base"], pr["head"]
            same = isinstance(base["repo"]["full_name"], str) and base["repo"]["full_name"] == (
                (head.get("repo") or {}).get("full_name"))
            return base.get("ref"), base["repo"].get("default_branch") if same else None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None, None
    if os.getenv("CI_PIPELINE_SOURCE") == "merge_request_event":
        projects = {os.getenv(name) for name in ("CI_PROJECT_ID", "CI_MERGE_REQUEST_PROJECT_ID",
                                                 "CI_MERGE_REQUEST_SOURCE_PROJECT_ID")}
        same = len(projects) == 1 and None not in projects and "" not in projects
        return os.getenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME"), os.getenv("CI_DEFAULT_BRANCH") if same else None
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


READ = object()


def withheld(args, change, root, default_branch=READ):
    """None when the change targets the default branch, otherwise why guidance is withheld.
    A caller that already read the forge's default branch passes it, so one value decides both."""
    if args.change:
        target = change.base_ref
        default = (forge_default_branch(getattr(args, "forge_project", None)) if default_branch is READ
                   else default_branch)
    elif getattr(args, "ci", False):
        target, default = ci_branches()
        tip = ci_target_tip(root, target) if target and target == default else None
        if target and default and target == default and change.base != tip:
            # GitLab compares against the merge base, which a merge's second parent can supply: it
            # must be on the target tip's first-parent history like a local base.
            if not tip:
                return UNKNOWN
            listed = on_history(root, change.base, tip)
            if listed is not True:
                return NOT_DEFAULT if listed is False else UNKNOWN
    else:
        # Locally the rules come from the base commit itself, so it must be on the first-parent history
        # origin/HEAD names: that commit or one before it, as after a fetch that moved origin ahead.
        default = local_default_commit(root)
        if not default or not change.base:
            return UNKNOWN
        listed = on_history(root, change.base, default)
        return None if listed else UNKNOWN if listed is None else NOT_DEFAULT
    if not default or not target:
        return UNKNOWN
    return None if target == default else NOT_DEFAULT


FIRST_PARENT_LIMIT = 20_000


def on_history(root, commit, tip):
    """Whether commit is tip or on its first-parent history; None when that cannot be told.

    A commit reached only through a merge's second parent was on another branch, not the default
    branch, even when the merge brought it in. A failed listing, or a commit older than the
    FIRST_PARENT_LIMIT commits listed, is unknown.
    """
    if not (valid_sha(commit) and valid_sha(tip)):
        return None  # Only commit IDs reach Git here, never an option or a ref name.
    try:
        listed = subprocess.run(["git", "--no-replace-objects", "-C", str(root), "rev-list", "--first-parent",
                                 f"--max-count={FIRST_PARENT_LIMIT + 1}", tip], env=child_env(),
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=READ_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    commits = listed.stdout.decode("ascii", "replace").split()
    if commit in commits[:FIRST_PARENT_LIMIT]:
        return True
    if len(commits) > FIRST_PARENT_LIMIT or shallow(root):
        return None  # The listing stopped before the whole history, so the commit may lie beyond it.
    return False


def shallow(root):
    """Whether the checkout's history is cut off. Any failure counts as cut off."""
    try:
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "--is-shallow-repository"], env=child_env(),
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=READ_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return True
    return result.returncode != 0 or result.stdout.strip() != b"false"


def ci_target_tip(root, target):
    """The target branch's tip commit, or None.

    GitHub and GitLab merged-results pipelines report the tip. A detached GitLab merge request
    pipeline does not, so the project's configured `origin` remote, which the runner cloned from
    that same project with the job's credential, is asked, and its tip fetched when it is missing.
    A remote that cannot be asked, or a tip that cannot be had locally, leaves the answer unknown.
    """
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_EVENT_NAME") == "pull_request":
        try:
            return json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]["base"]["sha"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
    if os.getenv("CI_PIPELINE_SOURCE") != "merge_request_event":
        return None
    if reported := os.getenv("CI_MERGE_REQUEST_TARGET_BRANCH_SHA"):
        return reported
    address = ci_project_origin(root)
    if not target or not branch_name_valid(root, target) or not address:
        return None
    ref = "refs/heads/" + target
    quiet = {"GIT_TERMINAL_PROMPT": "0"}
    # A redirect could hand the request to another repository behind the matching project URL.
    no_redirects = redirect_options(address)
    listed = git_output(root, *no_redirects, "ls-remote", "--", "origin", ref, env=quiet)
    for line in (listed or "").splitlines():
        commit, _, name = line.partition("\t")
        if name == ref and valid_sha(commit):
            # A shallow checkout cannot list the whole first-parent history anyway, so nothing is fetched.
            if not has_commit(root, commit) and not shallow(root):
                git_output(root, *no_redirects, "-c", "maintenance.auto=false", "-c", "gc.auto=0", "fetch", "-q",
                           "--no-tags",
                           "--no-write-fetch-head", "--recurse-submodules=no", "--no-prune", "--no-prune-tags", "--refmap=",
                           "origin", ref, env=quiet)
            # Once the remote has answered, its tip is the only authority: an older local ref could
            # still name a commit the branch was force-pushed away from.
            return commit if has_commit(root, commit) else None
    # The remote could not be asked, or has no such branch. A local remote-tracking ref is never used
    # in its place: it can still name a commit the default branch was force-pushed away from.
    return None


DEFAULT_PORTS = {"https": 443, "http": 80}


def project_address(url):
    """A repository URL as scheme, host, port and path, without credentials or `.git`, or None.

    Only a scheme's default port is dropped, and http stays distinct from https.
    """
    try:
        parts = urlsplit(url.strip())
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return None
    if parts.scheme not in ("https", "http", "file") or not parts.path.strip("/"):
        return None
    if port == DEFAULT_PORTS.get(parts.scheme):
        port = None
    return parts.scheme, host, port, parts.path.rstrip("/").removesuffix(".git")


def ci_project_origin(root):
    """The URL Git will contact for `origin` when it is the project this pipeline runs in, or None.

    A mirror or another project behind `origin` could otherwise supply a branch tip of its own.
    """
    # The URL Git will contact: the first one configured, after any insteadOf rewrite.
    url = (git_output(root, "remote", "get-url", "origin") or "").strip()
    origin = project_address(url) if url else None
    expected = {project_address(os.getenv(name, "")) for name in ("CI_PROJECT_URL", "CI_REPOSITORY_URL")}
    return url if origin is not None and origin in expected else None


def redirect_options(url):
    """Git options that stop HTTP redirects, generically and for the URL Git will contact.

    A setting scoped to that URL in the runner's Git config would outrank the generic key, so the key
    is also given for the URL as Git matches it: the same path, `.git` included, and the same user
    name, with and without it. The password is never passed on the command line.
    """
    parts = urlsplit(url)
    user, _, host = parts.netloc.rpartition("@")
    name = user.partition(":")[0]
    scopes = dict.fromkeys(f"{parts.scheme}://{prefix}{host}{parts.path}" for prefix in (f"{name}@" if name else "", ""))
    options = ["-c", "http.followRedirects=false"]
    for scope in scopes:
        options += ["-c", f"http.{scope}.followRedirects=false"]
    return tuple(options)


def has_commit(root, commit):
    """Whether the commit is here already. Asking never fetches it into a partial clone."""
    local = review_rules.LOCAL_ONLY if review_rules.lazy_fetch_option_supported() else ()
    return git_output(root, *local, "cat-file", "-e", commit + "^{commit}", env={"GIT_NO_LAZY_FETCH": "1"}) is not None


def branch_name_valid(root, name):
    if name.startswith("-") or "@{" in name:
        return False
    return git_output(root, "check-ref-format", "--branch", name) is not None


def git_output(root, *args, env=None):
    """A Git command's standard output, or None when it fails."""
    try:
        result = subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                                env=child_env(dict(os.environ, **(env or {}))), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=READ_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else None
