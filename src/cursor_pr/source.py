"""Read a forge snapshot with Assay, or compare two immutable local Git revisions."""
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
from urllib.parse import quote
import re
import selectors
import subprocess
import time

import httpx
from unidiff import PatchSet

from .credentials import SECRET_INPUTS, durable_private_file, private_file, validate_token
from .gitlab_tls import client_options, local_url
from .providers import KEYS
from . import trusted

log = logging.getLogger(__name__)

class ReviewError(Exception):
    pass


class AutomaticIneligible(ReviewError):
    """The forge's answer shows the change is not eligible for automatic review: not a failed read."""


class ForgeCommentError(ReviewError):
    """The forge comment operation failed before confirming publication."""


AUTOMATIC_GIT_READ_BYTES = 1024 * 1024
AUTOMATIC_GIT_TOTAL_BYTES = 8 * AUTOMATIC_GIT_READ_BYTES
# Git's own binary test reads this many leading bytes of a blob.
BINARY_PROBE_BYTES = 8000


def child_env(env=None):
    """Environment for git, the forge helper and scanners: never the model provider's key."""
    return {k: v for k, v in (os.environ if env is None else env).items()
            if k not in KEYS.values() and k not in SECRET_INPUTS and not k.startswith("REVIEW_FORGE_")}


# Credential shapes that must never reach a log even if a tool were to print one.
SECRET_SHAPES = tuple(map(re.compile, (
    r"\bgh[pousr]_[A-Za-z0-9]{16,}\b", r"\bgithub_pat_[A-Za-z0-9_]{16,}\b", r"\bglpat-[A-Za-z0-9_-]{16,}\b",
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")))
OPAQUE = re.compile(r"PRIVATE KEY-----|^[A-Za-z0-9+/=]{40,}$")  # a PEM header or body line


def failure_reason(result, limit=800):
    """Keep a bounded, redacted diagnostic from stderr. Stdout may hold credentials."""
    kept = []
    for line in result.stderr.decode("utf8", "replace").splitlines():
        line = line.strip()
        if not line or OPAQUE.search(line):
            continue
        for shape in SECRET_SHAPES:
            line = shape.sub("<redacted>", line)
        kept.append(line[:400])
        if len(kept) == 4:
            break
    return " | ".join(kept)[:limit]


def run(args, *, cwd=None, timeout=45, data=None, env=None):
    result = subprocess.run(args, input=data, capture_output=True, cwd=cwd, env=child_env(env), timeout=timeout)
    if result.returncode:
        reason = failure_reason(result)
        raise ReviewError(f"{Path(args[0]).name} {args[1]} exited {result.returncode}" + (f": {reason}" if reason else ""))
    return result.stdout


def lock_token_file(lock, deadline):
    if deadline is None:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(min(0.025, remaining))
    raise TimeoutError("Reviewer credential lock timed out")


def reviewer_token_file(provider, slug, checkout, *, deadline=None):
    directory = os.getenv("REVIEW_FORGE_DIR")
    if not directory:
        raise ReviewError("Configure reviewer credentials before using the forge")
    runtime = Path(directory)
    if provider == "gitlab":
        return runtime / "gitlab.token"
    if provider != "github":
        raise ReviewError("Unknown forge for reviewer credential")
    key = hashlib.sha256(slug.encode()).hexdigest()
    path = runtime / (key + ".token")
    expiry = runtime / (key + ".expires")
    with (runtime / (key + ".lock")).open("a") as lock:
        lock_token_file(lock, deadline)
        if path.exists() and expiry.exists():
            until = datetime.fromisoformat(expiry.read_text().strip())
            if until > datetime.now(timezone.utc) + timedelta(minutes=5):
                return path
        request = dict(AppID=os.environ["REVIEW_FORGE_APP_ID"],
                       InstallationID=os.environ["REVIEW_FORGE_INSTALL_ID"],
                       Repository=slug.split("/", 1)[1],
                       PrivateKey=(runtime / "github.pem").read_text())
        remaining = 45 if deadline is None else min(45, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("Reviewer credential exchange timed out")
        minted = json.loads(run(["pr-agent-forge", "mint"], data=json.dumps(request).encode(), timeout=remaining))
        private_file(path, validate_token(minted["token"]))
        private_file(expiry, minted["expires_at"])
    return path


def reviewer_token(provider, slug, checkout, *, deadline=None):
    if deadline is None:
        path = reviewer_token_file(provider, slug, checkout)
    else:
        path = reviewer_token_file(provider, slug, checkout, deadline=deadline)
    return validate_token(path.read_text().strip())


def run_forge(verb, project, *, numbers=(), publication=None, review=None, receipts=None, audit_file=None,
              timeout=45, deadline=None):
    if project is None:
        raise ReviewError("Use a --change address from the configured review projects")
    if project.provider == "gitlab":
        base = project.url.removesuffix("/" + project.slug) + "/api/v4"
        if os.getenv("GITLAB_API_BASE", "").rstrip("/") != base:
            raise ReviewError("GITLAB_API_BASE must match the project's HTTPS instance /api/v4")
    options = {"deadline": deadline} if deadline is not None else {}
    token = reviewer_token(project.provider, project.slug, project.checkout, **options)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("Forge read timed out acquiring credentials")
    request = dict(Forge=project.provider, ProjectURL=project.url, Repository=project.slug,
                   Token=token, Numbers=numbers)
    env = os.environ.copy()
    if project.provider == "gitlab" and "REVIEW_GITLAB_LOCAL_CA" in env:
        request["GitLabCAFile"] = env["REVIEW_GITLAB_LOCAL_CA"]
        request["GitLabLoopback"] = env["REVIEW_GITLAB_LOCAL_ORIGIN"]
    if publication is not None:
        request["Publication"] = publication
    if review is not None:
        request["Review"], request["Receipts"], request["AuditFile"] = review, list(receipts or ()), str(audit_file)
    return json.loads(run(["pr-agent-forge", verb], data=json.dumps(request).encode(), env=env, timeout=timeout))


def withheld_identifiers(visibility=None):
    if visibility == "private":
        return []
    return [item.strip().lower() for item in os.getenv("REVIEW_WITHHELD_IDENTIFIERS", "").split(",") if item.strip()]


def publication(project, number, head, body, posted=False):
    return dict(
        Number=number, Head=head, Body=body, MaxVisibility=project.visibility, AlreadyPosted=posted,
        HumanLogins=[os.environ["REVIEW_FORGE_OPERATOR"]] if os.getenv("REVIEW_FORGE_OPERATOR") else [],
        PrivateRepositories=os.getenv("REVIEW_PRIVATE_REPOSITORIES", "").split(","),
        WithheldIdentifiers=withheld_identifiers())


def check_publication(project, number, head, body, timeout=45):
    run_forge("check-publication", project, publication=publication(project, number, head, body), timeout=timeout)


def replacement_receipt(state, request, head):
    key = hashlib.sha256(json.dumps([*request, head]).encode()).hexdigest()
    return state / "publications" / (key + ".replacement")


def receipt_state(path):
    try:
        content = path.read_text(encoding="utf-8").strip()
        if path.is_symlink():
            # The linked deduplication marker must confirm this specific request.
            record = json.loads(content)
            if isinstance(record, dict) and record.get("request") == path.stem:
                return record["state"]
            return None
        return content or None
    except (OSError, ValueError, KeyError):
        return None


def link_replacement_receipt(path, primary):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker_path = primary.resolve()
    target = Path(os.path.relpath(marker_path, path.parent.resolve()))
    try:
        path.symlink_to(target)
    except FileExistsError:
        if not path.is_symlink() or path.readlink() not in (target, marker_path):
            raise ReviewError("The replacement receipt already points to a different publication") from None
    # The queue and marker may live on different volumes. Persist the link and its directory
    # before the forge can acknowledge the post.
    for directory in (path.parent, path.parent.parent):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def posted_marker(path, fitted_key, marker_key):
    """Check the fitted key and identify markers that confirm their own path."""
    if not path.is_file():
        return False, False
    saved = path.read_text()
    if saved == "posted\n":
        return True, True
    if not saved.startswith("{"):
        return saved == fitted_key + "\n", saved == marker_key + "\n"
    try:
        record = json.loads(saved)
    except ValueError:
        return False, False
    if not isinstance(record.get("state"), str) or "request" not in record:
        return False, False
    # Older JSON receipts were stored at the exact fitted path and didn't record the key.
    return record.get("fitted_key", marker_key) == fitted_key, True


def publication_keys(project, number, head, body, dedupe_body=None, legacy_dedupe_body=None):
    """The deduplication keys of a comment: its fitted key first, then a legacy alias when there is one."""
    key_bodies = [body if dedupe_body is None else dedupe_body]
    if legacy_dedupe_body is not None:
        key_bodies.append(legacy_dedupe_body)
    return [hashlib.sha256(json.dumps([project.key, number, head, key_body]).encode()).hexdigest()
            for key_body in key_bodies]


def post_comment(project, number, head, body, state, *, dedupe_body=None, legacy_dedupe_body=None, recovery=None,
                 keep=None):
    """Publish `body` once per change and head.

    `keep` is a short record about this body (the findings it holds), written beside the receipt under the same
    lock before the forge call. The call returns the record that goes with the comment the change shows: `keep`
    when this call posts it, the one kept when it was posted earlier, "" when it was posted with none kept, and
    None when no `keep` was given."""
    if project is None:
        raise ReviewError("Use a --change address from the configured review projects")
    directory = state / "publications"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    keys = publication_keys(project, number, head, body, dedupe_body, legacy_dedupe_body)
    primary = directory / (keys[0] + ".posted")
    legacy = directory / (keys[1] + ".posted") if len(keys) == 2 and keys[0] != keys[1] else None
    with ExitStack() as locks:
        for key in sorted(set(keys)):
            lock = locks.enter_context((directory / (key + ".lock")).open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        fitted_posted, _ = posted_marker(primary, keys[0], keys[0])
        posted = fitted_posted
        legacy_owned = False
        if not posted and legacy is not None:
            posted, legacy_owned = posted_marker(legacy, keys[0], keys[1])
        kept, published = directory / (keys[0] + ".shown"), keep
        legacy_body = directory / (keys[0] + ".body")  # What the released build kept in place of a record.
        if keep is not None and posted:
            try:
                published = kept.read_text(encoding="utf-8")
            except OSError:
                try:  # Handed over once, so the caller can record what that summary shows.
                    published = json.dumps({"legacy_body": legacy_body.read_text(encoding="utf-8")})
                except OSError:
                    published = ""  # Posted, but with no record: not this call's.
        elif keep is not None:
            try:
                private_file(kept, keep)
            except OSError as err:  # A replay then posts every finding past the cap again: twice, never nowhere.
                log.warning("Could not keep the publication record (%s)", type(err).__name__)
                try:  # An earlier attempt's record would not describe this body.
                    kept.unlink(missing_ok=True)
                except OSError:
                    pass
            try:  # An earlier attempt's body would not describe this one either.
                legacy_body.unlink(missing_ok=True)
            except OSError:
                pass
        marker = None
        if recovery is not None and not posted:
            path, outcome = recovery
            marker = json.dumps({"request": path.stem if path is not None else None, "state": outcome,
                                 "fitted_key": keys[0]})
            if path is not None:
                # Link the queue to the exact deduplication marker before the only possible new post.
                try:
                    link_replacement_receipt(path, primary)
                except (OSError, RuntimeError) as err:
                    log.warning("Could not link the replacement receipt (%s)", type(err).__name__)

        try:
            run_forge("comment", project, publication=publication(project, number, head, body, posted))
        except (ReviewError, subprocess.TimeoutExpired, json.JSONDecodeError) as err:
            raise ForgeCommentError(str(err) or type(err).__name__) from err
        if marker is not None:
            try:
                # One atomic marker both confirms this request and deduplicates the exact summary.
                durable_private_file(primary, marker)
            except OSError:
                try:
                    private_file(primary, marker)
                except OSError as err:
                    log.warning("Could not record the confirmed replacement summary (%s)", type(err).__name__)
                    return published
        elif recovery is not None and recovery[0] is not None:
            # The forge only checked a previously posted summary. Keep that shared marker intact.
            path, outcome = recovery
            try:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                durable_private_file(path, outcome)
            except OSError as err:
                log.warning("Could not record the checked replacement summary (%s)", type(err).__name__)

        try:
            if not posted and marker is None:
                # Keep the sentinel for older single-key callers. Replacing an alias must
                # name the fitted key so the alias can't confirm a different rendering again.
                primary_value = "posted" if legacy is None and not primary.is_file() else keys[0]
                private_file(primary, primary_value)
            if legacy is not None and not legacy_owned and (not posted or (fitted_posted and not legacy.is_file())):
                # Older workers check for the file. New workers also verify which fitted body it records.
                private_file(legacy, keys[0])
        except OSError as err:
            log.warning("Summary is confirmed, but a deduplication marker could not be saved (%s)",
                        type(err).__name__)
        return published


def valid_sha(value):
    return isinstance(value, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value)


TITLE_LIMIT = 256
DESCRIPTION_LIMIT = 1500
DESCRIPTION_COMMITS = 32
TRUNCATED = " …[truncated]"


def bounded_text(value, limit):
    # The author's own text is optional context: absent or malformed means empty, and long means cut.
    if not isinstance(value, str) or not value.strip():
        return ""
    value = "".join(c for c in value if c.isprintable() or c in "\n\t").strip()
    return value if len(value) <= limit else value[:limit].rstrip() + TRUNCATED


def hunks(f):
    """Parsed hunks of one file's patch."""
    # Parse under a fixed synthetic name; the source envelope owns the actual filename.
    parsed = PatchSet("--- a/file\n+++ b/file\n" + f.patch.rstrip("\n") + "\n")
    if len(parsed) != 1 or not parsed[0]:
        raise ReviewError("Incomplete or unrecognized patch in " + f.path)
    return parsed[0]


def base_line(patch, line, *, nearest=False):
    """Find the corresponding base line, with an optional nearby anchor for insertions."""
    offset = 0
    for hunk in patch:
        start = hunk.target_start + (hunk.target_length == 0)
        end = start + hunk.target_length
        if line < start:
            break
        if line < end:
            previous = hunk.source_start
            removed_start = None
            inserted = 0
            for row in hunk:
                if row.target_line_no == line:
                    if row.source_line_no is not None or not nearest:
                        return row.source_line_no
                    if removed_start is not None:
                        # Pair a replacement line with its position in the removed block.
                        return min(removed_start + inserted, previous)
                    return max(1, previous)
                if row.is_removed:
                    previous = row.source_line_no
                    if removed_start is None:
                        removed_start = previous
                elif row.is_added:
                    inserted += 1
                elif row.is_context:
                    previous = row.source_line_no
                    removed_start = None
                    inserted = 0
            return None
        offset = hunk.source_start + hunk.source_length + (hunk.source_length == 0) - end
    return line + offset


@dataclass(frozen=True)
class File:
    path: str
    patch: str
    status: str
    absent: bool = False
    previous: str = ""
    known_no_text: bool = False

    @property
    def patch_unavailable(self):
        return self.absent and not self.known_no_text and self.status not in ("removed", "deleted", "D")


@dataclass(frozen=True)
class Change:
    head: str
    files: list[File]
    identity: str
    base: str = ""      # tip of the base as a commit, when the caller named one
    base_ref: str = ""  # base branch name reported by the forge
    title: str = ""
    description: str = ""
    description_truncated: bool = False
    patch_base: str = ""  # immutable preimage commit when the comparison supplies it


def eligible_automatic_context(project, number, context):
    """An automatic request requires known author, open state, readiness and same-repository IDs.

    The author must be one of the project's automatic contributors, which a configured trusted list
    narrows or, when the project lists none, supplies."""
    policy = project.auto_review
    author = context.get("authorId")
    source, target = context.get("sourceRepoId"), context.get("targetRepoId")
    head, base = context.get("headSha"), context.get("baseRef")
    return (policy.mode != "manual" and context.get("url") == project.change_url(number)
            and context.get("state") in ("open", "opened") and context.get("draft") is False
            and type(author) is int and author in trusted.automatic_contributors(project)
            and type(source) is int and type(target) is int and source == target and target > 0
            and isinstance(base, str) and base in policy.target_branches and valid_sha(head))


def open_change(address, expected_url, project, *, automatic=False):
    """The number of an open change of the configured project and the forge's first read of it, head included."""
    if not re.fullmatch(r"[\w.\-]+/[\w.\-]+#[1-9][0-9]*", address):
        raise ReviewError("Use an owner/repo#number address from the configured projects")
    repo, number = address.rsplit("#", 1)
    if project is None or repo != project.slug:
        raise ReviewError("Use a --change address from the configured review projects")
    numbers = [int(number)]
    verb = "automatic-review-context" if automatic else "change"
    first = run_forge(verb, project, numbers=numbers)
    if first.get("url") != (expected_url or project.change_url(number)) or first.get("state") not in ("open", "opened"):
        raise ReviewError("Forge resolved a different or closed change")
    if not valid_sha(first.get("headSha")):
        raise ReviewError("Forge did not identify the reviewed head")
    return numbers, first


def target_tip(project, branch):
    """The commit a GitLab target branch's head is at, or None when the branch read gives no commit.

    A merge request names its merge base but not its target's tip, which GitHub's base does.
    The read goes where the forge helper's do: the configured instance, or its validating loopback.
    """
    base = os.getenv("GITLAB_API_BASE", "").rstrip("/")
    if base != project.url.removesuffix("/" + project.slug) + "/api/v4":
        raise ReviewError("GITLAB_API_BASE must match the project's HTTPS instance /api/v4")
    url = f"{base}/projects/{quote(project.slug, safe='')}/repository/branches/{quote(branch, safe='')}"
    if "REVIEW_GITLAB_LOCAL_CA" in os.environ:
        url = local_url(url)
    token = reviewer_token(project.provider, project.slug, project.checkout)
    try:
        response = httpx.get(url, headers={"PRIVATE-TOKEN": token}, follow_redirects=False, timeout=10,
                             **client_options())
        response.raise_for_status()
        row = response.json()
        return row["commit"]["id"] if row.get("name") == branch else None
    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError):
        return None


def automatic_snapshot(address, expected_url, project, expected_head):
    numbers, context = open_change(address, expected_url, project, automatic=True)
    if context["headSha"] != expected_head or not eligible_automatic_context(project, numbers[0], context):
        raise AutomaticIneligible("Automatic review eligibility or source head changed")
    target = context.get("baseSha")
    if project.provider == "gitlab":
        target = target_tip(project, context["baseRef"])
        # The MR and its target branch require separate reads. Confirm the MR was still
        # eligible for that exact comparison after the branch lookup.
        _, current = open_change(address, expected_url, project, automatic=True)
        if (not eligible_automatic_context(project, numbers[0], current)
                or any(context.get(key) != current.get(key) for key in
                       ("headSha", "baseRef", "authorId", "sourceRepoId", "targetRepoId"))):
            raise AutomaticIneligible("Automatic review eligibility changed during the target lookup")
    if not valid_sha(target):
        raise ReviewError("Automatic review target has no immutable revision")
    return context, target


def forge_change(address, expected_url=None, *, project=None, with_description=False):
    numbers, first = open_change(address, expected_url, project)
    head = first["headSha"]
    base_ref = first.get("baseRef")
    # GitHub's base is the target tip, read with the change. A merge request names only its merge
    # base, so its target branch is read here before the files and again after the last read of the
    # change, and kept only when both reads give one commit, as the head is bracketed.
    branch_read = project.provider == "gitlab" and isinstance(base_ref, str) and bool(base_ref)
    tip = target_tip(project, base_ref) if branch_read else None
    result = run_forge("change-files", project, numbers=numbers)
    if result.get("headSha") != head:
        raise ReviewError("Forge files do not match the reviewed head")
    last = None
    if with_description:
        try:
            last = run_forge("change-with-description", project, numbers=numbers)
        except (OSError, ReviewError, ValueError, subprocess.TimeoutExpired):
            # A helper without optional metadata support can still confirm the change.
            pass
    if last is None:
        last = run_forge("change", project, numbers=numbers)
    if any(first.get(k) != last.get(k) for k in ("headSha", "baseRef", "changedFiles", "url", "state")):
        raise ReviewError("Change moved during the forge read")
    rows = result.get("files")
    count = result.get("changedFiles")
    if rows is None and count == 0:
        rows = []
    if (result.get("complete") is not True or not isinstance(rows, list)
            or len(rows) != count or count != first.get("changedFiles")):
        raise ReviewError("Forge file inventory incomplete")
    files = []
    for row in rows:
        if type(row.get("patchAbsent")) is not bool:
            raise ReviewError("Missing patch coverage")
        files.append(File(row["filename"], row.get("patch", ""), row.get("status", ""),
                          row["patchAbsent"], row.get("previousFilename", "")))
    # The description is context, not evidence, so it is read once and never bracketed like the head.
    title = bounded_text(last.get("title"), TITLE_LIMIT)
    description = bounded_text(last.get("body"), DESCRIPTION_LIMIT)
    truncated = last.get("descriptionTruncated") is True or any(text.endswith(TRUNCATED) for text in (title, description))
    # Evidence from the old side is usable only when both reads agree around the patch fetch.
    # A merge request reports its merge base as baseSha. Its base is the target tip read above, or
    # nothing when the branch was not read or moved: the merge base is not the target.
    if project.provider == "gitlab":
        base = tip if tip and tip == target_tip(project, base_ref) else None
    else:
        base = first.get("baseSha") if first.get("baseSha") == last.get("baseSha") else None
    patch_base = first.get("diffBaseSha") if first.get("diffBaseSha") == last.get("diffBaseSha") else None
    return Change(head, files, first.get("url") or address, base=base if valid_sha(base) else "",
                  base_ref=base_ref if isinstance(base_ref, str) else "", title=title, description=description,
                  description_truncated=truncated, patch_base=patch_base if valid_sha(patch_base) else "")


# Settings in the environment that change how Git reads a pathspec, the magic in it among them.
PATHSPEC_SETTINGS = {"GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"}


def git(root, *args, timeout=45, literal=True):
    if literal:
        return run(["git", "--literal-pathspecs", "-C", str(root), *args], timeout=timeout)
    # Pathspecs that carry their own magic, read as written whatever the environment says.
    env = {key: value for key, value in os.environ.items() if key not in PATHSPEC_SETTINGS}
    return run(["git", "-C", str(root), *args], timeout=timeout, env=env)


def commit(root, ref):
    return git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def coverage_git(root, *args, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReviewError("patch coverage time budget exhausted")
    return git(root, "--no-replace-objects", *args, timeout=remaining)


def git_metadata_path(root, path, deadline):
    value = coverage_git(root, "rev-parse", "--path-format=absolute", "--git-path", path, deadline=deadline)
    return Path(os.fsdecode(value.removesuffix(b"\n")))


def blob_entry(root, revision, path, deadline):
    """Read a blob's mode and object ID from an immutable tree."""
    try:
        entry = coverage_git(root, "ls-tree", "-z", "--full-tree", revision, "--", path,
                             deadline=deadline).partition(b"\t")[0]
    except (ReviewError, OSError, ValueError, subprocess.SubprocessError):
        return b""
    return entry if b" blob " in entry else b""


def blob_prefix(root, spec, limit, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    command = ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(root), "cat-file", "blob", spec]
    return command_prefix(command, limit, timeout=remaining)


def default_diff_applies(root, head, path, deadline):
    """A NUL prefix proves binary only when Git can confirm the default diff rule."""
    try:
        # Git loads local overrides even with --source.
        if git_metadata_path(root, "info/attributes", deadline).exists():
            return False
        attrs = [str(parent / ".gitattributes") for parent in PurePosixPath(path).parents]
        entries = coverage_git(root, "ls-tree", "-z", "--full-tree", head, "--", *attrs, deadline=deadline)
        for record in entries.split(b"\0")[:-1]:
            mode, kind, oid = record.partition(b"\t")[0].split()
            if kind == b"blob" and mode != b"120000":
                # check-attr can silently ignore an attribute blob it cannot read.
                content = blob_prefix(root, oid.decode(), 1_000_001, deadline)
                if content is None or len(content) > 1_000_000:
                    return False
        attributes = coverage_git(root, "check-attr", f"--source={head}", "-z", "--all", "--", path,
                                  deadline=deadline).split(b"\0")
    except (ReviewError, OSError, ValueError, subprocess.SubprocessError):
        return False
    return b"diff" not in attributes[1::3]


def without_text(root, head, file, *, base_root, base, deadline):
    """Prove that an absent forge patch has no changed head-side text."""
    if base and file.previous and file.status in ("renamed", "R"):
        old = blob_entry(base_root, base, file.previous, deadline)
        if not old and base_root != root:
            old = blob_entry(root, base, file.previous, deadline)
        if old and old == blob_entry(root, head, file.path, deadline):
            return True
    prefix = blob_prefix(root, f"{head}:{file.path}", 8000, deadline)
    return prefix is not None and (not prefix or b"\0" in prefix and default_diff_applies(root, head, file.path, deadline))


def complete_history(root, deadline):
    try:
        shallow = coverage_git(root, "rev-parse", "--is-shallow-repository", deadline=deadline)
        return shallow.strip() == b"false" and not git_metadata_path(root, "info/grafts", deadline).exists()
    except (ReviewError, OSError, ValueError, subprocess.SubprocessError):
        return False


def classify_absent(root, head, files, *, base_root, base, supplied_base=False):
    """Mark proven no-text files while keeping unverified patches unavailable."""
    deadline = time.monotonic() + 45
    if base and not supplied_base and any(f.patch_unavailable and f.previous for f in files):
        if not all(complete_history(repo, deadline) for repo in {root, base_root}):
            base = ""
    return [replace(f, known_no_text=True)
            if f.patch_unavailable and without_text(root, head, f, base_root=base_root, base=base, deadline=deadline)
            else f for f in files]


# Marks the name of a file whose path is not UTF-8. Git paths have no empty component, so no real
# path ends in "//", and the marked name cannot be mistaken for another file of the change.
UNNAMED_MARK = "//(not UTF-8)"


def unnamed_path(raw_path):
    """A printable name for a path that is not UTF-8, one to one with its bytes."""
    # Backslashes are escaped first, so a literal backslash cannot read as a byte escape.
    return raw_path.replace(b"\\", b"\\\\").decode("utf8", "backslashreplace") + UNNAMED_MARK


def read_local_patches(read_git, base, head, *, inspect_blob=None, pathspecs=None, force_text=False):
    from .vendor.patch import to_hunk_only_patch
    flags = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color"]
    if force_text:
        flags.extend(("--text", "--ignore-submodules=none", "--submodule=short"))
    names = read_git(*flags, "--name-status", "-z", base, head, "--").split(b"\0")
    changes, unnamed = [], []
    for status, raw_path in zip(names[0:-1:2], names[1::2], strict=True):
        try:
            changes.append((status.decode(), raw_path.decode("utf8")))
        except UnicodeDecodeError:
            # Git allows any bytes but NUL in a filename. One that is not UTF-8 cannot be named in the
            # review, so it is reported as a file without coverage and never read.
            unnamed.append((status.decode("ascii", "replace"), unnamed_path(raw_path)))
    binary = set()
    if inspect_blob is not None:
        for status, path in changes:
            # Both sides are inspected, so each blob's size limit applies before any patch read.
            sides = [inspect_blob(revision, path) for revision, present in ((base, status != "A"), (head, status != "D"))
                     if present]
            if any(sides):
                binary.add(path)
    files = []
    for status, path in changes:
        known_no_text = False
        if path in binary:
            # A binary file has no usable text coverage; its patch is not read.
            files.append(File(path, "", status, True, known_no_text=False))
            continue
        paths = pathspecs(path) if pathspecs is not None else (path,)
        raw = read_git(*flags, "--unified=3", base, head, "--", *paths)
        try:
            if force_text and b"\0" in raw:
                # A forced binary diff has no usable UTF-8 text coverage.
                patch = ""
            else:
                patch = to_hunk_only_patch(raw.decode("utf8"))
                known_no_text = not patch
        except UnicodeDecodeError:
            # A textual diff in another encoding is incomplete coverage.
            patch = ""
        files.append(File(path, patch, status, not bool(patch), known_no_text=known_no_text))
    files.extend(File(path, "", status, True) for status, path in unnamed)
    return files


def local_change(root, base, head):
    head = commit(root, head)
    tip = commit(root, base)
    base = git(root, "merge-base", tip, head).decode().strip()
    # The exact pathspecs keep each path literal themselves; --literal-pathspecs would turn off their magic.
    files = read_local_patches(lambda *args: git(root, *args, literal=False), base, head,
                               pathspecs=exact_file_pathspecs)
    return Change(head, files, str(root.resolve()), base=tip, description=local_description(root, base, head),
                  patch_base=base)


def exact_file_pathspecs(path):
    # Even a literal pathspec includes descendants when a file becomes a directory on one side.
    # Keep the included name literal and quote glob metacharacters in the exclusion.
    escaped = re.sub(r"([\\?*\[\]])", r"\\\1", path)
    return f":(top,literal){path}", f":(top,exclude,glob){escaped}/**"


def automatic_git_change(root, checkout, context, target, *, delta=None):
    # A mutable change-files endpoint can return an inventory for a brief same-head retarget.
    # Read the patch by object IDs from the confirmed target and source instead.
    deadline = time.monotonic() + 45
    if not all(complete_history(repo, deadline) for repo in {root, checkout}):
        raise ReviewError("Automatic review requires full local source and target history")
    env = dict(os.environ)
    if root != checkout:
        objects = coverage_git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects", deadline=deadline)
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.fsdecode(objects).rstrip("\n")

    remaining_bytes = AUTOMATIC_GIT_TOTAL_BYTES

    def read_git(*args, literal=False, prefix=None):
        nonlocal remaining_bytes
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReviewError("Automatic review patch read exceeded its time limit")
        limit = min(AUTOMATIC_GIT_READ_BYTES, remaining_bytes)
        wanted = limit + 1
        if prefix is not None:
            # Only the first bytes are wanted, and the rest is never read. A probe keeps no bytes,
            # only its answer, so it is bounded on its own and not charged to the patch total.
            limit = wanted = min(prefix, AUTOMATIC_GIT_READ_BYTES)
        options = ["--literal-pathspecs"] if literal else []
        output = command_prefix(
            ["git", *options, "-C", str(checkout), "--no-replace-objects", *args],
            wanted, env=child_env(env), timeout=remaining)
        if output is None:
            raise ReviewError("Automatic review patch read failed")
        if len(output) > limit:
            raise ReviewError("Automatic review patch read exceeded its byte limit")
        if prefix is None:
            remaining_bytes -= len(output)
        return output

    def inspect_blob(revision, path):
        # Git can allocate the original and new blobs before emitting any patch bytes.
        entry = read_git("ls-tree", "-l", "-z", "--full-tree", revision, "--", path, literal=True)
        fields = entry.partition(b"\t")[0].split()
        if len(fields) != 4 or fields[1] != b"blob":
            return False
        if int(fields[3]) > AUTOMATIC_GIT_READ_BYTES:
            raise ReviewError("Automatic review source blob exceeded its byte limit")
        # As Git decides: a NUL in the first 8000 bytes of either side makes the whole file binary,
        # whatever bytes the changed hunks happen to show.
        probe = min(BINARY_PROBE_BYTES, int(fields[3]))
        return probe > 0 and b"\0" in read_git("cat-file", "blob", fields[2].decode(), prefix=probe)

    head = context["headSha"]
    for revision in (target, head):
        resolved = read_git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
        if resolved != revision:
            raise ReviewError("Automatic review could not verify the source or target commit")
    bases = read_git("merge-base", "--all", target, head).decode().split()
    if len(bases) != 1 or not valid_sha(bases[0]):
        raise ReviewError("Automatic review could not establish a unique source/target merge base")
    base = bases[0]
    files = read_local_patches(read_git, base, head, inspect_blob=inspect_blob,
                              pathspecs=exact_file_pathspecs, force_text=True)
    if delta is not None:
        # After the patch, so its reads never take bytes the patch needs. Same bounded, verified objects.
        delta(read_git, base, head, target)
    return Change(head, files, context["url"], base=target, base_ref=context["baseRef"], patch_base=base,
                  title=bounded_text(context.get("title"), TITLE_LIMIT),
                  description=bounded_text(context.get("body"), DESCRIPTION_LIMIT),
                  description_truncated=context.get("descriptionTruncated") is True)


def command_prefix(args, limit, *, timeout=45, env=None):
    """Read a bounded prefix, requiring success if the command emits fewer bytes."""
    output = bytearray()
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as ready, \
             subprocess.Popen(args, env=child_env() if env is None else env, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            try:
                ready.register(process.stdout, selectors.EVENT_READ)
                while len(output) < limit:
                    remaining = max(0, deadline - time.monotonic())
                    if not ready.select(remaining):
                        return None
                    chunk = os.read(process.stdout.fileno(), limit - len(output))
                    if not chunk:
                        if process.wait(timeout=max(0, deadline - time.monotonic())):
                            return None
                        break
                    output.extend(chunk)
            finally:
                status = process.poll()
                if status is None:
                    process.kill()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return bytes(output) if status in (None, 0) else None


def local_description(root, base, head):
    """Collect bounded optional context from the most recent commits in chronological order."""
    byte_limit = 4 * DESCRIPTION_LIMIT
    args = ["git", "--literal-pathspecs", "-C", str(root), "log", "--no-show-signature", "--encoding=UTF-8",
            f"-{DESCRIPTION_COMMITS + 1}", "--format=%s%n%n%b%x00", base + ".." + head, "--"]
    output = command_prefix(args, byte_limit + 1)
    if output is None:
        return ""
    # Spend the budget newest-first, then display the retained messages in chronological order.
    clipped = len(output) > byte_limit
    messages = output[:byte_limit].decode("utf8", "replace").split("\0")
    if not clipped:
        messages.pop()  # Trailing separator after the last complete message.
    clipped = clipped or len(messages) > DESCRIPTION_COMMITS
    chosen, remaining = [], DESCRIPTION_LIMIT
    for message in messages[:DESCRIPTION_COMMITS]:
        if remaining <= 0:
            clipped = True
            break
        text = bounded_text(message, len(message))
        if not text:
            continue
        if len(text) > remaining:
            clipped = True
            text = text[:remaining].rstrip()
        chosen.append(text)
        remaining -= len(text) + 2
    description = "\n\n".join(reversed(chosen))
    return description + TRUNCATED if clipped else description


def ci_refs():
    import os
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_EVENT_NAME") == "pull_request":
        pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]
        base, head = pr["base"]["sha"], pr["head"]["sha"]
    elif os.getenv("CI_PIPELINE_SOURCE") == "merge_request_event":
        base = os.environ["CI_MERGE_REQUEST_DIFF_BASE_SHA"]
        head = os.getenv("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA")
        if not head and os.getenv("CI_MERGE_REQUEST_EVENT_TYPE", "detached") == "detached":
            head = os.getenv("CI_COMMIT_SHA")
    else:
        raise ReviewError("Expected a GitHub pull_request or GitLab merge_request_event")
    if not valid_sha(base) or not valid_sha(head):
        raise ReviewError("CI did not provide immutable base and source head SHAs")
    return base, head
