"""Report whether issues look delivered, with the evidence on staleness, from forge reads and local Git only.

review-triage is advisory and read only: it makes no model call and no forge write, and never labels, closes or
assigns anything. Every forge read goes through the pr-agent-forge helper's read operations.
"""
import argparse
import datetime
import difflib
import json
import os
import re
import selectors
import subprocess
import sys
import time
from pathlib import Path

from . import source
from .config import load_config
from .credentials import forge_credentials
from .setup import apply_saved_setup, state_dir

# The helper operations this command may call. All of them only read.
READ_VERBS = ("issues", "issues-updated", "changes-updated")

# The per-run budget, stated in the README. The two listings are bounded by Assay's library (100 pages on GitHub,
# 25 on GitLab, 8 MiB of JSON) and say when they stop early. Single-issue reads, which GitLab needs to see the
# confidential flag, stop at MAX_ISSUE_READS. Git lookups for one cited commit, path or identifier stop at
# MAX_GIT_CHECKS, each up to three Git commands. The whole run stops at RUN_SECONDS, and a sweep then reports the
# issues it finished. A single call that passes its own time limit only leaves that check or issue unfinished.
MAX_ISSUE_READS = 200
MAX_GIT_CHECKS = 400
READ_BATCH = 5
RUN_SECONDS = 600
LISTING_SECONDS = 180
READ_SECONDS = 60
GIT_SECONDS = 60
COMMIT_SCAN = 10000
COMMIT_BODY = 64 << 10
# The end of a long commit body is kept too, since merge trailers and closing lines come last.
COMMIT_TAIL = 4 << 10
COMMIT_SUBJECT = 4 << 10
HELPER_TEXT = 64 << 10  # The helper's bound on each title and body it returns.
MAX_TOUCHED = 500000
# Each history scan reads at most this much of git log's output, as it streams, never all of it at once.
MAX_LOG_BYTES = 32 << 20
# The commit scan counts MAX_LOG_BYTES on each message as Git's %s and %b give it, padding removed, as base did. The
# raw bytes it reads (%B, padding included) are bounded separately, and generously.
RAW_LOG_FACTOR = 4
# One commit message as written, padding included: a longer one stops the commit scan, however Git's output arrives.
MAX_RECORD_BYTES = 32 << 20
BASE_PICKS = 8  # default-branch commits compared by patch for one change
PATCH_BYTES = 4 << 20  # Git's output for one patch comparison: a larger one leaves the change untied, and says so
MAX_PATCH_COMPARISONS = 40  # changes compared by patch in one run, within the Git check budget
# How far a squash commit's committer time may lie from the change's merge time: the forge writes both at the merge.
SQUASH_WINDOW = 600
SQUASH_SUFFIX = re.compile(r"\(#([1-9][0-9]{0,8})\)$")
MAX_REVERTED_MERGES = 20
MAX_REVERT_FOLLOW = 1000  # commits followed into one reverted merge
MAX_MENTIONS = 40
MAX_CITED = 20
MAX_NAMES = 40
MAX_COMMITS = 10
CANDIDATES = 8

NUMBER = r"([1-9][0-9]{0,8})(?![0-9])"
CLOSING = {
    "github": r"close[sd]?|fix(?:e[sd])?|resolve[sd]?",
    "gitlab": r"clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing)|implement(?:s|ed|ing)?",
}
REFERRING = r"addresses(?:[ \t]+part[ \t]+of)?|part[ \t]+of|refs?|relates[ \t]+to|related[ \t]+to"
# Each repetition is bounded and possessive, so a long run of path characters cannot make a match backtrack.
REF = r"(?:https://[^\s,;)>\]]{1,300}+|[\w./-]{0,120}+[#!][0-9]{1,9})"
# GitLab's closing pattern: an optional "issue" word, and items separated by commas, "and" or spaces alone.
GITLAB_REF = rf"(?:issues?[ \t]+)?{REF}"
REF_LIST = rf"({GITLAB_REF}(?:(?:[ \t]*,[ \t]*(?:and[ \t]+)?|[ \t]+and[ \t]+|[ \t]+){GITLAB_REF})*+)"
# A cited commit: a full ID standing alone, a shorter prefix where the text says it is a commit, or a link to one of
# the project's own commits. A prefix needs a hex letter: a run of digits alone is read as a number.
FULL_SHA = re.compile(r"(?<![\w#!.:/@-])([0-9a-f]{40})(?![\w-])")
SHORT_SHA = re.compile(r"(?i:\bcommits?\b|\bsha\b)[ \t:]*`?([0-9a-f]{7,40}(?:`?(?:[ \t]*,[ \t]*|[ \t]+and[ \t]+)`?"
                       r"[0-9a-f]{7,40}){0,19}+)(?![\w-])|`([0-9a-f]{7,40})`")
SPAN = re.compile(r"`([^`\n]{1,200})`")
PATH = re.compile(r"[\w.@+-]+(?:/[\w.@+-]+)*/?")
FILE_SUFFIX = re.compile(r"\.(?:py|go|md|js|mjs|ts|tsx|jsx|json|ya?ml|toml|sh|bash|txt|html|css|cfg|ini|lock|sql|rs|rb"
                         r"|java|c|h|mod|sum|patch|xml|csv)$")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[.-][A-Za-z_][A-Za-z0-9_]*)*")
STOP = frozenset("the and for with from into that this when not are was its add use".split())
RANK = {"mentions": 1, "refers": 2, "closes": 3}


class TriageError(Exception):
    pass


class DeadlineError(TriageError):
    """The run's time budget is spent."""


class CallTimeout(TriageError):
    """One forge or Git call passed its own time limit; the run's budget may still have time left."""


def clean(text, limit=200):
    """Forge text made safe for a terminal line: no control characters, bounded."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(text or ""))
    return text[:limit]


def state_of(row):
    state = str(row.get("state", "")).lower()
    return clean("open" if state == "opened" else state, 20)


def remaining(deadline, limit):
    if deadline is None:
        return limit
    left = deadline - time.monotonic()
    if left <= 1:  # Too little left to start a call that could finish.
        raise DeadlineError("the run's time budget is spent")
    return min(limit, left)


class Forge:
    """The forge reads review-triage makes, through the helper's read-only operations."""

    def __init__(self, project, deadline=None):
        self.project, self.deadline = project, deadline

    def call(self, verb, numbers, limit):
        if verb not in READ_VERBS:
            raise TriageError("review-triage only reads")
        try:
            return source.run_forge(verb, self.project, numbers=list(numbers), timeout=remaining(self.deadline, limit))
        except subprocess.TimeoutExpired:
            raise CallTimeout(f"the forge read {verb} timed out") from None

    def issues(self, numbers):
        return self.call("issues", numbers, READ_SECONDS)

    def issues_updated(self):
        return self.call("issues-updated", (), LISTING_SECONDS)

    def changes_updated(self):
        return self.call("changes-updated", (), LISTING_SECONDS)


def branch_name(name):
    """Whether a forge's base branch name is one Git accepts (git check-ref-format --branch), so that
    refs/remotes/origin/<name> names that branch and nothing else: no range, reflog or revision syntax."""
    return (0 < len(name) <= 255 and not name.startswith(("-", "/", ".")) and not name.endswith(("/", ".", ".lock"))
            and ".." not in name and "//" not in name and "@{" not in name and "/." not in name and name not in ("@", "HEAD")
            and ".lock/" not in name and not any(ch in name for ch in " ~^:?*[\\\x7f")
            and all(ord(ch) >= 32 for ch in name))


def epoch(stamp):
    """Seconds since the epoch of a forge's ISO 8601 time, or None."""
    if not stamp:
        return None
    try:
        moment = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)  # A forge's time without an offset is UTC.
        return moment.timestamp()
    except (ValueError, OverflowError):
        return None


def git_env(root):
    # No GIT_DIR, GIT_INDEX_FILE, GIT_CONFIG_* or other Git variables from the caller: Git reads only the checkout.
    env = {key: value for key, value in source.child_env().items() if not key.startswith("GIT_")}
    # A checkout that holds no repository is an error: Git never looks above it for another repository to read. The
    # variable is a list split at the path separator, so a parent holding one cannot be named: Git.load checks instead.
    parent = str(Path(root).resolve().parent)
    if os.pathsep not in parent:
        env["GIT_CEILING_DIRECTORIES"] = parent
    # Never fetch a missing object of a partial clone, prompt, or take an optional lock: local objects only.
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return env


class Git:
    """Local Git facts about the project's checkout, whose HEAD stands for the default branch."""

    def __init__(self, root, deadline=None):
        self.root, self.deadline = root, deadline
        self.checks = 0
        self.stalled = set()  # Kinds of check one of which passed its time limit: later ones would likely wait as long.
        self.cache = {}

    def run(self, *args, data=None, ok=(0,)):
        try:
            result = subprocess.run(
                ["git", "--literal-pathspecs", "--no-replace-objects", "-c", "log.showSignature=false",
                 "-c", "log.follow=false", "-C", str(self.root), *args],
                input=data, capture_output=True, env=git_env(self.root), timeout=remaining(self.deadline, GIT_SECONDS))
        except subprocess.TimeoutExpired:
            raise CallTimeout(f"git {args[0]} timed out") from None
        if result.returncode not in ok:
            reason = source.failure_reason(result)
            raise TriageError(f"git {args[0]} exited {result.returncode}" + (f": {reason}" if reason else ""))
        return result.returncode, result.stdout

    def stream(self, *args, record=None, cap=None):
        """Run a git command whose output can be large, reading it as it comes. Returns (output, capped): capped when
        the output passed cap (MAX_LOG_BYTES unless given), in which case the rest is never read and the command is
        stopped.
        With record, each NUL-ended record is handed to it as it arrives and nothing is returned as output: record
        returns False once what it keeps passes the limit. Then the raw bytes read are bounded at RAW_LOG_FACTOR
        times MAX_LOG_BYTES, and each record, finished or still arriving, at MAX_RECORD_BYTES."""
        limit = remaining(self.deadline, GIT_SECONDS)
        ends = time.monotonic() + limit
        command = ["git", "--literal-pathspecs", "--no-replace-objects", "-c", "log.showSignature=false",
                   "-c", "log.follow=false", "-C", str(self.root), *args]
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=git_env(self.root)) as proc, selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            output, capped, read = bytearray(), False, 0

            def parsed(entry):
                # Parsing is the caller's work, not Git's: its time moves Git's own limit on, never past the run's
                # deadline, which bounds every wait as before.
                nonlocal ends
                began = time.monotonic()
                try:
                    return record(entry)
                finally:
                    ends += time.monotonic() - began
                    if self.deadline is not None:
                        ends = min(ends, self.deadline)
            try:
                while True:
                    left = ends - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        raise CallTimeout(f"git {args[0]} timed out")
                    chunk = os.read(proc.stdout.fileno(), 1 << 20)
                    if not chunk:
                        if record is not None and output and (
                                len(output) > MAX_RECORD_BYTES or not parsed(bytes(output))):
                            capped = True
                        break
                    output += chunk
                    if record is None:
                        if len(output) > (cap or MAX_LOG_BYTES):
                            del output[cap or MAX_LOG_BYTES:]
                            capped = True
                            break
                        continue
                    read += len(chunk)
                    over = read - RAW_LOG_FACTOR * MAX_LOG_BYTES
                    if over > 0:
                        # Clipped to the raw budget before any record in it is parsed: which records count never
                        # depends on how Git's output was split into reads.
                        del output[len(output) - over:]
                    cut = output.rfind(b"\0", max(0, len(output) - len(chunk)))  # Only the new bytes: linear.
                    if cut != -1:
                        with memoryview(output) as view:
                            done = bytes(view[:cut])  # One copy; the view is released before the buffer shrinks.
                        del output[:cut + 1]
                        entries = done.split(b"\0")
                        del done
                        entries.reverse()
                        while entries:  # Each record is released once parsed.
                            entry = entries.pop()
                            if len(entry) > MAX_RECORD_BYTES or not parsed(entry):
                                capped = True
                                break
                        del entries
                        if capped:
                            break
                    if over > 0 or len(output) > MAX_RECORD_BYTES:
                        capped = True
                        break
                if not capped:
                    # Git may close its output a moment before it exits: wait for it rather than kill it.
                    proc.wait(timeout=max(0, ends - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise CallTimeout(f"git {args[0]} timed out") from None
            finally:
                if capped or proc.poll() is None:
                    proc.kill()
                proc.wait()
            if not capped and proc.returncode:
                raise TriageError(f"git {args[0]} exited {proc.returncode}")
        return (b"" if record is not None else output), capped

    def check(self, key, lookup):
        """One budgeted lookup, cached for the run. None when the run's budget of Git checks is spent, or when the
        lookup passed its own time limit."""
        if key in self.cache:
            return self.cache[key]
        if self.checks >= MAX_GIT_CHECKS or key[0] in self.stalled:
            return None
        self.checks += 1
        try:
            value = lookup()
        except TriageError as exc:  # A call past its limit, or an object a partial clone lacks: not checked.
            # After one timeout the rest of that kind are left unchecked, as issue reads are: the run's budget is kept.
            # A slow tree search does not stop the cheap commit lookups.
            if isinstance(exc, CallTimeout):
                self.stalled.add(key[0])
            value = None
        self.cache[key] = value
        return value

    def load(self, project):
        if os.pathsep in str(Path(self.root).resolve().parent):
            # No ceiling could be set: the repository Git found must be the checkout itself, not one above it.
            # Refused before Git runs when the checkout holds no repository of its own (a .git, or a bare layout), so
            # Git never opens one above it. A bare checkout has no work tree: its own directory is the repository.
            root = Path(self.root)
            if not (root / ".git").exists() and not (all((root / name).is_dir() for name in ("objects", "refs"))
                                                    and (root / "HEAD").is_file()):
                raise TriageError("the checkout holds no repository of its own")
            def is_root(answer):
                # Only Git's terminating newline is removed: a directory name may end in a space.
                path = os.fsdecode(answer[:-1] if answer.endswith(b"\n") else answer)
                try:
                    return bool(path) and os.path.samefile(path, self.root)
                except OSError:
                    return False

            # The checkout is the repository itself (a bare one, or a work tree's .git directory), or its work tree.
            if not is_root(self.run("rev-parse", "--absolute-git-dir")[1]) and not (
                    self.run("rev-parse", "--is-inside-work-tree", ok=(0, 128))[1].strip() == b"true"
                    and is_root(self.run("rev-parse", "--show-toplevel")[1])):
                raise TriageError("the checkout holds no repository of its own")
        self.head = self.run("rev-parse", "--verify", "HEAD^{commit}")[1].decode().strip()
        # A managed checkout is detached at the default branch: origin/HEAD then names it, when Git has recorded it.
        # Full ref names, so a tag that shares the branch's name cannot turn "main" into "heads/main".
        code, name = self.run("symbolic-ref", "--quiet", "HEAD", ok=(0, 1, 128))
        name = name.strip().removeprefix(b"refs/heads/")
        name_from_head = code == 0
        if code:
            code, name = self.run("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", ok=(0, 1, 128))
            name = name.strip().removeprefix(b"refs/remotes/origin/")
            # Detached: the name holds only if origin/HEAD contains this commit, not for a feature or bisect commit.
            if code == 0:
                try:
                    contained = self.run("merge-base", "--is-ancestor", self.head, "refs/remotes/origin/HEAD",
                                         ok=(0, 1, 128))[0] == 0
                except CallTimeout:
                    contained = False  # Not known in time: the branch is unknown, the run goes on.
                if not contained:
                    code = 1
        # The whole name, so two branches that share a long prefix are never taken for one; cut only for display.
        self.branch = name.decode("utf-8", "replace").strip() if code == 0 else None
        self.branch_source = None if self.branch is None else "checkout" if name_from_head else "origin/HEAD"
        self.shallow = self.run("rev-parse", "--is-shallow-repository")[1].strip() != b"false"
        # The raw message (%B), split here as Git splits %s and %b: %s joins the first paragraph's lines, so a keyword
        # ending one line would reach a reference opening the next. Directives are read from the lines as written.
        # Each record is parsed as it arrives, each field decoded on its own after the cut, so memory stays within a few
        # times what is kept (a non-ASCII character makes Python store a string at up to 4 bytes per character).
        self.commits, kept, seen = [], 0, 0

        def parse(entry):
            nonlocal kept, seen
            if seen % 50 == 0:
                remaining(self.deadline, 1)
            seen += 1
            parts = entry.strip(b"\n").split(b"\x1f", 1)
            if len(parts) != 2:
                return True
            first, body = split_message(parts[1])
            # Git's %b keeps the newlines that end a message: base counted them, so they count here too.
            ending = trailing_newlines(entry) if body else 0
            # Each line's trailing whitespace removed, as Git's %s does, before the limit and the cap are counted, so
            # padding never spends either. A regex pass per piece of the paragraph, no Python step per line.
            first, length = without_trailing_space(first, COMMIT_SUBJECT)
            # Counted as base's %H, %s and %b were: a record past the limit is not kept, as the one it cut through.
            kept += len(parts[0]) + length + len(body) + 3 + ending
            if kept > MAX_LOG_BYTES:
                return False
            if len(first) > COMMIT_SUBJECT:  # A whole first paragraph is the subject.
                first = without_cut_word(first[:COMMIT_SUBJECT], first, end=True)
            if len(body) > COMMIT_BODY:
                head, tail = body[:COMMIT_BODY - COMMIT_TAIL], body[-COMMIT_TAIL:]
                body = without_cut_word(head, body, end=True) + b"\n" + without_cut_word(tail, body, end=False)
            # (sha, the first paragraph with its line breaks, body as %b). The subject as %s shows it is joined
            # from the paragraph when needed, so no second copy is kept.
            self.commits.append(tuple(part.decode("utf-8", "replace") for part in (parts[0], first, body)))
            return True

        _, self.log_capped = self.stream("log", f"--max-count={COMMIT_SCAN + 1}", "-z", "--format=%H%x1f%B",
                                         self.head, "--", record=parse)  # "--": no path is taken for HEAD
        self.scan_capped = len(self.commits) > COMMIT_SCAN
        del self.commits[COMMIT_SCAN:]
        # Every path the scanned commits touched, added or deleted, so a path's history needs no further walk.
        # A merge lists only what its result changed against every parent: the paths a conflict resolution added or
        # removed. Its branches' own changes come from their commits, which the walk visits anyway.
        try:
            listed, self.history_capped = self.stream("log", f"--max-count={COMMIT_SCAN}", "-z", "--no-renames",
                                                      "--diff-merges=dense-combined", "--name-only", "--format=",
                                                      self.head, "--")
        except DeadlineError:
            raise
        except TriageError:
            # The path scan only feeds evidence: past its limit or failing, path history is unknown; the run goes on.
            listed, self.history_capped = b"", True
        names = listed.split(b"\0")
        del listed
        if self.history_capped:
            names.pop()
        self.touched, self.touched_dirs = set(), set()
        names.reverse()
        while names:  # Each name's bytes are freed as soon as it is decoded.
            name = names.pop().strip(b"\n").decode("utf-8", "replace")
            if not name or name in self.touched:
                continue
            if len(self.touched) + len(self.touched_dirs) >= MAX_TOUCHED:
                self.history_capped = True
                break
            self.touched.add(name)
            parent = name.rpartition("/")[0]
            while parent and parent not in self.touched_dirs:
                self.touched_dirs.add(parent)
                parent = parent.rpartition("/")[0]
        del names
        self.reverted = set()
        self.revert_capped = False
        merged, squashed = {}, {}
        # Newest first: the last assignment is the oldest commit, the one the merge or squash made.
        for index, (sha, first, body) in enumerate(self.commits):
            if index % 50 == 0:
                remaining(self.deadline, 1)
            subject = joined(first)
            # Only git's own revert form: a body that opens with "This reverts commit <sha>", whatever the subject (an
            # author may rewrite git's 'Revert "..."' one). A squashed revert of several commits opens with a
            # '* Revert "..."' bullet instead; a trailer may follow.
            if opened := re.match(
                    r'(?:\* Revert "[^\n]*"[ \t\r]*\n(?:[ \t\r]*\n)*)?This reverts commit ([0-9a-f]{40})(?![0-9a-f])',
                    body.lstrip("\r\n")):
                self.reverted.add(opened.group(1))
                # Every further commit a squash of several reverts lists: only as git's line opening the paragraph
                # right under its own 'Revert "..."' subject line (a '* ' bullet in GitHub's squash form). A bare line,
                # in prose, a code block or a quotation, reverts none. Read from the raw body, not the Markdown mask:
                # an unbalanced fence or comment in one entry's text must not hide the entries after it.
                if body.count("This reverts commit ", opened.end()):
                    self.reverted.update(re.findall(
                        r'(?m)^(?:\* )?Revert "[^\n]*"[ \t\r]*\n(?:[ \t\r]*\n)*This reverts commit ([0-9a-f]{40})(?![0-9a-f])',
                        body))
            if project.provider == "github":
                if found := re.match(r"Merge pull request #([1-9][0-9]{0,8}) from ", subject):
                    merged[int(found.group(1))] = sha
                elif found := re.search(r"\(#([1-9][0-9]{0,8})\)$", subject.strip(" \t\r")):
                    # Every candidate, newest first: the oldest is the squash a merge into the default branch made,
                    # but a commit that only cites the change can be older than the squash that came in later.
                    # Indexes into the scan, not copies of the subject: the title is compared when the tie is made.
                    squashed.setdefault(int(found.group(1)), []).append(index)
                continue
            for group, number in re.findall(r"^See merge request (\S+)!([1-9][0-9]{0,8})$", body, re.MULTILINE):
                if group.casefold() == project.slug.casefold():
                    merged[int(number)] = sha
        # A subject that ends in "(#N)" may only cite #N: the context ties it to the change once it can check that.
        # Until then it is weaker evidence, which may still clear a flag (a revert of #N marks it) but never raise one.
        self.merges, self.squashed = merged, squashed
        # Each change's one commit, which a revert of the change marks: filled in by tie_squashes.
        self.own = dict(merged)
        # Changes merged into another branch still to be checked against it, and those that stayed untied.
        self.pending, self.untied, self.base_indexes, self.base_reach, self.compared = {}, set(), {}, {}, 0

    def tie_squashes(self, changes):
        """Tie each change to exactly one commit: its merge commit, else the oldest commit whose subject repeats its
        title as GitHub writes a squash subject ("<title> (#N)"), else the oldest commit whose subject ends in "(#N)".
        A revert of the change marks that one commit, and the change reads as reverted only when that commit is.

        That commit stands for delivery (merges) only when the change shows it may: a merge commit, a squash that
        repeats the title, or a change merged into the default branch. A change merged into another branch whose number
        a default-branch subject only cites, and an unlisted change, are not delivered by it. A change merged into
        another branch is checked against that branch's history only when a report asks for its merge commit or a
        revert names it (merge_of), so a run spends no Git lookups on other changes."""
        for number, found in self.squashed.items():
            if number in self.merges:
                continue
            row = changes.get(number)
            title = None if row is None else f'{(row.get("title") or "").strip()} (#{number})'
            tied = next((self.commits[at][0] for at in reversed(found)
                         if joined(self.commits[at][1]).strip(" \t\r") == title), None)
            self.own[number] = tied or self.commits[found[-1]][0]
            if row is None or state_of(row) != "merged":
                continue
            base = str(row.get("base") or "")
            if tied is None and self.branch is not None and base == self.branch:
                tied = self.own[number]
            if tied is None and base and self.branch is not None:
                self.pending[number] = (base, row.get("mergedAt"), [self.commits[at][0] for at in found])
            if tied is not None:
                self.merges[number] = tied

    def merge_of(self, number):
        """The commit a merged change's delivery rests on, or None. A change merged into another branch is checked
        against that branch on first ask; one left untied there although a default-branch subject ends in its number
        is recorded in untied, so its report can say why no merge commit is shown."""
        if number in self.pending:
            base, merged_at, candidates = self.pending.pop(number)
            tied = self.from_base_branch(number, base, merged_at, candidates)
            if tied is None:
                self.untied.add(number)
            else:
                self.merges[number] = tied
        return self.merges.get(number)

    def base_squashes(self, base):
        """{N: [(sha, committer time)]} for the commits ending in "(#N)" on base's first-parent line (origin/<base>)
        before it meets the default branch's first-parent line, newest first. None when there is no such evidence to
        read: base is no branch name Git accepts, local Git lacks the branch, a lookup was stopped (the run's Git
        budget or a timeout), a scan was cut, or the line never met the default branch's within the scanned window.
        Built once per branch; only the index is kept. One check kind for every lookup, so one timeout stops them."""
        if base not in self.base_indexes:
            self.base_indexes[base] = self.check(("base-branch", "index", base), lambda: self.base_index(base))
        return self.base_indexes[base]

    def base_index(self, base):
        if not branch_name(base):
            return None
        ref = f"refs/remotes/origin/{base}"
        if self.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", ok=(0, 1, 128))[0]:
            return None
        own = self.check(("base-branch", "first-parents"), lambda: set(self.run(
            "rev-list", "--first-parent", f"--max-count={COMMIT_SCAN}", self.head, "--")[1].decode().split()))
        if own is None:
            return None
        index, met, seen = {}, False, 0

        def record(entry):
            # Read as Git streams it, and stopped where the line meets the default branch's: shared history after.
            nonlocal met, seen
            fields = entry.strip(b"\n").split(b"\x1f", 2)
            if len(fields) != 3 or not fields[1].isdigit():
                return True
            sha = fields[0].decode()
            if sha in own:
                met = True
                return False
            seen += 1
            # The newest committer time of the branch's own commits: how far its history as fetched reaches.
            self.base_reach[base] = max(self.base_reach.get(base, 0), int(fields[1]))
            if found := SQUASH_SUFFIX.search(fields[2].decode("utf-8", "replace").strip(" \t\r")):
                index.setdefault(int(found.group(1)), []).append((sha, int(fields[1])))
            return True

        # "--" ends the revisions: no path in the work tree can be taken for one.
        _, stopped = self.stream("log", "--first-parent", f"--max-count={COMMIT_SCAN}", "-z",
                                 "--format=%H%x1f%ct%x1f%s", ref, "--", record=record)
        if not met and (stopped or seen >= COMMIT_SCAN or len(own) >= COMMIT_SCAN):
            return None  # Cut, or the shared history may lie past a window: what is the branch's own is unknown.
        return index

    def patch_ids(self, ours, theirs):
        """{sha: patch id} for the commits of ours that change the same paths as one of theirs, and for theirs; {}
        when none does, None when Git's output passed PATCH_BYTES. The paths are compared first, from Git's short
        --raw listing, so a large patch is shown only when it may match."""
        raw, capped = self.stream("log", "--no-walk=unsorted", "--raw", "--no-abbrev", "--no-renames",
                                  "--format=commit %H", *ours, *theirs, "--", cap=PATCH_BYTES)
        if capped:
            return None
        paths, current = {}, None
        for line in bytes(raw).split(b"\n"):
            if line.startswith(b"commit "):
                current = line[7:].decode()
                paths[current] = set()
            elif line.startswith(b":") and current is not None:
                paths[current].add(line.partition(b"\t")[2])
        wanted = {frozenset(paths[sha]) for sha in theirs if paths.get(sha)}
        same = [sha for sha in ours if paths.get(sha) and frozenset(paths[sha]) in wanted]
        if not same:
            return {}
        # --binary: a binary file's content is in the patch id, not only "Binary files differ".
        out, capped = self.stream("log", "--no-walk=unsorted", "-p", "--binary", "--full-index", "--no-renames",
                                  "--no-ext-diff", "--no-textconv", "--no-color", "--format=commit %H", *same, *theirs, "--", cap=PATCH_BYTES)
        if capped:
            return None
        ids = {}
        for line in self.run("patch-id", "--verbatim", data=out)[1].decode().splitlines():
            patch, _, sha = line.partition(" ")
            ids[sha] = patch
        return ids

    def from_base_branch(self, number, base, merged_at, candidates):
        """The default-branch commit ending in "(#N)" that local Git shows to be the change's own squash on its base
        branch, else None. candidates are those commits, newest first.

        A squash merged into another branch is taken only on evidence of that branch. Its first-parent line, before it
        meets the default branch's, holds a commit ending in "(#N)" committed within SQUASH_WINDOW of the change's
        merge, as the forge's squash is, and the line as fetched reaches the merge time; the default-branch candidate is
        that very commit (the branch was merged in) or has the same patch, whitespace included (it was picked). A commit that only cites the change has neither its own place on the
        base branch's line at the merge time nor, on the default branch, a copy of one."""
        index, when = self.base_squashes(base), epoch(merged_at)
        if not index or when is None:
            return None
        # Only the one nearest the merge time stands for the forge's squash, not another commit dated into the window.
        picks = [sha for sha, at in sorted(index.get(number, []), key=lambda pick: abs(pick[1] - when))
                 if abs(at - when) <= SQUASH_WINDOW][:1]
        # A ref fetched before the merge may lack the squash, and so offer an earlier commit as the nearest: only a line
        # whose history reaches the merge time can show which commit is the squash.
        if not picks or self.base_reach.get(base, 0) < when:
            return None
        merged = next((sha for sha in picks if sha in candidates), None)
        if merged is not None or self.compared >= MAX_PATCH_COMPARISONS:
            return merged
        self.compared += 1
        ours, theirs = list(reversed(candidates))[:BASE_PICKS], picks[:BASE_PICKS]
        ids = self.check(("base-branch", "patch", number), lambda: self.patch_ids(ours, theirs))
        if not ids:
            return None
        wanted = {ids[sha] for sha in theirs if sha in ids}
        return next((sha for sha in ours if ids.get(sha) in wanted), None)

    def revert_merges(self):
        """A reverted merge also undoes the commits it brought in: mark those reverted too, within a bound. When more
        merges were reverted than the bound allows, revert_capped is set and commit evidence carries no flag."""
        self.revert_capped = False
        if not self.reverted:
            return
        try:
            _, out = self.run("rev-list", "--no-walk", "--min-parents=2", "--ignore-missing", "--stdin",
                              data="".join(sha + "\n" for sha in sorted(self.reverted)).encode())
        except TriageError:
            self.revert_capped = True
            return
        merges = sorted(out.decode().split())
        self.revert_capped = len(merges) > MAX_REVERTED_MERGES
        for sha in merges[:MAX_REVERTED_MERGES]:
            try:
                code, out = self.run("rev-list", f"--max-count={MAX_REVERT_FOLLOW + 1}", f"{sha}^2", f"^{sha}^1", "--",
                                     ok=(0, 128))
            except TriageError:
                self.revert_capped = True
                continue
            brought = out.decode().split()
            # A merge followed only in part, or not at all (a shallow boundary), leaves commit evidence unflagged.
            if code or len(brought) > MAX_REVERT_FOLLOW:
                self.revert_capped = True
            self.reverted.update(brought[:MAX_REVERT_FOLLOW])

    def configured_holds(self, name):
        """Whether a configured default branch may name the checkout. Every ref that could show the commit off that
        branch must contain it: origin/HEAD (symbolic or plain) and the branch's own remote and local refs. With none
        of them, as in a managed checkout, nothing contradicts the configuration."""
        for ref in ("refs/remotes/origin/HEAD", f"refs/remotes/origin/{name}", f"refs/heads/{name}"):
            try:
                if self.run("rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}", ok=(0, 1, 128))[0]:
                    continue  # No such ref.
                if self.run("merge-base", "--is-ancestor", self.head, ref, ok=(0, 1, 128))[0]:
                    return False
            except CallTimeout:
                return False  # Not known in time: the branch is unknown, the run goes on.
        return True

    def resolve(self, prefix):
        def lookup():
            code, out = self.run("rev-parse", "--verify", "--quiet", "--end-of-options", prefix + "^{commit}",
                                 ok=(0, 1, 128))
            sha = out.decode().strip()
            # A ref named like the prefix resolves first; only the object the prefix names is the citation.
            if code or not sha.startswith(prefix):
                return ("unknown",)
            if self.run("merge-base", "--is-ancestor", sha, self.head, ok=(0, 1))[0]:
                return (sha, False, None)
            return (sha, True, int(self.run("rev-list", "--count", f"{sha}..{self.head}", "--")[1]))
        return self.check(("commit", prefix), lookup)

    def exists(self, paths):
        """Whether each path is an entry of the default branch's tree. Trees only: no blob is read."""
        names = [path.rstrip("/") for path in paths]
        # -t lists the trees it walks through too, so a directory named beside a file inside it is still seen.
        listed = self.run("ls-tree", "-t", "-z", "--name-only", self.head, "--", *names)[1]
        found = set(listed.decode("utf-8", "replace").split("\0"))
        return [name in found for name in names]

    def in_history(self, path):
        """Whether a commit of the scan touched the path; None when the scan cannot rule it out."""
        path = path.rstrip("/")
        if path in self.touched or path in self.touched_dirs:
            return True
        return None if self.scan_capped or self.history_capped or self.shallow else False

    def has_identifier(self, name):
        return self.check(("name", name), lambda: self.run(
            "grep", "-q", "-I", "-F", "-w", "--no-textconv", "-e", name, self.head, "--", ok=(0, 1))[0] == 0)


def joined(first):
    """A commit's first paragraph as Git's %s shows it: its lines joined by spaces, each without Git's trailing
    whitespace (space, tab, carriage return; not Python's wider set)."""
    return " ".join(line.rstrip(" \t\r") for line in first.split("\n")) if "\n" in first else first.rstrip(" \t\r")


# A line holding only whitespace ends the first paragraph; each space is tried once after its line break: linear.
# Git's own isspace: space, tab, line feed and carriage return (not form feed or vertical tab).
WHITESPACE = re.compile(rb"[ \t\n\r]*")
# A match starts only where a run of whitespace starts, so a long run inside a line is scanned once: linear.
TRAILING_SPACE = re.compile(rb"(?<![ \t\r])[ \t\r]+\n")


def trailing_newlines(data):
    """How many newlines end data, read from its end: its last few KiB unless they are all newlines."""
    tail = data[-4096:]
    count = len(tail) - len(tail.rstrip(b"\n"))
    return count if count < len(tail) else len(data) - len(data.rstrip(b"\n"))

STRIP_PIECE = 256 << 10


def without_trailing_space(first, keep):
    """(first, each line's trailing whitespace removed as Git's %s removes it, its length). Only the first pieces are
    kept, past keep bytes when there are more; the rest is counted, not kept. Done in pieces that end at a line end, so
    the regex never holds more than a piece's matches in memory: base had Git do this in C."""
    kept, length, position = [], 0, 0
    while position < len(first):
        end = first.find(b"\n", position + STRIP_PIECE)
        end = len(first) if end == -1 else end + 1
        piece = TRAILING_SPACE.sub(b"\n", first[position:end])
        if end == len(first):
            piece = piece.rstrip(b" \t\r")
        if length <= keep:
            kept.append(piece)
        length += len(piece)
        position = end
    return b"".join(kept), length
PARAGRAPH_END = re.compile(rb"\n[ \t\r]*(?:\n|\Z)")


def split_message(message):
    """A raw commit message as (first paragraph, body), split as Git splits %s from %b: blank lines (whitespace alone)
    before and after the first paragraph are dropped. The paragraph keeps its line breaks. Linear, and in the regex
    engine rather than a Python loop per line."""
    def after_blank_lines(position):
        # The start of the first line from position on that holds more than whitespace, or the end of the message.
        text = WHITESPACE.match(message, position).end()  # No copy of the rest of the message.
        return text if text == len(message) else max(position, message.rfind(b"\n", position, text) + 1)

    start = after_blank_lines(0)
    if start == len(message):
        return b"", b""
    found = PARAGRAPH_END.search(message, start)
    if found is None:
        return message[start:].rstrip(b"\n"), b""
    end = found.start()
    rest = after_blank_lines(end + 1)
    return message[start:end], message[rest:]


def without_cut_word(part, whole, *, end):
    """A cut piece of whole without the word the cut went through, so a cut "#123" never reads as "#12". The piece is
    whole's start (end=True: the cut is at its end) or its end. Linear: a byte search, never a backtracking match."""
    if end:
        if whole[len(part):len(part) + 1].isspace() or not part:
            return part
        return part[:max(part.rfind(space) for space in (b" ", b"\t", b"\n", b"\r", b"\f", b"\v")) + 1]
    if whole[-len(part) - 1:-len(part)].isspace() or not part:
        return part
    found = re.search(rb"\s", part)
    return part[found.start():] if found else b""


def uncut(text):
    """Forge text without the word the helper's 64 KiB bound may have cut through, so a cut "#123" never reads as
    "#12". Text that only reaches the bound loses one word, which is harmless."""
    text = text if isinstance(text, str) else ""
    if len(text) * 4 < HELPER_TEXT - 4 or len(text.encode()) < HELPER_TEXT - 4:
        return text
    return text[:max(text.rfind(space) for space in (" ", "\t", "\n", "\r", "\f", "\v")) + 1]


def references(project, text, limit=500):
    """Same-project references in text, in order and without repeats, as (kind, number).

    On GitLab the kind is issue (#N) or change (!N). GitHub numbers issues and pull requests in one sequence, so
    every reference there is "any", resolved later against the listings."""
    slug = re.escape(project.slug)
    pattern = re.compile(
        # A URL starts the token it stands in: the project's URL inside another URL's path or query names nothing.
        rf"(?<![^\s(<\[\"])(?i:{re.escape(project.url)})/(?:-/)?(issues|pull|merge_requests)/{NUMBER}"
        rf"|(?<![\w./=?-])(?i:{slug})([#!]){NUMBER}"
        rf"|(?<![\w./#!&>=?-])([#!]){NUMBER}")
    found, seen = [], set()
    for match in pattern.finditer(text or ""):
        if match.group(1):
            kind, number = ("issue" if match.group(1).lower() == "issues" else "change"), match.group(2)
        else:
            sigil, number = (match.group(3), match.group(4)) if match.group(3) else (match.group(5), match.group(6))
            kind = "issue" if sigil == "#" else "change"
        if project.provider == "github":
            if not match.group(1) and kind == "change":
                continue  # "!N" means nothing on GitHub
            kind = "any"
        if (kind, int(number)) not in seen:
            seen.add((kind, int(number)))
            found.append((kind, int(number)))
            if len(found) >= limit:
                break
    return found


def span_intervals(text, escapes):
    """Where the code spans of text are, as (start, end) pairs: a run of backticks pairs with the next run of the same
    length. With escapes, a run's first backtick after an odd number of backslashes is literal when the run would
    open a span, as outside a span; a backslash escapes nothing inside one, so a closing run keeps its whole length.
    Linear: each run's partner is found in one right-to-left pass, so no text can make the match backtrack."""
    runs = []  # (where it opens a span, its end, the start of the run as a closer)
    for match in re.finditer(r"`+", text):
        begin = match.start()
        if escapes:
            slash = begin
            while slash > 0 and text[slash - 1] == "\\":  # Each backslash run precedes one backtick run: linear.
                slash -= 1
            begin += (begin - slash) % 2
        runs.append((begin, match.end(), match.start()))
    partner, last = [None] * len(runs), {}
    for index in range(len(runs) - 1, -1, -1):
        opens, end, closes = runs[index]
        partner[index] = last.get(end - opens) if opens < end else None
        last[end - closes] = index
    found, index = [], 0
    while index < len(runs):
        closing = partner[index]
        if closing is None:
            index += 1
            continue
        found.append((runs[index][0], runs[closing][1]))
        index = closing + 1
    return found


def without_spans(text, extra=()):
    """Text with each code span replaced by a NUL, read both with and without backslash escapes, and with any extra
    (start, end) intervals masked too: a stray backtick can then only mask more, never unmask a span. A span may cross
    line breaks within a paragraph; each one it held is kept after the NUL, so the text keeps its lines."""
    intervals = sorted([*span_intervals(text, False), *span_intervals(text, True), *extra])
    kept, position = [], 0
    for begin, end in intervals:
        if end <= position:
            continue
        begin = max(begin, position)
        # Not a space: a keyword must not reach a reference across a span ("Fixes `KeyError` #5").
        kept += [text[position:begin], "\x00", "\n" * text.count("\n", begin, end)]
        position = end
    kept.append(text[position:])
    return "".join(kept)


# A fence opens at any indent, after a list marker too ("- ```sh"): treating more as code only removes flags.
FENCE = r"([ \t]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?)(?:(`{3,})(?![^`]*`)|(~{3,}))"
# Indented code: four columns, a tab after up to three spaces included.
INDENTED = r"(?: {4}| {0,3}\t)"
# What ends a block quote instead of continuing its paragraph lazily: a heading, a bullet or "1." list item with text,
# or a thematic break.
QUOTE_END = re.compile(r"[ \t]{0,3}(?:#{1,6}(?:[ \t]|$)|[-*+][ \t]+\S|0{0,8}1[.)][ \t]+\S"
                       r"|(?:\*[ \t]*){3,}$|(?:-[ \t]*){3,}$|(?:_[ \t]*){3,}$)")
# A list item: its marker and the whitespace after it. Five columns or more of it open the item with indented code.
# Up to three spaces before the marker, as for INDENTED: a tab there makes the line indented code, not an item.
INTERRUPTING_ITEM = re.compile(r" {0,3}(?:[-*+]|0{0,8}1[.)])[ \t]")
LIST_ITEM = re.compile(r" {0,3}(?:[-*+]|[0-9]{1,9}[.)])([ \t]+)\S")
PARAGRAPH_BREAK = re.compile(rf"[ \t]{{0,3}}>|{FENCE}|(?: {{4}}| {{0,3}}\t)")


def without_comments(text):
    """Text with each HTML comment blanked, line breaks kept: a template's example there is never rendered. One left
    open at the start of a line runs to the end, as an HTML block does; one left open inside a line is text. Linear: each
    comment is found with one search for its end, and once none closes, no further search is made."""
    kept, position, search, unclosed, tail = [], 0, 0, False, ""
    while (start := text.find("<!--", search)) != -1:
        end = -1 if unclosed else text.find("-->", start + 4)
        if end == -1:
            unclosed = True
            # Only spaces, list markers or quote markers before it on its line: it opens an HTML block, which runs to
            # the end. Each run of those characters precedes one opener, so the walk back stays linear.
            before = start
            while before and text[before - 1] in " \t-*+>.)0123456789":
                before -= 1
            prefix = text[before:start]
            if (before and text[before - 1] != "\n") or not re.fullmatch(
                    r"[ \t]*(?:>[ \t]*|(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)*", prefix):
                search = start + 4
                continue  # Text; a later one that opens a line still runs to the end.
            end = len(text)
        else:
            end += 3
        # A comment between two words keeps them apart ("#5<!-- -->0" is not "#50"), but as a NUL, not a space: a
        # keyword must not reach a reference across it either ("Fixes<!-- -->#5").
        # The left neighbour is what the output ends with, so a comment right after another sees what came before both.
        # Its right neighbour is the text after any comment that follows at once, which decides instead.
        left = text[start - 1] if start > position else tail
        joins = (bool(left) and not left.isspace() and end < len(text) and not text[end].isspace()
                 and not text.startswith("<!--", end))
        lines = "\n" * text.count("\n", start, end)
        kept += [text[position:start], "\x00" * joins, lines]
        tail = lines[-1:] or ("\x00" if joins else left)
        position = search = end
    kept.append(text[position:])
    return "".join(kept)


def opens_with_code(line):
    """Whether a line is a list item whose content is an indented code block: five columns or more after the marker."""
    item = LIST_ITEM.match(line)
    return bool(item) and len(line[:item.end(1)].expandtabs(4)) - len(line[:item.start(1)].expandtabs(4)) >= 5


def without_code(text):
    """Text with Markdown code blocks, code spans and block quotes blanked: an example or a quotation there is not a
    directive. The one Markdown mask for every directive read from a description or message: closing and referring
    keywords and revert lines alike. Line breaks are kept, so a keyword never reaches a reference on another line.
    Where Markdown is ambiguous here, more is masked: that only ever removes flags."""
    text = (text or "").replace("\r\n", "\n")
    if "<!--" in text:
        text = without_comments(text)
    if "`" not in text and "~" not in text and not re.search(
            r"(?m)^(?: {4}| {0,3}\t|[ \t]{0,3}>|[ \t]{0,3}(?:[-*+]|[0-9]{1,9}[.)])(?: {5}| {0,4}\t))", text):
        return text
    lines, closer, opened_at, paragraph, quoted = [], None, 0, [], False

    def flush():
        # A code span may cross line breaks, but not out of its paragraph. Each line's own spans are masked as well,
        # so a stray backtick earlier in the paragraph cannot pair with a span's opener and unmask it.
        if paragraph:
            joined = "\n".join(line for line, _ in paragraph)
            if "`" in joined:
                extra, offset = [], 0
                for line, _ in paragraph:
                    extra += [(offset + a, offset + b) for a, b in span_intervals(line, False)]
                    offset += len(line) + 1
                joined = without_spans(joined, extra)
            for (_, code), masked in zip(paragraph, joined.split("\n"), strict=True):
                lines.append("" if code else masked)
            paragraph.clear()

    for line in text.split("\n"):
        if closer is None and line.strip():
            if opens_with_code(line):
                if (quoted or paragraph) and not INTERRUPTING_ITEM.match(line):
                    # Unless it can interrupt, it is lazy text of the quote or paragraph (CommonMark: only a bullet or a
                    # "1." item interrupts): quoted inside a quote, the paragraph's own text otherwise, its spans
                    # pairing with the paragraph's.
                    if quoted:
                        lines.append("")
                    else:
                        paragraph.append((line, False))
                    continue
                # A list item opening with indented code (CommonMark): it ends a block quote or a paragraph, and its
                # text is code.
                flush()
                quoted = False
                lines.append("")
                continue
            breaks = PARAGRAPH_BREAK.match(line)
            if quoted and not breaks:
                if not QUOTE_END.match(line):
                    lines.append("")  # A lazy continuation of a block quote's paragraph is quoted too.
                    continue
                quoted = False
            if not breaks or (paragraph and re.match(INDENTED, line) and not PARAGRAPH_BREAK.match(line.lstrip())):
                # An indented line cannot interrupt a paragraph: its spans pair with the paragraph's. Its own text is
                # still blanked, as an indented code block would be.
                paragraph.append((line, bool(breaks)))
                continue
        flush()
        if closer is None:
            if re.match(r"[ \t]{0,3}>", line):
                quoted = True
                lines.append("")  # A block quote quotes someone: its keywords, code or not, are no directive.
                continue
            # CommonMark: a backtick fence's info string has no backtick, so "```x```" is a code span, not a fence.
            # At any indent, as inside a list item: treating more as code only removes flags.
            opener = re.match(FENCE, line)
            if opener:
                quoted = False
                fence = opener.group(2) or opener.group(3)
                # A closer indented four or more past the opener is the block's own text: the fence stays open.
                closer = re.compile(rf"[ \t]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
                opened_at = len(opener.group(1).expandtabs(4))
                lines.append("")
                continue
            if line.strip() and re.match(INDENTED, line):
                lines.append("")  # An indented code block.
                continue
            quoted = False
            lines.append("")  # A blank line, spaces alone included: it ends a paragraph and a block quote.
            continue
        indent = len(line[:len(line) - len(line.lstrip(" \t"))].expandtabs(4))
        if closer.match(line) and indent <= opened_at + 3:
            if indent < opened_at:
                # Shallower than the opener, as when a fence in a list item is followed by one at the margin: it may
                # end the item and open a fence of its own, so the block stays masked until that one closes.
                run = line.strip()
                closer, opened_at = re.compile(rf"[ \t]*{re.escape(run[0])}{{{len(run)},}}[ \t]*$"), indent
            else:
                closer = None
        lines.append("")
    flush()
    return "\n".join(lines)


def links(project, text):
    """The issues one change or commit text refers to, each with its strongest relation: closes, refers or mentions.

    GitHub closes only the reference right after each keyword; GitLab also closes a list ("Closes #1, #2 and #3").
    Code blocks and spans are left out: a quoted "Closes #5" is an example, not a directive."""
    out = {}
    text = without_code(text)

    def put(found, how):
        for kind, number in found:
            if kind in ("issue", "any") and RANK[how] > RANK.get(out.get(number), 0):
                out[number] = how

    put(references(project, text), "mentions")
    listed = REF_LIST if project.provider == "gitlab" else f"({REF})"
    # "issue #5" leaves "issue " in the matched list; references() finds the number either way.
    for words, how in ((REFERRING, "refers"), (CLOSING[project.provider], "closes")):
        for match in re.finditer(rf"(?i)\b(?:{words})\b(?::[ \t]*|[ \t]+){listed}", text or ""):
            put(references(project, match.group(1)), how)
    return out


def is_revert(title, body):
    """Whether a change or commit undoes another, as Git's and the forges' revert texts say."""
    # A revert pull request merged with a merge commit carries its 'Revert "..."' title as the body's first line.
    # A revert text quoted as code or in a block quote is an example: the change is no revert. The text opens the body
    # of a revert; one further down, as in a squash of a branch that reverted a commit of its own, is not the change's.
    body = without_code(body)
    return bool(re.match(r'Revert "', title or "") or re.match(r'\s*Revert "', body)
                or re.match(r"\s*This reverts (?:commit|merge request)", body))


def tokens(title):
    return frozenset(word for word in re.findall(r"[a-z0-9]+", (title or "").lower())
                     if len(word) >= 3 and word not in STOP)


class Context:
    """The listings, their indexes, local Git and the read budget shared by every issue in one run."""

    def __init__(self, project, forge, deadline=None):
        self.project, self.forge, self.deadline = project, forge, deadline
        self.reads = 0
        self.short = False  # Whether a read was ever refused for the budget.
        self.read_failed = False  # Whether a batch of issue reads failed or timed out.
        self.stalled = False  # Whether a batch of issue reads timed out: later reads would likely wait as long.
        self.known = {}
        self.notes = []
        self.git = Git(project.checkout, deadline)
        issues = forge.issues_updated()
        changes = forge.changes_updated()
        for name, listing in (("issue", issues), ("change", changes)):
            if listing.get("incomplete"):
                reason = listing.get("limitReason") or "incomplete"
                self.notes.append(f"{name} listing stopped early ({clean(reason, 40)})")
        for row in [*changes.get("records", []), *issues.get("records", [])]:
            row["title"], row["body"] = uncut(row.get("title")), uncut(row.get("body"))
        self.changes = {row["number"]: row for row in changes.get("records", [])}
        self.changes_complete = not changes.get("incomplete")
        # GitHub numbers issues and pull requests in one sequence: a number the change listing holds is never an issue.
        self.issues = {row["number"]: row for row in issues.get("records", [])
                       if not (project.provider == "github" and row["number"] in self.changes)}
        self.git.load(project)
        if self.git.branch is None and project.default_branch and self.git.configured_holds(project.default_branch):
            # The checkout cannot tell (a managed checkout is detached with no origin/HEAD): the configured one, unless
            # a ref shows the checked-out commit is off it. An Assay default-branch read is to be preferred once it
            # exists, with this setting kept as an override.
            self.git.branch, self.git.branch_source = project.default_branch, "configuration"
        if self.git.branch is None:
            # Not guessed: with the default branch unknown, nothing can show a change reached it.
            self.notes.append("the default branch is unknown: no delivered flag is raised")
        if self.git.log_capped:
            self.notes.append("the commit scan stopped at its byte limit: no delivered flag is raised")
        if self.git.shallow:
            self.notes.append("local history is shallow: commit facts may be missing")
        if self.git.scan_capped:
            self.notes.append(f"scanned the latest {COMMIT_SCAN} commits of the default branch")
        self.git.tie_squashes(self.changes)
        # Indexed once per run, so each issue costs a lookup, not a scan of every change and commit.
        self.change_links, self.commit_links = {}, {}
        reverts = (rf"(?im)^Reverts[ \t]+(?:{re.escape(project.slug)})?#([1-9][0-9]{{0,8}})(?![0-9])" if project.provider == "github"
                   # GitLab's own revert text, on a line of its own: prose that mentions a revert reverts nothing.
                   else r"(?im)^[ \t]*This[ \t]+reverts[ \t]+merge[ \t]+request[ \t]+!([1-9][0-9]{0,8})(?![0-9])")
        # The same revert of a change, made as a commit (GitLab's Revert button, or a squashed revert pull request):
        # only a 'Revert "..."' subject whose message opens with it.
        opening = (rf"(?i)Reverts[ \t]+(?:{re.escape(project.slug)})?#([1-9][0-9]{{0,8}})(?![0-9])" if project.provider == "github"
                   else r"(?i)This reverts merge request !([1-9][0-9]{0,8})(?![0-9])")
        self.reverted_changes = set()
        for index, change in enumerate(self.changes.values()):
            if index % 500 == 0:
                remaining(deadline, 1)
            if state_of(change) == "merged":
                # A revert line quoted as code or in a block quote is an example, not a revert.
                undone = re.findall(reverts, without_code(change.get("body") or ""))
                if undone and self.on_default(change):
                    # Only a revert that reached the default branch clears a fix there. Asked only of a revert, so a
                    # change merged elsewhere is checked against its branch only when it matters.
                    self.reverted_changes.update(int(n) for n in undone)
                if undone or is_revert(change.get("title"), change.get("body")):
                    continue  # A revert quotes the title it undoes: its keywords deliver nothing.
                # A blank line between: the title is a paragraph of its own, as on the forge.
                for number, how in links(project, f"{change.get('title', '')}\n\n{change.get('body', '')}").items():
                    self.change_links.setdefault(number, []).append((change, how))
        for _, first, body in self.git.commits:
            subject = joined(first)
            # Anchored at the message's first line as written: a quoted, fenced or indented opening is no revert line.
            if subject.startswith('Revert "') and (undone := re.match(opening, body.lstrip("\n"))):
                self.reverted_changes.add(int(undone.group(1)))
        # A reverted change marks its one commit: another commit that only cites its number did its own work.
        # For a change merged into another branch that is the pick its squash was tied to, when one is.
        self.git.reverted.update(self.git.merge_of(n) or self.git.own[n] for n in self.reverted_changes
                                 if n in self.git.own)
        self.git.revert_merges()
        if self.git.revert_capped:
            self.notes.append("some reverted merges were not followed: no delivered flag is raised")
        for index, (sha, first, body) in enumerate(self.git.commits):
            subject = joined(first)
            if index % 50 == 0:
                remaining(deadline, 1)
            if is_revert(subject, body):
                continue
            for number, how in links(project, f"{first}\n\n{body}").items():
                # The paragraph already held, joined only when shown: no second copy of it lives for the run.
                self.commit_links.setdefault(number, []).append((sha, first, how))
        self.titles = [("issue", n, row, tokens(row.get("title"))) for n, row in self.issues.items()]
        self.titles += [("change", n, row, tokens(row.get("title"))) for n, row in self.changes.items()]
        # Each title under each of its words, so an issue is scored only against titles that share a word with it.
        self.by_token = {}
        for index, (_, _, _, words) in enumerate(self.titles):
            for word in words:
                self.by_token.setdefault(word, []).append(index)

    def read(self, numbers):
        """Read issues not yet read, within the budget. Returns how many were left unread."""
        wanted = [n for n in dict.fromkeys(numbers) if n not in self.known]
        allowed = wanted[:max(0, MAX_ISSUE_READS - self.reads)]
        self.short = self.short or len(allowed) < len(wanted)
        for start in range(0, len(allowed), READ_BATCH):
            batch = allowed[start:start + READ_BATCH]
            self.reads += len(batch)
            if self.stalled:
                # One read past its time limit is enough: the run's budget is kept for the rest, and the note is the
                # same as for the read that timed out.
                answer = {}
            else:
                try:
                    answer = self.forge.issues(batch)
                except (CallTimeout, source.ReviewError) as exc:
                    # Recorded as unreadable, so the batch is neither charged twice nor retried, and the run says a
                    # read failed: a timeout is never an empty answer. The note names no issue, so none is told apart.
                    answer, self.read_failed = {}, True
                    self.stalled = isinstance(exc, CallTimeout)
            for row in answer.get("items", []):
                if row.get("number") in batch:
                    row["title"], row["body"] = uncut(row.get("title")), uncut(row.get("body"))
                    self.known[row["number"]] = row
            for row in answer.get("refused", []):
                # Not found or gone (a confidential issue the token cannot see is not found too), a record the forge
                # answers but the library cannot match to an issue, a pull request or a bad number are answers, the
                # same on every run. Anything else, a rate limit or a server error included, is a failed read.
                if not re.search(r"\(HTTP 40[49]\)|\(HTTP 410\)|mismatched or incomplete|names a pull request|"
                                 r"must be positive", str(row.get("reason", ""))):
                    self.read_failed = True
            for n in batch:
                self.known.setdefault(n, None)
        return len(wanted) - len(allowed)

    def on_default(self, change):
        """Whether a merged change reached the default branch: its target is the branch, or Git shows its merge."""
        return self.git.merge_of(change["number"]) is not None or (
            self.git.branch is not None and str(change.get("base") or "") == self.git.branch)

    def branch(self):
        """The default branch's name for a report: bounded and safe for a terminal line."""
        return None if self.git.branch is None else clean(self.git.branch, 200)

    def run_notes(self):
        """Notes for the run as a whole, about the budget and failed reads alone, so none tells about one issue."""
        notes = []
        if self.project.provider == "gitlab" and self.short:
            notes.append("the issue read budget is spent: some references and closest titles are not shown")
        if self.read_failed:
            notes.append("some issue reads failed or timed out: what they would show is missing")
        return notes

    def visible(self, number):
        """Whether an issue may be shown: on GitLab only once read and found not confidential."""
        if self.project.provider != "gitlab":
            return True
        row = self.known.get(number)
        return bool(row) and not row.get("confidential")

    def change_ref(self, number):
        return ("!" if self.project.provider == "gitlab" else "#") + str(number)


def mentions(ctx, target, notes):
    found = []
    for kind, number in references(ctx.project, f"{target.get('title', '')}\n{target.get('body', '')}",
                                   limit=MAX_MENTIONS + 2):
        if kind == "any":
            # A number neither listing holds may be a change a truncated listing left out.
            kind = ("change" if number in ctx.changes else
                    "issue" if number in ctx.issues or ctx.changes_complete else "unknown")
        if (kind, number) not in found and not (kind in ("issue", "unknown") and number == target["number"]):
            found.append((kind, number))
    if len(found) > MAX_MENTIONS:
        notes.append(f"only the first {MAX_MENTIONS} references were checked")
        found = found[:MAX_MENTIONS]
    if ctx.project.provider == "gitlab":
        ctx.read([n for kind, n in found if kind == "issue"])
    rows = []
    for kind, number in found:
        if kind == "change":
            row = ctx.changes.get(number)
            state = state_of(row) if row else "not listed"
            entry = {"kind": "change", "number": number, "state": state}
            if state == "merged":
                entry["merge_commit"] = ctx.git.merge_of(number)
            rows.append(entry)
        elif kind == "unknown":
            rows.append({"kind": "unknown", "number": number, "state": "not listed"})
        elif ctx.project.provider == "gitlab":
            # Confidential, unreadable or left unread for the budget: all read the same, so none is told apart.
            rows.append({"kind": "issue", "number": number,
                         "state": state_of(ctx.known[number]) if ctx.visible(number) else "not shown"})
        else:
            row = ctx.issues.get(number)
            rows.append({"kind": "issue", "number": number, "state": state_of(row) if row else "not listed"})
    return sorted(rows, key=lambda row: (row["number"], row["kind"]))


def linked_changes(ctx, number):
    rows = []
    for change, how in ctx.change_links.get(number, []):
        merge = ctx.git.merge_of(change["number"])
        rows.append({"number": change["number"], "title": clean(change.get("title")), "relation": how,
                     "base": clean(change.get("base"), 200), "merged_at": change.get("mergedAt"),
                     "merge_commit": merge,
                     # Read from the commit that stands for the change (its merge commit), not from a commit that
                     # only cites its number: that one says nothing about the change's own work.
                     "reverted": change["number"] in ctx.reverted_changes or merge in ctx.git.reverted})
    return sorted(rows, key=lambda row: row["number"])


def cited_commits(ctx, body, notes):
    own = re.compile(rf"(?i:{re.escape(ctx.project.url)})/(?:-/)?commits?/([0-9a-f]{{7,40}})(?![\w-])")
    found = FULL_SHA.findall(body or "") + own.findall(body or "")
    for listed, single in SHORT_SHA.findall(body or ""):
        found += re.findall(r"[0-9a-f]{7,40}", listed) if listed else [single]
    cited = [sha for sha in dict.fromkeys(found) if len(sha) == 40 or re.search(r"[a-f]", sha)]
    if len(cited) > MAX_CITED:
        notes.append(f"only the first {MAX_CITED} cited commits were checked")
        cited = cited[:MAX_CITED]
    rows = []
    for sha in cited:
        found = ctx.git.resolve(sha)
        if found is None:
            notes.append("some cited commits were not checked: Git check budget spent or a check timed out")
            continue
        resolved, on_default, behind = (None, False, None) if found == ("unknown",) else found
        rows.append({"commit": sha, "resolved": resolved, "on_default_branch": on_default, "behind": behind})
    return rows


def named(body, notes, with_identifiers=True):
    paths, identifiers = [], []
    spans = (re.sub(r"(?::[0-9]+(?:-[0-9]+)?|#L[0-9]+(?:-L?[0-9]+)?)$", "", match.strip().removeprefix("./"))
             for match in SPAN.findall(body or ""))
    for span in dict.fromkeys(spans):
        if not span or "://" in span or span.startswith(("-", "/")) or ".." in span.split("/"):
            continue
        if PATH.fullmatch(span) and ("/" in span or span in ("Dockerfile", "Makefile")):
            paths.append(span)
        elif FILE_SUFFIX.search(span):
            continue  # A bare file name may live in any directory: it is not checked at the root.
        elif (with_identifiers and IDENTIFIER.fullmatch(span) and len(span) >= 3
              and not re.fullmatch(r"[0-9a-f]{7,40}", span)):
            identifiers.append(span)
    if len(paths) + len(identifiers) > MAX_NAMES:
        notes.append(f"only the first {MAX_NAMES} named paths and identifiers were checked")
        paths = paths[:MAX_NAMES]
        identifiers = identifiers[:MAX_NAMES - len(paths)]
    return paths, identifiers


def check_names(ctx, body, notes, with_identifiers=True):
    paths, identifiers = named(body, notes, with_identifiers)
    path_rows = []
    # One budgeted check, like a cited commit or an identifier: a sweep names paths in issue after issue.
    existing = ctx.git.check(("paths", tuple(paths)), lambda: ctx.git.exists(paths)) if paths else []
    if existing is None:
        notes.append("the named paths were not checked: Git check budget spent or Git did not answer")
        paths, existing = [], []
    if paths:
        for path, exists in zip(paths, existing):
            path_rows.append({"path": path.rstrip("/") or path, "exists": exists,
                              "in_history": True if exists else ctx.git.in_history(path)})
    identifier_rows = [{"name": name, "exists": ctx.git.has_identifier(name)} for name in identifiers]
    if any(row["in_history"] is None for row in path_rows):
        notes.append("the history of some missing paths is beyond the scanned commits")
    if any(row["exists"] is None for row in identifier_rows):
        notes.append("some identifiers were not checked: Git check budget spent or a check timed out")
    return path_rows, identifier_rows


def candidates(ctx, target, notes):
    own = tokens(target.get("title"))
    if not own:
        return []
    scored = []
    sharing = set()
    for word in own:
        sharing.update(ctx.by_token.get(word, ()))
    for kind, number, row, theirs in (ctx.titles[index] for index in sharing):
        if kind == "issue" and number == target["number"]:
            continue
        overlap = len(own & theirs)
        if overlap:
            scored.append((-overlap / len(own | theirs), kind, number, row))
    scored.sort(key=lambda item: item[:3])
    # Only the leading scores are compared character by character, to order titles that share as many words.
    lead = scored[:CANDIDATES * 4]
    title = (target.get("title") or "").lower()
    lead.sort(key=lambda item: (item[0], -difflib.SequenceMatcher(None, title, (item[3].get("title") or "").lower())
                                .ratio(), item[1], item[2]))
    ranked = lead + scored[CANDIDATES * 4:]
    picked = []
    for start in range(0, len(ranked), CANDIDATES):
        if len(picked) == CANDIDATES:
            break
        chunk = ranked[start:start + CANDIDATES]
        if ctx.project.provider == "gitlab":
            # An issue that is not shown is left out silently, whatever the reason, so none is told apart.
            ctx.read([number for _, kind, number, _ in chunk if kind == "issue"])
        for score, kind, number, row in chunk:
            if len(picked) == CANDIDATES:
                break
            if kind == "issue" and not ctx.visible(number):
                continue
            shown = (ctx.known.get(number) or row) if kind == "issue" else row
            picked.append({"kind": kind, "number": number, "state": state_of(shown), "title": clean(shown.get("title")),
                           "score": round(-score, 3)})
    return picked


def facts(ctx, target, with_identifiers=True):
    """Everything review-triage reports about one issue it may show. A sweep leaves identifiers out: each one is a
    search of the whole tree, and no flag depends on them."""
    notes = []
    number, body = target["number"], target.get("body") or ""
    linked = linked_changes(ctx, number)
    named_by = ctx.commit_links.get(number, [])
    commits = [{"sha": sha, "subject": clean(joined(first)), "relation": how, "reverted": sha in ctx.git.reverted}
               for sha, first, how in named_by]
    # The forge reads first: Git searches of a large tree can spend the run's budget, and a read past it ends the run.
    shown = mentions(ctx, target, notes)
    similar = candidates(ctx, target, notes)
    cited = cited_commits(ctx, body, notes)
    paths, identifiers = check_names(ctx, body, notes, with_identifiers)
    explained = set()
    for row in [*linked, *(row for row in shown if row.get("kind") == "change")]:
        if row["number"] in ctx.git.untied and row["number"] not in explained:
            explained.add(row["number"])
            notes.append(f"change {ctx.change_ref(row['number'])} merged into another branch has a default-branch "
                         "commit ending in its number that local Git does not show to be its squash: no merge commit "
                         "is shown for it")
    delivered = []
    for row in linked if not ctx.git.revert_capped else []:
        if row["relation"] == "closes" and not row["reverted"] and (
                row["merge_commit"] is not None or ctx.on_default(ctx.changes[row["number"]])):
            delivered.append(f"change {ctx.change_ref(row['number'])} (merged into {row['base'] or 'its base'}) closes it")
    if not ctx.git.revert_capped:
        # Unfollowed reverted merges may have undone any fix: the evidence is listed, but nothing is flagged.
        delivered += [f"commit {row['sha'][:12]} on the default branch closes it" for row in commits
                      if row["relation"] == "closes" and not row["reverted"]]
    if ctx.git.branch is None or ctx.git.log_capped:
        delivered = []  # The run's notes say why.
    if any(row["relation"] == "closes" and row["reverted"] for row in commits + linked):
        # A closing commit or change that was reverted may be the very fix listed elsewhere (a rebase merge leaves no
        # merge commit to tie them): with a reverted fix in the evidence, nothing is flagged.
        delivered = []
    # This cut raises no stale flag: removed paths, cited commits off the default branch and how far behind they are
    # are evidence only, since a rename, a rebase merge or an issue that asked for the removal all look the same.
    return {
        "number": number, "title": clean(target.get("title")), "state": state_of(target),
        "delivered": bool(delivered), "evidence": {"delivered": delivered},
        "linked_changes": linked, "commits": commits[:MAX_COMMITS], "commits_total": len(commits),
        "mentions": shown,
        "cited_commits": cited, "paths": paths, "identifiers": identifiers,
        "candidates": similar, "incomplete": list(dict.fromkeys(notes)),
    }


def report_issue(project, number, forge, deadline=None):
    ctx = Context(project, forge, deadline)
    ctx.read([number])
    target = ctx.known.get(number)
    if target is None and project.provider == "github":
        target = ctx.issues.get(number)  # GitHub has no confidential issues: a failed read falls back to the listing
    # One answer for a confidential issue, a pull request, a number that is not an issue and a read that failed: only
    # an existing issue's read can be slow enough to fail, so a separate answer for that would hint at a hidden one.
    if (target is None or (project.provider == "gitlab" and target.get("confidential"))
            or (project.provider == "github" and number in ctx.changes)):
        raise TriageError(f"#{number} cannot be reported as an issue of {project.slug}: it is not one, "
                          "or it could not be read")
    report = facts(ctx, target)
    report["incomplete"] = ctx.notes + report["incomplete"] + ctx.run_notes()
    report["head"], report["branch"], report["branch_source"] = ctx.git.head, ctx.branch(), ctx.git.branch_source
    return report


def sweep(project, forge, deadline=None):
    ctx = Context(project, forge, deadline)
    open_numbers = sorted(n for n, row in ctx.issues.items() if state_of(row) == "open")
    unread = skipped = failed = 0
    notes = list(ctx.notes)
    if project.provider == "gitlab":
        # The listing carries no confidential flag, so an open issue is read before it is shown or counted.
        try:
            unread = ctx.read(open_numbers)
        except DeadlineError:
            unread = sum(n not in ctx.known for n in open_numbers)
            notes.append("the run's time budget was spent reading issues")
        except (TriageError, source.ReviewError) as exc:
            unread = sum(n not in ctx.known for n in open_numbers)
            notes.append(f"reading open issues stopped: {clean(exc, 200)}")
        targets = []
        for n in open_numbers:
            if n not in ctx.known:
                continue
            row = ctx.known[n]
            if row is None:
                failed += 1
            elif row.get("confidential"):
                skipped += 1
            elif state_of(row) == "open":
                targets.append(row)
        if unread:
            notes.append(f"{unread} listed open issues were not checked; they are not counted and may include "
                         "confidential issues")
        if failed:
            notes.append(f"{failed} listed open issues could not be read; they are not counted")
    else:
        targets = [ctx.issues[n] for n in open_numbers]
    rows = []
    for index, target in enumerate(targets):
        try:
            remaining(deadline, 1)
            rows.append(facts(ctx, target, with_identifiers=False))
        except DeadlineError as exc:
            notes.append(f"{len(targets) - index} open issues were not reported: {exc}")
            break
        except (TriageError, source.ReviewError) as exc:
            # One issue's failure, such as a call past its own time limit, leaves the others to report.
            notes.append(f"#{target['number']} could not be reported: {clean(exc, 200)}")
    notes += ctx.run_notes()
    complete = not notes and not any(row["incomplete"] for row in rows)
    return {"project": project.slug, "head": ctx.git.head, "branch": ctx.branch(),
            "branch_source": ctx.git.branch_source,
            "open_issues": len(targets),
            "reported": len(rows), "skipped_confidential": skipped, "unread": unread + failed, "complete": complete,
            "incomplete": notes, "issues": rows}


def flags(row):
    return "delivered?" if row["delivered"] else "-"


def render_issue(report, provider):
    ref = "!" if provider == "gitlab" else "#"

    def checked(value, yes, no):
        return "not checked" if value is None else yes if value else no

    lines = [f"Issue #{report['number']} {report['title']} ({report['state']}) at {report['head'][:12]}"
             f" ({report['branch'] or 'branch unknown'})",
             f"flags: {flags(report)}"]
    lines += [f"  delivered? {line}" for line in report["evidence"]["delivered"]]
    sections = (
        ("linked merged changes", [f"{ref}{row['number']} {row['relation']}, into {row['base'] or '?'}, merge commit "
                                   f"{(row['merge_commit'] or 'not found in local Git')[:12]}"
                                   + (", reverted" if row["reverted"] else "")
                                   for row in report["linked_changes"]]),
        ("commits naming it", [f"{row['sha'][:12]} {row['relation']}{' (reverted)' if row['reverted'] else ''}: "
                               f"{row['subject']}" for row in report["commits"]]
         + ([f"and {report['commits_total'] - len(report['commits'])} older"]
            if report["commits_total"] > len(report["commits"]) else [])),
        ("references", [f"{ref if row['kind'] == 'change' else '#'}{row['number']} {row['state']}"
                        + (f", merge commit {(row['merge_commit'] or 'not found in local Git')[:12]}"
                           if "merge_commit" in row else "") for row in report["mentions"]]),
        ("cited commits", [f"{row['commit'][:12]} " + ("not in local Git" if row["resolved"] is None else
                           f"{row['behind']} commits behind" if row["on_default_branch"] else "not on the default branch")
                           for row in report["cited_commits"]]),
        ("paths", [f"{row['path']} " + ("exists" if row["exists"] else
                                        "removed since" if row["in_history"] else
                                        "never touched by the scanned commits" if row["in_history"] is False else
                                        "history unknown")
                   for row in report["paths"]]),
        ("identifiers", [f"{row['name']} " + checked(row["exists"], "found", "not found")
                         for row in report["identifiers"]]),
        ("closest titles", [f"{ref if row['kind'] == 'change' else '#'}{row['number']} ({row['state']}, {row['score']})"
                            f" {row['title']}" for row in report["candidates"]]),
        ("incomplete", report["incomplete"]),
    )
    for title, rows in sections:
        lines.append(f"{title}: " + ("none" if not rows else ""))
        lines += [f"  {line}" for line in rows]
    return "\n".join(lines)


def render_sweep(report):
    lines = [f"{clean(report['project'])} at {report['head'][:12]}: {report['open_issues']} open issues, "
             f"{report['reported']} reported, {report['skipped_confidential']} confidential skipped, "
             f"{report['unread']} not read"]
    lines += [f"incomplete: {note}" for note in report["incomplete"]]
    for row in report["issues"]:
        evidence = "; ".join(row["evidence"]["delivered"])
        lines.append(f"#{row['number']} {flags(row)} {row['title']}" + (f" -- {evidence}" if evidence else "")
                     + (" [incomplete]" if row["incomplete"] else ""))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="review-triage", description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--issue", metavar="[HOST/]OWNER/REPO#N", help="Report on one issue of a configured project")
    mode.add_argument("--sweep", metavar="[HOST/]OWNER/REPO", help="Report on every open issue of a configured project")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args(argv)
    state = state_dir().resolve()
    try:
        # Forge settings and credentials only: no provider key is loaded.
        apply_saved_setup(state, sync_only=True)
        # Without saved projects load_config would prompt or migrate a legacy file; this command only reads.
        if "REVIEW_PROJECTS" not in os.environ and not (state / "projects.json").exists():
            raise ValueError("No configured projects: run cursor-review-setup or set REVIEW_PROJECTS")
        projects = load_config(state)
    except (OSError, ValueError) as exc:
        print(f"review-triage: {clean(exc, 400)}", file=sys.stderr)
        return 1
    address, _, number = args.issue.rpartition("#") if args.issue else (args.sweep, "", "")
    # OWNER/REPO, or HOST[/PATH]/OWNER/REPO to choose among projects of that name on different forge hosts.
    matches = [p for p in projects.values()
               if address.casefold() in (p.slug.casefold(), p.url.removeprefix("https://").casefold())]
    if len(matches) > 1:
        print(f"review-triage: {clean(address, 200)} names more than one configured project; "
              "add its host, as in github.com/OWNER/REPO", file=sys.stderr)
        return 2
    project = matches[0] if matches else None
    if project is None or (args.issue and not re.fullmatch(r"[1-9][0-9]{0,8}", number)):
        print("review-triage: use a [HOST/]OWNER/REPO[#N] address from the configured review projects", file=sys.stderr)
        return 2
    deadline = time.monotonic() + RUN_SECONDS
    try:
        with forge_credentials({project.key: project}):
            forge = Forge(project, deadline=deadline)
            if args.issue:
                report = report_issue(project, int(number), forge, deadline)
                text = render_issue(report, project.provider)
            else:
                report = sweep(project, forge, deadline)
                text = render_sweep(report)
    except (TriageError, source.ReviewError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"review-triage: {clean(exc, 400)}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=True) if args.json else text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
