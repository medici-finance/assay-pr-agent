"""Automatic reviews that cover only what changed since the last complete one (`auto_review.scope: delta`).

A project opts in. The review still rebuilds the whole patch from the exact source and target commits;
this module only decides which of its files the model is shown. It compares each changed file's exact
Git identity (modes and object IDs on both sides of the merge base) with the one recorded by the last
complete automatic review of the change:

- every file identical: no content changed (a clean rebase, for example), so the earlier result carries
  over and no model is called;
- the earlier head is an ancestor of the new one and the base did not move under the change's files:
  only the files whose identity changed are reviewed, and the earlier findings on the others carry over;
- otherwise, or when anything cannot be read: a full review, with the reason stated.

Only immutable commits are compared. Nothing here calls a model or writes to a forge.
"""
from datetime import datetime, timezone
import json
import time

from .review_rules import RULE_FILE, is_rule_file
from .scanners import fence
from .source import ReviewError, unnamed_path, valid_sha

SCHEMA = """CREATE TABLE IF NOT EXISTS automatic_review_baselines (
    project TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, target TEXT NOT NULL,
    merge_base TEXT NOT NULL, tier TEXT NOT NULL, files TEXT NOT NULL, findings TEXT NOT NULL,
    recorded REAL NOT NULL, PRIMARY KEY(project, number))"""
# Findings a baseline can carry. A review with more is not recorded, so the next one is full.
MAX_CARRIED_FINDINGS = 24
# Unchanged files listed by name in the comment; the rest are counted.
LISTED_FILES = 10
RULE_PATHSPECS = (f":(top,literal){RULE_FILE}", f":(top,glob)**/{RULE_FILE}")
# A finding past the earlier review's cap keeps that place when carried: the cap is the line-comment budget,
# and the earlier review already gave its capped findings their line comments.
FINDING_FIELDS = ("path", "line", "end_line", "title", "message", "severity", "verification_status",
                  "evidence", "carried_from", "beyond_cap")


def short(sha):
    return sha[:12]


def fingerprints(read_git, base, head):
    """{path: exact identity of the file's change from base to head}: both modes, both object IDs, the status."""
    raw = read_git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", "--raw", "-z",
                   "--no-abbrev", "--ignore-submodules=none", base, head, "--")
    fields = raw.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise ReviewError("Automatic review could not read the change's file identities")
    result = {}
    for meta, raw_path in zip(fields[0::2], fields[1::2]):
        if not meta.startswith(b":"):
            raise ReviewError("Automatic review could not read the change's file identities")
        result[listed_name(raw_path)] = meta[1:].decode("ascii", "replace")
    return result


def listed_name(raw_path):
    """A path as the review lists it, so names read by different Git commands compare equal."""
    try:
        return raw_path.decode("utf8")
    except UnicodeDecodeError:
        return unnamed_path(raw_path)


def renderable(finding):
    """A stored finding the comment can show: the fields it reads, of the types it reads them as."""
    return (isinstance(finding, dict) and all(isinstance(finding.get(key), str) for key in ("path", "title", "message"))
            and all(type(finding.get(key)) is int for key in ("line", "end_line"))
            and ("carried_from" not in finding or valid_sha(finding["carried_from"])))


def load(db, project, number):
    db.execute(SCHEMA)
    row = db.execute("""SELECT head, target, merge_base, tier, files, findings, recorded
        FROM automatic_review_baselines WHERE project=? AND number=?""", (project, number)).fetchone()
    if row is None:
        return None
    try:
        files, findings = json.loads(row[4]), json.loads(row[5])
    except ValueError:
        return None
    if not (isinstance(files, dict) and isinstance(findings, list) and all(map(valid_sha, row[:3]))
            and isinstance(row[3], str) and type(row[6]) in (int, float)
            and all(isinstance(value, str) for value in files.values())
            and all(map(renderable, findings))):
        return None
    try:
        when(row[6])  # A time the comment cannot show makes the record unusable, not the publication.
    except (OverflowError, OSError, ValueError):
        return None
    return dict(head=row[0], target=row[1], merge_base=row[2], tier=row[3], files=files, findings=findings,
                recorded=row[6])


def reviewer(tier, provider, model, version):
    """What produced a review's findings: carried findings must come from the same depth, provider, model and build."""
    return json.dumps([tier, provider, model, version])


def record(db, project, number, candidate, findings):
    db.execute(SCHEMA)
    kept = [stored_finding(finding) for finding in findings]
    if len(kept) > MAX_CARRIED_FINDINGS or candidate["files"] is None or not all(map(renderable, kept)):
        # Too many findings to carry them all, or one a later comment could not show: drop the record, so
        # the next automatic review is full rather than one that silently loses findings on unchanged files.
        db.execute("DELETE FROM automatic_review_baselines WHERE project=? AND number=?", (project, number))
        return
    db.execute("""INSERT OR REPLACE INTO automatic_review_baselines VALUES (?,?,?,?,?,?,?,?,?)""",
               (project, number, candidate["head"], candidate["target"], candidate["merge_base"], candidate["tier"],
                json.dumps(candidate["files"]), json.dumps(kept), time.time()))


def stored_finding(finding):
    return {key: finding[key] for key in FINDING_FIELDS if key in finding}


def complete(report):
    """Whether a posted report covered the whole change: no file left out, none skipped or failed, and
    no finding left out by the tier's cap, which a later review could otherwise never report again."""
    return (report.get("state") in ("reviewed", "empty", "partial") and not report.get("omitted")
            and not report.get("degraded") and not report.get("failed_coverage")
            and not report.get("omitted_findings"))


class Probe:
    """Decides the scope while the automatic patch is read, with that read's bounded Git access."""

    def __init__(self, baseline, tier, *, unreadable=False):
        self.baseline, self.tier, self.result, self.files = baseline, tier, None, None
        self.unreadable = unreadable

    def __call__(self, read_git, merge_base, head, target):
        try:
            self.files = fingerprints(read_git, merge_base, head)
        except ReviewError:
            # The patch is already read: a review that cannot tell what changed reviews everything.
            self.files, self.result = None, full("the change's file identities could not be read", self.baseline)
            return
        if self.unreadable:
            self.result = full("the earlier review's record could not be read")
            return
        self.result = plan(self.baseline, self.files, read_git, head=head, target=target,
                           merge_base=merge_base, tier=self.tier)

    def candidate(self, head, target, merge_base):
        return dict(head=head, target=target, merge_base=merge_base, tier=self.tier, files=self.files)


def full(reason, baseline=None):
    result = {"scope": "full", "reason": reason}
    if baseline is not None:
        result.update(since=baseline["head"], recorded=baseline["recorded"])
    return result


def changed_paths(read_git, before, after, *pathspecs):
    """Paths that differ between two commits, or None when they cannot be read."""
    if before == after:
        return set()
    try:
        raw = read_git("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", before, after, "--", *pathspecs)
    except ReviewError:
        return None
    return {listed_name(name) for name in raw.split(b"\0") if name}


def is_ancestor(read_git, ancestor, head):
    try:
        bases = read_git("merge-base", "--all", ancestor, head).decode().split()
    except ReviewError:
        return None  # The earlier head is not available here.
    return bases == [ancestor]


def plan(baseline, files, read_git, *, head, target, merge_base, tier):
    if baseline is None:
        return full("no earlier complete automatic review of this change is recorded")
    since = baseline["head"]
    if baseline["tier"] != tier:
        return full("the review depth, provider, model or reviewer version changed since the earlier review", baseline)
    rules = changed_paths(read_git, baseline["target"], target, *RULE_PATHSPECS)
    if rules is None:
        return full(f"the earlier target commit {short(baseline['target'])} could not be compared", baseline)
    if any(is_rule_file(path) for path in rules):
        return full("the target's review guidance changed", baseline)
    if files == baseline["files"]:
        return {"scope": "unchanged", "since": since, "recorded": baseline["recorded"], "reviewed": [],
                "carried": sorted(files)}
    if since == head:
        return full("the diff changed at the same head, so the target or merge base moved", baseline)
    ancestor = is_ancestor(read_git, since, head)
    if ancestor is None:
        return full(f"the earlier reviewed head {short(since)} is not available", baseline)
    if not ancestor:
        return full(f"the earlier reviewed head {short(since)} is not in this head's history "
                    "(the branch was rewritten)", baseline)
    if merge_base != baseline["merge_base"]:
        moved = changed_paths(read_git, baseline["merge_base"], merge_base)
        if moved is None:
            return full(f"the earlier merge base {short(baseline['merge_base'])} could not be compared", baseline)
        if moved & (set(files) | set(baseline["files"])):
            return full(f"the base moved from {short(baseline['merge_base'])} to {short(merge_base)} "
                        "and changed files this change touches", baseline)
    left = sorted(set(baseline["files"]) - set(files))
    if left:
        noun = "file" if len(left) == 1 else "files"
        return full(f"{len(left)} {noun} left the change since the earlier review", baseline)
    reviewed = sorted(path for path, identity in files.items() if baseline["files"].get(path) != identity)
    return {"scope": "delta", "since": since, "recorded": baseline["recorded"], "reviewed": reviewed,
            "carried": sorted(set(files) - set(reviewed))}


def carried_findings(baseline, delta):
    """The earlier findings on files this review does not show the model, marked with the review that found them."""
    carried = set(delta.get("carried", ()))
    return [dict(finding, carried_from=finding.get("carried_from") or baseline["head"])
            for finding in baseline["findings"]
            if isinstance(finding, dict) and finding.get("path") in carried]


def when(recorded):
    return datetime.fromtimestamp(recorded, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def summary(delta):
    """The comment's lines on what this automatic review covered relative to the earlier one."""
    if not delta:
        return []
    if delta["scope"] == "full":
        return [f"Full review: {delta['reason']}."]
    earlier = f"the earlier complete automatic review of `{short(delta['since'])}` ({when(delta['recorded'])})"
    carried = delta["carried"]
    if delta["scope"] == "unchanged":
        lines = [f"No content change since {earlier}: the diff against the target is identical file for file. "
                 "That review's result carries over and no model was called."]
    elif not carried:
        reviewed = len(delta["reviewed"])
        lines = [f"Covers only changes since `{short(delta['since'])}`, the head of {earlier}: "
                 f"all {reviewed} file{'s' if reviewed != 1 else ''} changed since then and "
                 f"{'were' if reviewed != 1 else 'was'} selected for review."]
    else:
        reviewed = len(delta["reviewed"])
        lines = [f"Covers only changes since `{short(delta['since'])}`: {reviewed} changed "
                 f"file{'s' if reviewed != 1 else ''} selected for review. The other {len(carried)} "
                 f"file{'s' if len(carried) != 1 else ''} {'are' if len(carried) != 1 else 'is'} unchanged since {earlier}, "
                 f"{'were' if len(carried) != 1 else 'was'} not sent "
                 f"to the model, and keep{'s' if len(carried) == 1 else ''} that review's findings:"]
        lines.extend(f"- Unchanged since `{short(delta['since'])}`: {fence(path, 120)}" for path in carried[:LISTED_FILES])
        if len(carried) > LISTED_FILES:
            more = len(carried) - LISTED_FILES
            lines.append(f"- Unchanged: {more} more file{'s' if more != 1 else ''}")
    lines.append("Post `/review` for a full review of the change.")
    return lines
