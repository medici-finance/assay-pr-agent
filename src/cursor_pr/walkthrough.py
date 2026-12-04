"""Suggested reading order: a walkthrough of a change made from its diff alone, at zero model tokens.

Each hunk of the patch is one atom, with an ID that the same head and patch always give it. The atoms of
one file form one step, so an import stays with the code that needs it. Steps are ordered so that a
file comes after the changed files whose definitions it uses: schema and logic first, then the tests
that exercise them, then configuration and documentation. Lockfiles, generated code, fixtures and
licence texts are folded into one step that is counted, not ordered. Every changed line of every
patch the forge sent is in exactly one step, and a file without a patch is named as such.

The plan is made from a `StoryInput`: the change's files and patches bound to its base and head commits,
with the review's coverage of the change and the checks it ran at the head, under one version. The same
input gives the same plan.

The walkthrough says where to start reading. It is not a review and never changes one: no finding,
state, exit code, check or line comment depends on it.
"""
from collections import Counter
import copy
from dataclasses import dataclass
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile
import time
import tokenize

from . import visual
from .scanners import fence, withheld
from .source import ReviewError, hunks as parsed, run, valid_sha

VERSION = "walkthrough-1"
INPUT_VERSION = 1
MODES = ("off", "auto", "always")
TITLE = "Suggested reading order"
# The kinds a step is ordered by, in reading order. Every other kind is folded or follows these.
RANK = {"Schema": 0, "Logic": 1, "Tests": 2, "Config & CI": 3, "Docs": 4}
FOLDED = visual.COUNTED_ONLY
# A step's comment row names this many hunk ranges and this many files it follows; the JSON report has all.
RANGES, AFTER = 4, 3
# The JSON report keeps this many of the files a step follows, and their count.
KEPT_AFTER = 20
# Python files are read whole to tell their strings from their code. Reads that take READ_TIMEOUT seconds
# in all leave the walkthrough out.
# Each file read whole is at most MAX_READ bytes, and all files of one side at most READ_TOTAL.
MAX_READ, READ_TOTAL, READ_TIMEOUT = 200_000, 4_000_000, 30
# Over this many files to order, no walkthrough is made: a list that long is no reading order, and the
# pairwise use check must stay cheap before the review's model call.
MAX_FILES = 400
PATH = 160

# A definition on a changed line, in the common languages: def, class, func (with a Go receiver), fn,
# function, interface, struct, enum, trait, type, and a constant or variable at the start of a line.
# What follows a defined name in code and not in prose ("type annotations are", "let the caller"), so a
# changed docstring or comment line defines nothing.
CODE = r"(?=\s*(?:[(:={<\[;]|$|struct\b|interface\b|extends\b|implements\b|where\b))"
DEFINITION = re.compile(
    r"^\s*(?:(?:export|public|private|protected|internal|static|pub(?:\([^)]*\))?|async|abstract|final|default)\s+)*"
    r"(?:def|class|func|fn|function|interface|struct|enum|trait|type)\s+"
    r"(?:\([^)]*\)\s*)?([A-Za-z_$][\w$]*)" + CODE +
    # Only at the top level: an indented const/let/var is a local.
    r"|^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)" + CODE +
    # A constant, with at most a type annotation (`TIMEOUT: int = 30`), never a note (`NOTE: the x = y`).
    r"|^([A-Z][A-Z0-9_]{2,})\s*(?::\s*[\w.\[\]]+(?:\s*[|,]\s*[\w.\[\]]+)*)?\s*=(?!=)")
# A table or view a changed SQL line creates is a definition the code that queries it uses.
DDL = re.compile(r"^\s*create\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+)?(?:materialized\s+)?(?:table|view)\s+"
                 r"(?:if\s+not\s+exists\s+)?(?:[\w\"`\[\]]+\.)?[\"`\[]?([A-Za-z_]\w*)[\"`\]]?"
                 # What follows a created name in SQL and not in prose ("create table for each tenant").
                 r"(?=\s*(?:\(|;|$|as\b))", re.I)
IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
# An import names a module, which is no use of a changed file's definitions: only the names it binds are.
PY_IMPORT = re.compile(r"^\s*import\s+(.*)")
PY_FROM = re.compile(r"^\s*from\s+\S+\s+import\s+(.*)")
# Only lines that are imports in their own shape: ordinary code that holds a string keeps it as a use.
OTHER_IMPORT = re.compile(r"^\s*(?:import|#include|@import)\b|^\s*(?:pub\s+)?use\s+[\w:{]|^\s*using\s+[\w.]+\s*;"
                          # A dynamic import, a require, and the closing `} from "x"` of a multi-line import.
                          r"|\brequire\s*\(|\bimport\s*\(|\bfrom\s*[\"']")
STRING = re.compile(r"\"[^\"]*\"|'[^']*'|`[^`]*`|<[\w./-]+>")
# Names too common to say that one file uses another.
COMMON = frozenset("""main init __init__ __main__ self this cls new get set run call test setUp tearDown setup
teardown value values data name type args kwargs options config result error index item items key keys len
str int list dict string object none None True False null true false undefined
NOTE TODO FIXME HACK XXX WARNING""".split())


def atom_id(path, hunk):
    """Stable for the same patch: the file and the hunk's header ranges."""
    return (f"{path}@-{hunk.source_start},{hunk.source_length}+{hunk.target_start},{hunk.target_length}")


def atoms(f, strings=None, hunks=None):
    """The hunks of one file's patch, each with its ID, head range and its added and removed lines.

    `strings` holds, for a Python file whose whole text was read, which lines of each side start inside a
    string, as `{"head": [...], "base": [...]}`; a side that is missing is read from the hunk alone.
    `hunks` is the file's parsed patch, when the caller has it already."""
    out = []
    for hunk in parsed(f) if hunks is None else hunks:
        added = [line for line in hunk if line.is_added]
        removed = [line for line in hunk if line.is_removed]
        head = [line.target_line_no for line in added]
        # Where a removal sits: after the last head line the hunk shows before its first removed line.
        near = None
        for line in hunk:
            if line.is_removed:
                break
            if line.target_line_no is not None:
                near = line.target_line_no
        if near is None:
            # Nothing shown before it. Without context the header names the line before; otherwise the
            # hunk's first head line follows the removal, so the line before is one less.
            near = hunk.target_start if hunk.target_length == 0 else hunk.target_start - 1
        out.append({"id": atom_id(f.path, hunk), "head": [min(head), max(head)] if head else None,
                    "near": near, "added": len(added), "removed": len(removed),
                    "text": [line.value.rstrip("\r\n") for line in (*added, *removed)],
                    # The changed lines that are code, not inside a string or comment, on their own side.
                    "defines": code_lines(f.path, hunk, strings),
                    # Unchanged lines the hunk shows: a use or import there still ties the change to another file.
                    "context": [line.value.rstrip("\r\n") for line in hunk if line.is_context]})
    return out


def code_lines(path, hunk, strings=None):
    """The added and removed lines of a hunk that are code: each side is read with the lines it shows,
    or, where the whole file of that side was read, with what Python's tokenizer said of it."""
    out = []
    for changed, side, known, number in (
            (lambda line: line.is_added, lambda line: not line.is_removed, (strings or {}).get("head"),
             lambda line: line.target_line_no),
            (lambda line: line.is_removed, lambda line: not line.is_added, (strings or {}).get("base"),
             lambda line: line.source_line_no)):
        rows = [line for line in hunk if side(line)]
        texts = [line.value.rstrip("\r\n") for line in rows]
        # A `\\ No newline at end of file` marker has no line number and is no code.
        if known is not None and all(number(line) is None or 0 < number(line) <= len(known) for line in rows):
            flags = [number(line) is not None and not known[number(line) - 1] and not text.lstrip().startswith("#")
                     for line, text in zip(rows, texts, strict=True)]
        else:
            flags = defining_lines(path, texts)
        out += [line.value.rstrip("\r\n") for line, code in zip(rows, flags, strict=True) if code and changed(line)]
    return out


# A line that opens a Python block: a docstring's opening quotes follow one.
HEADER = re.compile(r"^\s*(?:async\s+)?(?:def|class|if|elif|else|for|while|with|try|except|finally|match|case)\b.*:\s*$")


def python(path):
    name = path.rsplit("/", 1)[-1].lower()
    return (name.rsplit(".", 1)[-1] if "." in name else name) in ("py", "pyi", "pyx")


def matches(lines, shown):
    """Whether a file's lines are the ones the patch shows at their line numbers."""
    return all(0 < number <= len(lines) and lines[number - 1].rstrip("\r") == value.rstrip("\r")
               for number, value in shown.items())


def string_lines(text, shown):
    """For each line of a whole Python file, whether it starts inside a string, or None.

    Python's own tokenizer reads the file from its top, so a docstring after a wrapped or commented
    header, or a hunk that begins inside a string, needs no guess. `shown` maps line numbers to the text
    the patch shows there: a file that differs from it, or that does not tokenize, gives None, and its
    hunks are read on their own as before.
    """
    lines = text.removesuffix("\n").split("\n") if text else []
    if not matches(lines, shown):
        return None
    inside, opened = [False] * len(lines), []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            name = tokenize.tok_name.get(token.type, "")
            # f-strings (3.12) and t-strings (3.14) come as a start, middles and an end; others whole.
            if name.endswith("STRING_START"):
                opened.append(token.start[0])
                continue
            if token.type == tokenize.STRING:
                first = token.start[0]
            elif name.endswith("STRING_END") and opened:
                first = opened.pop()
            else:
                continue
            for row in range(first + 1, min(token.end[0], len(lines)) + 1):
                inside[row - 1] = True
    except Exception:  # Untrusted text: whatever the tokenizer makes of it, the hunks are read on their own.
        return None
    return inside


class Unread(Exception):
    """The whole files could not be read: no walkthrough is made from fewer of them. `transient` is
    true for a read that ran out of time, which the next review may not."""

    def __init__(self, reason, transient=False):
        super().__init__(reason)
        self.transient = transient


def file_strings(f, hunks, whole):
    """`atoms`' `strings` for one Python file, from its whole text on each side that was read.

    The head is the file at the head commit and the base the file at the patch's base commit, each read
    by its commit's ID, so neither depends on a branch. Each side is used only if it is what the patch
    shows on that side and it tokenizes; a side that is not is read from its hunks alone."""
    out = {}
    for side, path, number, changed in (("head", f.path, "target_line_no", "is_added"),
                                        ("base", f.previous or f.path, "source_line_no", "is_removed")):
        text = whole.get(side, {}).get(path)
        if text is None or not any(getattr(line, changed) for hunk in hunks for line in hunk):
            continue
        shown = {getattr(line, number): line.value.rstrip("\n")
                 for hunk in hunks for line in hunk if getattr(line, changed) or line.is_context}
        if (flags := string_lines(text, shown)) is not None:
            out[side] = flags
    return out


def wanted(files, hunks):
    """The paths `read` is asked for on each side, in the files' order: the Python files whose
    definitions can order others (schema and logic), at the head for added lines and at the base (by
    their previous path) for removed ones. None of them if the change has too many files to order."""
    out, ordered = {"head": [], "base": []}, 0
    for f, patch in zip(files, hunks, strict=True):
        if f.absent or not f.patch:
            continue
        kind = visual.category(f.path, f.patch, f.status)
        if kind in FOLDED or visual.BOILERPLATE.search(f.path):
            continue
        ordered += 1
        if kind not in visual.READ or not python(f.path):
            continue
        lines = [line for hunk in patch for line in hunk]
        if any(line.is_added for line in lines):
            out["head"].append(f.path)
        if any(line.is_removed for line in lines):
            out["base"].append(f.previous or f.path)
    return out if ordered <= MAX_FILES else {"head": [], "base": []}


def reader(checkout, head, base="", base_roots=()):
    """`plan`'s `read`: whole Python files at the head commit and at the patch's base commit.

    `read(side, paths)` returns `{path: text}` for the paths it could read: `"head"` at `head` from the
    review's checkout, `"base"` at `base` from the checkout and then `base_roots`. Both are commit IDs,
    so the text never depends on a branch; nothing is fetched, and a commit or file no root holds (a
    shallow clone) gives nothing for it. Only blobs up to MAX_READ are read, and for each side no more
    than READ_TOTAL bytes in all, taken in the order asked whichever root holds them.

    A host where git is missing or cannot be executed gives nothing; any other failure to start it (a
    process or file limit) raises. A root with its own `.git` is a
    repository: any failure git reports there (a refusal such as `safe.directory`, a corrupt repository)
    raises. Any other root is one only if git's own discovery finds a repository; when it does not or is
    refused there, that root gives nothing. Reads that together take more than READ_TIMEOUT seconds
    raise. A raise leaves the walkthrough out rather than made from fewer files. Nothing depends on the
    wording of git's messages.
    """
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    deadline = []  # Set at the first read: a review that makes no walkthrough reads nothing.

    def git(root, data, *args):
        deadline[:] = deadline or [time.monotonic() + READ_TIMEOUT]
        remaining = deadline[0] - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("git", READ_TIMEOUT)
        return run(["git", "-C", str(root), *args], data=data, timeout=remaining, env=env)

    def repository(root):
        # A root with its own `.git` is a repository: whatever git then fails at is raised. Anywhere
        # else git's own discovery decides (a parent's `.git`, GIT_DIR, ceilings, filesystem boundaries),
        # by its exit status alone, so no message is read and a refusal there reads as no repository.
        if os.path.lexists(Path(root).resolve() / ".git"):
            return True
        try:
            git(root, None, "rev-parse", "--git-dir")
            return True
        except ReviewError:  # Not found or refused there.
            return False

    def read(side, paths):
        try:
            return gather(side, paths)
        except (FileNotFoundError, PermissionError):
            # Git missing or not runnable on this host. Any other failure to start git (EAGAIN, EMFILE)
            # is raised: no walkthrough is made from fewer files.
            return {}

    def gather(side, paths):
        commit = head if side == "head" else base
        roots = [str(root) for root in ((checkout,) if side == "head" else (checkout, *base_roots)) if root]
        paths = [path for path in dict.fromkeys(paths) if "\n" not in path and "\0" not in path]
        if not valid_sha(commit) or not paths:
            return {}
        # Where each path is and how large, from the first root that holds it; then the budget, in order.
        found, left = {}, paths
        for root in dict.fromkeys(roots):
            if not left or not repository(root):
                continue
            # In a repository, a commit or path it lacks is a `missing` row.
            rows = git(root, "".join(f"{commit}:{path}\n" for path in left).encode(), "cat-file",
                       "--batch-check=%(objectname) %(objecttype) %(objectsize)").decode().split("\n")
            missing = []
            for path, row in zip(left, rows):
                parts = row.split()
                if row.endswith(" missing") or len(parts) != 3:
                    missing.append(path)
                elif parts[1] == "blob":
                    found[path] = root, parts[0], int(parts[2])
            left = missing
        chosen, used = {}, 0
        for path in paths:
            if path in found and found[path][2] <= MAX_READ and used + found[path][2] <= READ_TOTAL:
                chosen[path], used = found[path], used + found[path][2]
        out = {}
        for root in dict.fromkeys(where for where, _, _ in chosen.values()):
            here = [(path, oid) for path, (where, oid, _) in chosen.items() if where == root]
            data, position = git(root, "".join(f"{oid}\n" for _, oid in here).encode(), "cat-file", "--batch"), 0
            for path, oid in here:
                header_end = data.index(b"\n", position)
                header = data[position:header_end].split()
                if len(header) != 3:
                    position = header_end + 1  # Gone since it was found: read from the hunks alone.
                    continue
                size = int(header[2])
                blob = data[header_end + 1:header_end + 1 + size]
                position = header_end + 1 + size + 1
                if b"\0" not in blob:
                    try:
                        out[path] = blob.decode("utf8")
                    except UnicodeDecodeError:
                        pass
        return out

    # The reads are bound to these commits: a plan whose input names another head is refused.
    read.head, read.base = head, base
    return read


def defining_lines(path, lines):
    """For each line of one side of a hunk, whether it can define a name.

    Python lines inside a string that visibly opens, and whole-line `#` comments, cannot. Every other
    language is read line by line, as before: tracking its strings, comments and regular expressions
    by hand was a lexer per language, so a definition inside a block comment there still counts.
    """
    if not python(path):
        return [True] * len(lines)
    return [code and not text.lstrip().startswith("#") for text, code in zip(lines, python_scan(lines), strict=True)]


# What comes right before a triple quote that opens a string: an assignment, an argument, a return.
OPENS_STRING = re.compile(r"(?:[=(\[{,:]|\breturn|\byield|\bprint)\s*[rRbBuUfF]{0,2}$")


def python_scan(lines):
    """Whether each Python line starts outside a string.

    A hunk can begin inside a string it does not show, and nothing in view says so for sure. So a triple
    quote opens a string only where the opening is plain: right after a block header (a docstring), or
    after an assignment, an argument or a return on its line. Any other triple quote is taken to close a
    string out of view, and the lines around it stay code. A definition is then dropped only inside a
    string that visibly opened, never by a guess about what came before the hunk.
    """
    flags, state, previous = [], None, ""
    for text in lines:
        flags.append(state is None)
        i = 0
        while i < len(text):
            if state:
                end = text.find(state, i)
                if end < 0:
                    break
                i, state = end + 3, None
                continue
            char = text[i]
            if char == "#":
                break
            if char in "\"'":
                if text.startswith(char * 3, i):
                    before = text[:i].rstrip()
                    if (not before and HEADER.match(previous)) or OPENS_STRING.search(before):
                        state = char * 3
                    i += 3
                    continue
                i += 1
                while i < len(text) and text[i] != char:
                    i += 2 if text[i] == "\\" else 1
            i += 1
        if text.strip():
            previous = text
    return flags


def used(text):
    """The part of a line whose names can be uses: an import line keeps only the names it binds."""
    if match := PY_FROM.match(text):
        return match.group(1)
    if not OTHER_IMPORT.search(text):
        return text
    # Module paths written as strings (JavaScript, Go, C) are no uses.
    text = STRING.sub(" ", text)
    if match := re.match(r"^\s*(?:pub\s+)?use\s+(.*)", text):
        # Rust `use a::b::c;` and `use a::{b, c};` bind what follows the last `::`.
        return match.group(1).rsplit("::", 1)[-1]
    if match := re.match(r"^\s*(?:import|using)\s+(?:static\s+)?([\w.]+)\s*(;)?\s*(?://.*)?$", text):
        # Java and C# (with `;`) and Kotlin, Scala or Swift (a capitalized last segment) bind the last
        # segment of the path. Python's `import a.b` binds only the module, so it falls through.
        last = match.group(1).rsplit(".", 1)[-1]
        if match.group(2) or ("." in match.group(1) and last[:1].isupper()):
            return last
    if match := PY_IMPORT.match(text):
        if not re.search(r"[{}*]|\bfrom\b", match.group(1)):
            # Python `import a.b as c` binds c; `import a.b` binds only the module.
            return " ".join(re.findall(r"\bas\s+([A-Za-z_]\w*)", match.group(1)))
    return text


def symbols(lines):
    names = set()
    for text in lines:
        if match := DDL.match(text):
            if len(match.group(1)) >= 3 and match.group(1) not in COMMON:
                names.add(match.group(1))
            continue
        if match := DEFINITION.match(text):
            name = next(group for group in match.groups() if group)
            # A test function or class is not something other files use; `Testimonial` or `TESTNET_URL` is.
            if len(name) >= 3 and name not in COMMON and not re.match(r"test_|test[A-Z]|Test[A-Z_]|test$", name):
                names.add(name)
    return names


@dataclass(frozen=True)
class StoryInput:
    """What a walkthrough is made from: the change and what the review knows of it, under one version.

    `files` are the change's files with their patches. `head` is the commit the input is bound to: a plan
    whose input names another head than the one its whole files are read at is refused. `base` names the
    change's base commit as the forge reports it, the target branch's tip, or nothing when none was read.
    It is recorded, not checked, and it is not the commit the patch was made against: whole files are read
    at the patch's own base commit, which differs once the target has moved on. `base` is not always a SHA.
    `coverage` is the review's coverage of the change in its report's groups, each a sorted list of paths:
    `shown` (the files its passes showed, whose count the report keeps as `coverage.reviewed`), `degraded`
    (skipped for the token budget), `failed` (a pass failed on them), `not_reviewable` (no text to show) and
    `omitted` (outside the review). `evidence` holds the checks the review ran at the head, one row each
    (tool, file, state, finding count and, where it could not check, the reason), under `checks`: at most
    KEPT_CHECKS of them, with those left out counted in `omitted`. The review packet carries no test
    results, so `tests` is there and empty, never absent. Both are recorded on the walkthrough as they were
    read, the check rows sorted and at most `KEPT_CHECKS` of them kept, and change no step.
    """
    version: int
    head: str
    base: str
    files: tuple
    coverage: dict
    evidence: dict


EMPTY_COVERAGE = {"shown": [], "degraded": [], "failed": [], "not_reviewable": [], "omitted": []}
# Static checks come from CI-reported tool and path pairs, which a large change can hold thousands of.
KEPT_CHECKS = 500


def coverage_of(report, shown=()):
    """The review's coverage of the change from its report, in the report's own groups, each a sorted list.

    `shown` is the files its passes showed: the report keeps only their count, so the review hands them over."""
    return {"shown": sorted(shown), "failed": sorted(report.get("failed_coverage") or ()),
            **{key: sorted(report.get(key) or ()) for key in ("degraded", "not_reviewable", "omitted")}}


def evidence_of(report):
    """The checks the review ran at the head, from its report: `checks` and `static_checks`, one compact row each.

    The packet carries no test results, so `tests` is there and empty. Where a check could not run, its
    reason is kept; its findings are counted, not copied: the report has them. A row that is not a dict
    is skipped, and the rows are sorted by their tool and path as text, so a malformed one drops no
    walkthrough. At most KEPT_CHECKS rows are kept; the rest are counted in `omitted`.
    """
    rows = []
    for check in [*(report.get("checks") or ()), *(report.get("static_checks") or ())]:
        if not isinstance(check, dict):
            continue
        # A count only of a list: anything else says nothing.
        findings = check.get("findings")
        row = {"tool": check.get("tool"), "path": check.get("path"), "state": check.get("state"),
               "findings": len(findings) if isinstance(findings, list) else 0}
        for key in ("source", "reason"):
            if check.get(key):
                row[key] = check[key]
        rows.append(row)
    rows.sort(key=lambda row: (str(row["tool"] or ""), str(row["path"] or ""), str(row.get("source") or ""), str(row.get("state") or "")))
    return {"checks": rows[:KEPT_CHECKS], "omitted": len(rows[KEPT_CHECKS:]), "tests": []}


def story_input(files, head, base="", *, coverage=None, evidence=None):
    """The versioned input of a plan: the change's `files`, the `head` it is bound to and the `base` the
    change reports (its target's tip, not necessarily the patch's base commit), with the review's
    `coverage` and `evidence` as `coverage_of` and `evidence_of` read them from its report, or both empty
    when the plan is made outside a review. The same arguments give the same input. Both are copied as the
    input is made, so a list the report still holds cannot change an input after it is built."""
    return StoryInput(INPUT_VERSION, head, base, tuple(files),
                      copy.deepcopy(coverage) if coverage is not None else coverage_of({}),
                      copy.deepcopy(evidence) if evidence is not None else evidence_of({}))


def plan(packet, read=None):
    """The deterministic walkthrough of a change from its story input: steps in reading order, and its
    line accounting.

    The input's version must be the one this build reads, its head a commit, and, when `read` is one of
    `reader`'s, the head it reads at: anything else is refused with `ValueError`, as a plan that cannot place
    every line is, and the review goes on without a walkthrough. The input's coverage and evidence are
    recorded on the walkthrough as they were read: the check rows sorted by tool and path, and
    at most `KEPT_CHECKS` of them kept.

    `read(side, paths)` returns `{path: text}` for changed Python files read whole at the head
    (`"head"`) or at the patch's base commit (`"base"`), to tell their strings from their code. A side it
    does not return is read from its hunks alone. It is asked once per side, so the plan depends on the
    patch and those files only. If it fails, `Unread` is raised: no walkthrough is made from fewer files."""
    if packet.version != INPUT_VERSION:
        raise ValueError(f"Unsupported story input version: {packet.version}")
    if not valid_sha(packet.head):
        raise ValueError("The story input is bound to no head commit")
    if read is not None and getattr(read, "head", packet.head) != packet.head:
        raise ValueError("The story input's head is not the head its files are read at")
    files, head, base = packet.files, packet.head, packet.base
    steps, folded, unavailable, unchanged, texts, shown, definers = [], [], [], [], {}, {}, {}
    # Each patch is parsed once, for its atoms and its string flags alike. Kept by position: a type change
    # can send a deleted and an added patch for one path.
    hunks = [list(parsed(f)) if f.patch and not f.absent else [] for f in files]
    paths = wanted(files, hunks) if read else {"head": [], "base": []}
    try:
        whole = {side: read(side, names) if names else {} for side, names in paths.items()}
    except Exception as err:
        # The error's own text (git's stderr, already redacted by `run`) says what to fix.
        raise Unread(f"{type(err).__name__}: {str(err)[:300]}", isinstance(err, subprocess.TimeoutExpired)) from err
    for index, f in enumerate(files):
        kind = visual.category(f.path, f.patch, f.status)
        if f.absent:
            # No patch from the forge: nothing to place, so it is named rather than counted.
            unavailable.append({"path": f.path, "deleted": visual.gone(f.status), "no_text": f.known_no_text})
            continue
        if not f.patch:
            # Sent with no changed line: a rename, a mode change or an empty file.
            unchanged.append({"path": f.path, "previous": f.previous or "", "status": f.status})
            continue
        pieces = atoms(f, file_strings(f, hunks[index], whole) if read else None, hunks[index])
        row = {"path": f.path, "kind": kind, "deleted": visual.gone(f.status), "previous": f.previous or "",
               "added": sum(atom["added"] for atom in pieces), "removed": sum(atom["removed"] for atom in pieces),
               "hunks": [{key: atom[key] for key in ("id", "head", "near", "added", "removed")} for atom in pieces]}
        texts[f.path] = [text for atom in pieces for text in atom["text"]]
        definers[f.path] = [text for atom in pieces for text in atom["defines"]]
        shown[f.path] = texts[f.path] + [text for atom in pieces for text in atom["context"]]
        if kind in FOLDED or visual.BOILERPLATE.search(f.path):
            folded.append(row)
        else:
            steps.append(row)
    # A file comes after a changed file whose definitions it uses. Module names on import lines are not
    # read: `from email.utils` or `import logging` names a library as often as a changed file, and the
    # names an import brings in are uses of their own.
    if len(steps) > MAX_FILES:
        raise ValueError(f"Over {MAX_FILES} files to order")
    # Only schema and logic define what others use, and only they and the tests are ordered by use. A
    # name defined in more than one changed file (each route's `router`, each class's `to_dict`) says
    # nothing about which comes first, so only a name one file defines can order another after it.
    defined = {row["path"]: symbols(definers[row["path"]]) for row in steps if row["kind"] in visual.READ}
    owners = Counter(name for names in defined.values() for name in names)
    defined = {path: {name for name in names if owners[name] == 1} for path, names in defined.items()}
    # Definitions come from changed lines only; uses from every line a hunk shows.
    words = {row["path"]: set(IDENTIFIER.findall("\n".join(used(text) for text in shown[row["path"]]))) for row in steps}
    after = {row["path"]: [] for row in steps}
    for row in steps:
        if row["kind"] not in visual.READ | {"Tests"}:
            continue
        for other, names in defined.items():
            if other != row["path"] and names & words[row["path"]]:
                after[row["path"]].append(other)
    for row in steps:
        row["after"] = sorted(after[row["path"]])
    ordered = order(steps)
    read_paths = {row["path"] for row in ordered if row["kind"] in visual.READ | {"Tests"}}
    edges = sum(1 for row in ordered if row["path"] in read_paths for other in row["after"] if other in read_paths)
    for row in ordered:
        # Ordered by every edge; the report keeps a bounded list and the count.
        row["after_count"] = len(row["after"])
        row["after"] = row["after"][:KEPT_AFTER]
    accounted = sum(row["added"] + row["removed"] for row in [*ordered, *folded])
    expected = sum(added + removed for added, removed, _ in (visual.counts(f) for f in files))
    ids = [hunk["id"] for row in [*ordered, *folded] for hunk in row["hunks"]]
    if accounted != expected or len(ids) != len(set(ids)):
        raise ValueError("The walkthrough did not place every changed line exactly once")
    # Grouped files are listed by path, so the forge's file order never changes the comment.
    for group in (folded, unavailable, unchanged):
        group.sort(key=lambda row: row["path"])
    return {"version": VERSION, "input_version": packet.version, "head": head, "base": base, "steps": ordered,
            "folded": folded, "unavailable": unavailable, "unchanged": unchanged, "lines": accounted,
            "files": len(files), "coverage": copy.deepcopy(packet.coverage), "evidence": copy.deepcopy(packet.evidence),
            # Worth showing unasked: at least two files to read, and one of them builds on another.
            "meaningful": len(read_paths) >= 2 and edges > 0}


def order(steps):
    """Kahn's order over `after`, the earliest kind and path first.

    The earliest kind still waiting goes first, rather than letting configuration or documentation
    that waits on nothing come before it. When none of it is ready, a cycle is broken at the first
    path whose remaining waits are all on its own cycle, so a file that only uses a member of a cycle
    still follows it. The cycles are found once, so a break costs no search.
    """
    def priority(row):
        return RANK.get(row["kind"], len(RANK)), row["path"]

    rank = {row["path"]: priority(row)[0] for row in steps}
    # Only a file of the same or an earlier kind holds a file back; a later kind is read later anyway,
    # and the report still lists the edge.
    waiting = {row["path"]: {other for other in row["after"] if rank[other] <= rank[row["path"]]} for row in steps}
    remaining = sorted(steps, key=priority)
    component = components(waiting)
    sizes = Counter(component.values())
    out = []
    while remaining:
        earliest = priority(remaining[0])[0]
        ready = [row for row in remaining if not waiting[row["path"]] and priority(row)[0] <= earliest]
        if ready:
            chosen = ready[0]
        else:
            same = [row for row in remaining if priority(row)[0] == earliest]
            on_cycle = [row for row in same if sizes[component[row["path"]]] > 1]
            # Prefer a file whose every wait is on its own cycle, so only a cycle edge is broken.
            chosen = next((row for row in on_cycle
                           if all(component[other] == component[row["path"]] for other in waiting[row["path"]])),
                          (on_cycle or same)[0])
        out.append(chosen)
        remaining.remove(chosen)
        for path in waiting:
            waiting[path].discard(chosen["path"])
    return out


def components(waiting):
    """The strongly connected component of each file of a wait graph (Kosaraju, iterative)."""
    finished, seen = [], set()
    for start in sorted(waiting):
        if start in seen:
            continue
        seen.add(start)
        stack = [(start, iter(sorted(waiting[start])))]
        while stack:
            node, edges = stack[-1]
            for other in edges:
                if other not in seen:
                    seen.add(other)
                    stack.append((other, iter(sorted(waiting[other]))))
                    break
            else:
                stack.pop()
                finished.append(node)
    reverse = {path: [] for path in waiting}
    for path, others in waiting.items():
        for other in others:
            reverse[other].append(path)
    component = {}
    for start in reversed(finished):
        if start in component:
            continue
        component[start] = start
        stack = [start]
        while stack:
            for other in reverse[stack.pop()]:
                if other not in component:
                    component[other] = start
                    stack.append(other)
    return component


def decide(mode, walkthrough, marker_head, head):
    """Whether the walkthrough is shown on this review: the first regular review of a change only.

    A repeat at the head it was first posted for shows it again, so the comment is the same and the
    forge deduplication recognises it.
    """
    if mode not in ("auto", "always") or walkthrough is None:
        return False
    if marker_head is not None and marker_head != head:
        return False
    if not walkthrough["steps"]:
        return False  # Folded files alone are no reading order.
    return mode == "always" or walkthrough["meaningful"]


def marker(state, project, number):
    key = hashlib.sha256(json.dumps([project.key, int(number)]).encode()).hexdigest()
    return Path(state) / "walkthroughs" / key


def first_head(state, project, number):
    """The head the change's first regular review was posted at, or None before one was."""
    try:
        value = marker(state, project, number).read_text().strip()
    except FileNotFoundError:
        return None
    except OSError as err:
        # Unreadable: the review is not known to be the first, so no walkthrough is offered.
        print(f"cursor-review: could not read the walkthrough record: {type(err).__name__}", file=sys.stderr)
        return ""
    # An empty record is one a crash cut short before its head was written: there is no record.
    return value or None


def remember(state, project, number, head):
    """Record the change's first posted regular review. An existing record is never replaced.

    Writers take one lock, so only one decides whether a record exists. The record is written whole
    under another name and renamed into place, which needs no hard links: a reader sees no record or
    the whole one, never a partial or empty file.
    """
    path = marker(state, project, number)
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(path.parent / ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if path.stat().st_size:
                    return  # Another review recorded the first head.
            except FileNotFoundError:
                pass
            # An empty record (left by an older build's crash) is replaced like a missing one.
            with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".pending-", delete=False) as out:
                temporary = out.name
                out.write(head + "\n")
            os.replace(temporary, path)
            temporary = None
    except OSError as err:
        print(f"cursor-review: could not record the walkthrough: {type(err).__name__}", file=sys.stderr)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def shown_path(path):
    """A path quoted as code, or a placeholder where the forge helper would refuse the whole comment."""
    return "a path withheld from this comment" if withheld(path) else fence(path, PATH)


def lines_of(count):
    return f"{count:,} line" + ("" if count == 1 else "s")


def labelled(row):
    return all(hunk["head"] is not None for hunk in row["hunks"])


def ranges(row):
    """The hunks' places. With a removal among them each span names its kind; otherwise the row's label does."""
    plain = labelled(row)
    spans = []
    for hunk in row["hunks"]:
        if hunk["head"] is None:
            spans.append(f"removed after head line {hunk['near']}" if hunk["near"] else "removed at the top")
        else:
            start, end = hunk["head"]
            where = str(start) if start == end else f"{start}–{end}"
            spans.append(where if plain else f"head line{'' if start == end else 's'} {where}")
    text = ", ".join(spans[:RANGES])
    extra = len(spans) - RANGES
    return text + (f" +{extra} more hunk{'' if extra == 1 else 's'}" if extra > 0 else "")


def step_row(position, row, unreviewed):
    text = f"{position}. {shown_path(row['path'])} ({row['kind']}) +{row['added']} −{row['removed']}"
    single = len(row["hunks"]) == 1 and row["hunks"][0]["head"] is not None and len(set(row["hunks"][0]["head"])) == 1
    label = f"head line{'' if single else 's'} " if labelled(row) else ""
    text += " · deleted" if row["deleted"] else f" · {label}{ranges(row)}"
    if row["after"]:
        verb = "exercises" if row["kind"] == "Tests" else "uses"
        names = ", ".join(shown_path(path) for path in row["after"][:AFTER])
        total = row.get("after_count", len(row["after"]))
        text += f" · {verb} {names}" + (f" +{total - AFTER} more" if total > AFTER else "")
    if row["path"] in unreviewed:
        text += " · not reviewed by the model"
    return text


def rows(walkthrough, unreviewed=frozenset()):
    """The section's rows after its opening: steps, folded files, files without a patch, then the accounting."""
    steps = [step_row(position, row, unreviewed) for position, row in enumerate(walkthrough["steps"], 1)]
    tail = []
    if walkthrough["folded"]:
        count = sum(row["added"] + row["removed"] for row in walkthrough["folded"])
        tail.append(f"Folded, counted and not ordered ({lines_of(count)}): "
                    + ", ".join(f"{shown_path(row['path'])} +{row['added']} −{row['removed']}"
                                for row in walkthrough["folded"][:5])
                    + (f" +{len(walkthrough['folded']) - 5} more" if len(walkthrough["folded"]) > 5 else "") + ".")
    if walkthrough["unavailable"]:
        tail.append("No patch from the forge, so no lines placed: "
                    + ", ".join(shown_path(row["path"]) for row in walkthrough["unavailable"][:5])
                    + (f" +{len(walkthrough['unavailable']) - 5} more" if len(walkthrough["unavailable"]) > 5 else "")
                    + ".")
    if walkthrough.get("unchanged"):
        tail.append("No changed lines (a rename, a mode change or an empty file): "
                    + ", ".join(shown_path(row["path"]) for row in walkthrough["unchanged"][:5])
                    + (f" +{len(walkthrough['unchanged']) - 5} more" if len(walkthrough["unchanged"]) > 5 else "")
                    + ".")
    placed = walkthrough["lines"] - sum(row["added"] + row["removed"] for row in walkthrough["folded"])
    where = "in exactly one step" + (" or the folded line" if walkthrough["folded"] else "")
    tail.append(f"Each of the {lines_of(walkthrough['lines'])} changed in the patches is {where}"
                + (f" ({lines_of(placed)} in steps). " if walkthrough["folded"] else ". ")
                + "Ordered from the diff alone, without a model: by kind, and within a kind a file follows the "
                "changed files it uses unless they use each other.")
    return steps, ["", *"\n\n".join(tail).split("\n")]


def section(walkthrough, spare, unreviewed=frozenset()):
    """The collapsed section in at most `spare` bytes, with as many leading steps as fit, or nothing."""
    steps, tail = rows(walkthrough, unreviewed)
    count = len(walkthrough["steps"])
    opening = ["", f"<details><summary>{TITLE} · {count} step{'' if count == 1 else 's'}</summary>", ""]
    closing = ["", "</details>"]

    def text(lines):
        return "".join(" ".join(line.splitlines()) + "\n" for line in lines)

    def size(value):
        return len(value.encode("utf-8"))

    fixed = size(text(opening + tail + closing))
    sizes = [size(text([row])) for row in steps]
    if fixed + sum(sizes) <= spare:
        return text(opening + steps + tail + closing)
    used = fixed
    for keep, step_size in enumerate(sizes):
        left = len(steps) - keep
        notice = ["", f"{left} more step{'s' if left != 1 else ''} omitted to fit the comment; the JSON report lists them."]
        if used + step_size + size(text(notice)) > spare:
            return text(opening + steps[:keep] + notice + tail + closing) if keep else ""
        used += step_size
    return ""
