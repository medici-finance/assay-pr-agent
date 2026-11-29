"""Read a forge snapshot with Assay, or compare two immutable local Git revisions."""
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from urllib.parse import quote
import re
import selectors
import subprocess
import time

import httpx
from unidiff import PatchSet

from .credentials import SECRET_INPUTS, private_file, validate_token
from .gitlab_tls import client_options
from .providers import KEYS

class ReviewError(Exception):
    pass


AUTOMATIC_GIT_READ_BYTES = 1024 * 1024
AUTOMATIC_GIT_TOTAL_BYTES = 8 * AUTOMATIC_GIT_READ_BYTES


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


def reviewer_token_file(provider, slug, checkout):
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
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists() and expiry.exists():
            until = datetime.fromisoformat(expiry.read_text().strip())
            if until > datetime.now(timezone.utc) + timedelta(minutes=5):
                return path
        request = dict(AppID=os.environ["REVIEW_FORGE_APP_ID"],
                       InstallationID=os.environ["REVIEW_FORGE_INSTALL_ID"],
                       Repository=slug.split("/", 1)[1],
                       PrivateKey=(runtime / "github.pem").read_text())
        minted = json.loads(run(["pr-agent-forge", "mint"], data=json.dumps(request).encode()))
        private_file(path, validate_token(minted["token"]))
        private_file(expiry, minted["expires_at"])
    return path


def reviewer_token(provider, slug, checkout):
    return validate_token(reviewer_token_file(provider, slug, checkout).read_text().strip())


def run_forge(verb, project, *, numbers=(), publication=None, review=None, receipts=None, audit_file=None, timeout=45):
    if project is None:
        raise ReviewError("Use a --change address from the configured review projects")
    if project.provider == "gitlab":
        base = project.url.removesuffix("/" + project.slug) + "/api/v4"
        if os.getenv("GITLAB_API_BASE", "").rstrip("/") != base:
            raise ReviewError("GITLAB_API_BASE must match the project's HTTPS instance /api/v4")
    request = dict(Forge=project.provider, ProjectURL=project.url, Repository=project.slug,
                   Token=reviewer_token(project.provider, project.slug, project.checkout), Numbers=numbers)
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


def check_publication(project, number, head, body):
    run_forge("check-publication", project, publication=publication(project, number, head, body))


def post_comment(project, number, head, body, state, *, dedupe_body=None, legacy_dedupe_body=None):
    if project is None:
        raise ReviewError("Use a --change address from the configured review projects")
    directory = state / "publications"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    key_bodies = [body if dedupe_body is None else dedupe_body]
    if legacy_dedupe_body is not None:
        key_bodies.append(legacy_dedupe_body)
    keys = [hashlib.sha256(json.dumps([project.key, number, head, key_body]).encode()).hexdigest()
            for key_body in key_bodies]
    primary = directory / (keys[0] + ".posted")
    legacy = directory / (keys[1] + ".posted") if len(keys) == 2 and keys[0] != keys[1] else None
    with ExitStack() as locks:
        for key in sorted(set(keys)):
            lock = locks.enter_context((directory / (key + ".lock")).open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        fitted_posted = primary.is_file()
        posted = fitted_posted
        if not posted and legacy is not None and legacy.is_file():
            posted = legacy.read_text() in ("posted\n", keys[0] + "\n")
        run_forge("comment", project, publication=publication(project, number, head, body, posted))
        if not posted:
            private_file(primary, "posted")
        if legacy is not None and (not posted or (fitted_posted and not legacy.is_file())):
            # Older workers check for the file. New workers also verify which fitted body it records.
            private_file(legacy, keys[0])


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
    """An automatic request requires known author, open state, readiness and same-repository IDs."""
    policy = project.auto_review
    author = context.get("authorId")
    source, target = context.get("sourceRepoId"), context.get("targetRepoId")
    head, base = context.get("headSha"), context.get("baseRef")
    return (policy.mode != "manual" and context.get("url") == project.change_url(number)
            and context.get("state") in ("open", "opened") and context.get("draft") is False
            and type(author) is int and author in policy.contributors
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


def automatic_snapshot(address, expected_url, project, expected_head):
    numbers, context = open_change(address, expected_url, project, automatic=True)
    if context["headSha"] != expected_head or not eligible_automatic_context(project, numbers[0], context):
        raise ReviewError("Automatic review eligibility or source head changed")
    target = context.get("baseSha")
    if project.provider == "gitlab":
        base = os.getenv("GITLAB_API_BASE", "").rstrip("/")
        if base != project.url.removesuffix("/" + project.slug) + "/api/v4":
            raise ReviewError("GITLAB_API_BASE must match the project's HTTPS instance /api/v4")
        branch = context["baseRef"]
        url = f"{base}/projects/{quote(project.slug, safe='')}/repository/branches/{quote(branch, safe='')}"
        token = reviewer_token(project.provider, project.slug, project.checkout)
        try:
            response = httpx.get(url, headers={"PRIVATE-TOKEN": token}, follow_redirects=False, timeout=10,
                                 **client_options())
            response.raise_for_status()
            row = response.json()
            target = row["commit"]["id"] if row.get("name") == branch else None
        except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError) as err:
            raise ReviewError("Could not read the automatic review target branch") from err
        # The MR and its target branch require separate reads. Confirm the MR was still
        # eligible for that exact comparison after the branch lookup.
        _, current = open_change(address, expected_url, project, automatic=True)
        if (not eligible_automatic_context(project, numbers[0], current)
                or any(context.get(key) != current.get(key) for key in
                       ("headSha", "baseRef", "authorId", "sourceRepoId", "targetRepoId"))):
            raise ReviewError("Automatic review eligibility changed during the target lookup")
    if not valid_sha(target):
        raise ReviewError("Automatic review target has no immutable revision")
    return context, target


def forge_change(address, expected_url=None, *, project=None, with_description=False):
    numbers, first = open_change(address, expected_url, project)
    head = first["headSha"]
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
    base_ref = first.get("baseRef")
    # The description is context, not evidence, so it is read once and never bracketed like the head.
    title = bounded_text(last.get("title"), TITLE_LIMIT)
    description = bounded_text(last.get("body"), DESCRIPTION_LIMIT)
    truncated = last.get("descriptionTruncated") is True or any(text.endswith(TRUNCATED) for text in (title, description))
    # Evidence from the old side is usable only when both reads agree around the patch fetch.
    base = first.get("baseSha") if first.get("baseSha") == last.get("baseSha") else None
    patch_base = first.get("diffBaseSha") if first.get("diffBaseSha") == last.get("diffBaseSha") else None
    return Change(head, files, first.get("url") or address, base=base if valid_sha(base) else "",
                  base_ref=base_ref if isinstance(base_ref, str) else "", title=title, description=description,
                  description_truncated=truncated, patch_base=patch_base if valid_sha(patch_base) else "")


def git(root, *args, timeout=45):
    return run(["git", "--literal-pathspecs", "-C", str(root), *args], timeout=timeout)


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


def read_local_patches(read_git, base, head, *, inspect_blob=None, pathspecs=None, force_text=False):
    from pr_agent.algo.git_patch_processing import to_hunk_only_patch
    flags = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color"]
    if force_text:
        flags.extend(("--text", "--ignore-submodules=none", "--submodule=short"))
    names = read_git(*flags, "--name-status", "-z", base, head, "--").decode().split("\0")
    changes = list(zip(names[0:-1:2], names[1::2], strict=True))
    if inspect_blob is not None:
        for status, path in changes:
            if status != "A":
                inspect_blob(base, path)
            if status != "D":
                inspect_blob(head, path)
    files = []
    for status, path in changes:
        paths = pathspecs(path) if pathspecs is not None else (path,)
        raw = read_git(*flags, "--unified=3", base, head, "--", *paths)
        known_no_text = False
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
    return files


def local_change(root, base, head):
    head = commit(root, head)
    tip = commit(root, base)
    base = git(root, "merge-base", tip, head).decode().strip()
    files = read_local_patches(lambda *args: git(root, *args), base, head)
    return Change(head, files, str(root.resolve()), base=tip, description=local_description(root, base, head),
                  patch_base=base)


def exact_file_pathspecs(path):
    # Even a literal pathspec includes descendants when a file becomes a directory on one side.
    # Keep the included name literal and quote glob metacharacters in the exclusion.
    escaped = re.sub(r"([\\?*\[\]])", r"\\\1", path)
    return f":(top,literal){path}", f":(top,exclude,glob){escaped}/**"


def automatic_git_change(root, checkout, context, target):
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

    def read_git(*args, literal=False):
        nonlocal remaining_bytes
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReviewError("Automatic review patch read exceeded its time limit")
        limit = min(AUTOMATIC_GIT_READ_BYTES, remaining_bytes)
        options = ["--literal-pathspecs"] if literal else []
        output = command_prefix(
            ["git", *options, "-C", str(checkout), "--no-replace-objects", *args],
            limit + 1, env=child_env(env), timeout=remaining)
        if output is None:
            raise ReviewError("Automatic review patch read failed")
        if len(output) > limit:
            raise ReviewError("Automatic review patch read exceeded its byte limit")
        remaining_bytes -= len(output)
        return output

    def inspect_blob(revision, path):
        # Git can allocate the original and new blobs before emitting any patch bytes.
        entry = read_git("ls-tree", "-l", "-z", "--full-tree", revision, "--", path, literal=True)
        fields = entry.partition(b"\t")[0].split()
        if len(fields) == 4 and fields[1] == b"blob" and int(fields[3]) > AUTOMATIC_GIT_READ_BYTES:
            raise ReviewError("Automatic review source blob exceeded its byte limit")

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
