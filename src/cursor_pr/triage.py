"""Report whether issues look delivered or stale, from forge reads and local Git only.

review-triage is advisory and read only: it makes no model call and no forge write, and never labels, closes or
assigns anything. Every forge read goes through the pr-agent-forge helper's read operations.
"""
import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import time

from . import source
from .config import load_config
from .credentials import forge_credentials
from .setup import apply_saved_setup, state_dir

# The helper operations this command may call. All of them only read.
READ_VERBS = ("issues", "issues-updated", "changes-updated")

# The per-run budget. The two listings are each bounded by Assay's library (25 pages of 100 records and 8 MiB) and
# report when they stop early. Single-issue reads, needed on GitLab to see the confidential flag, stop at
# MAX_ISSUE_READS. The whole run stops at RUN_SECONDS.
MAX_ISSUE_READS = 200
READ_BATCH = 25
RUN_SECONDS = 600
LISTING_SECONDS = 180
READ_SECONDS = 90
GIT_SECONDS = 60
COMMIT_SCAN = 10000
MAX_MENTIONS = 40
MAX_CITED = 20
MAX_NAMES = 40
MAX_COMMITS = 10
CANDIDATES = 8

NUMBER = r"([1-9][0-9]{0,8})(?![0-9])"
CLOSING = r"close[sd]?|fix(?:e[sd])?|resolve[sd]?|implement(?:s|ed)?"
REFERRING = r"addresses(?:\s+part\s+of)?|part\s+of|refs?|relates\s+to|related\s+to"
REF = r"(?:https://\S+|[\w./-]*[#!][0-9]+)"
REF_LIST = rf"\s*({REF}(?:(?:\s*,\s*|\s+and\s+|\s+){REF})*)"
SHA = re.compile(r"(?<![\w#!.-])([0-9a-f]{7,40})(?![\w-])")
SPAN = re.compile(r"`([^`\n]{1,200})`")
PATH = re.compile(r"[\w.@+-]+(?:/[\w.@+-]+)*/?")
FILE_SUFFIX = re.compile(r"\.(?:py|go|md|js|mjs|ts|tsx|jsx|json|ya?ml|toml|sh|bash|txt|html|css|cfg|ini|lock|sql|rs|rb"
                         r"|java|c|h|mod|sum|patch|xml|csv)$")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[.-][A-Za-z_][A-Za-z0-9_]*)*")
STOP = frozenset("the and for with from into that this when not are was its add use".split())


class TriageError(Exception):
    pass


def clean(text, limit=200):
    """Forge text made safe for a terminal line: no control characters, bounded."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(text or ""))
    return text[:limit]


def state_of(row):
    state = str(row.get("state", "")).lower()
    return "open" if state == "opened" else state


def remaining(deadline, limit):
    if deadline is None:
        return limit
    left = deadline - time.monotonic()
    if left <= 0:
        raise TriageError("the run's time budget is spent")
    return min(limit, left)


class Forge:
    """The forge reads review-triage makes, through the helper's read-only operations."""

    def __init__(self, project, deadline=None):
        self.project, self.deadline = project, deadline

    def call(self, verb, numbers, limit):
        if verb not in READ_VERBS:
            raise TriageError("review-triage only reads")
        return source.run_forge(verb, self.project, numbers=list(numbers), timeout=remaining(self.deadline, limit))

    def issues(self, numbers):
        return self.call("issues", numbers, READ_SECONDS)

    def issues_updated(self):
        return self.call("issues-updated", (), LISTING_SECONDS)

    def changes_updated(self):
        return self.call("changes-updated", (), LISTING_SECONDS)


class Git:
    """Local Git facts about the project's checkout, whose HEAD stands for the default branch."""

    def __init__(self, root, deadline=None):
        self.root, self.deadline = root, deadline

    def run(self, *args, data=None, ok=(0,)):
        result = subprocess.run(["git", "--literal-pathspecs", "--no-replace-objects", "-C", str(self.root), *args],
                                input=data, capture_output=True, env=source.child_env(),
                                timeout=remaining(self.deadline, GIT_SECONDS))
        if result.returncode not in ok:
            reason = source.failure_reason(result)
            raise TriageError(f"git {args[0]} exited {result.returncode}" + (f": {reason}" if reason else ""))
        return result.returncode, result.stdout

    def load(self, project):
        self.head = self.run("rev-parse", "--verify", "HEAD^{commit}")[1].decode().strip()
        self.shallow = self.run("rev-parse", "--is-shallow-repository")[1].strip() != b"false"
        output = self.run("log", f"--max-count={COMMIT_SCAN}", "-z", "--format=%H%x1f%s%x1f%b", self.head)[1]
        self.commits = []
        for entry in output.decode("utf-8", "replace").split("\0"):
            parts = entry.strip("\n").split("\x1f", 2)
            if len(parts) == 3:
                self.commits.append(tuple(parts))
        self.scan_capped = len(self.commits) >= COMMIT_SCAN
        self.merges = {}
        for sha, subject, body in self.commits:
            if project.provider == "github":
                found = (re.match(r"Merge pull request #([0-9]+) from ", subject)
                         or re.search(r"\(#([0-9]+)\)$", subject.strip()))
                if found:
                    self.merges.setdefault(int(found.group(1)), sha)
                continue
            for group, number in re.findall(r"^See merge request (\S+)!([0-9]+)$", body, re.MULTILINE):
                if group.casefold() == project.slug.casefold():
                    self.merges.setdefault(int(number), sha)

    def resolve(self, prefix):
        code, out = self.run("rev-parse", "--verify", "--quiet", "--end-of-options", prefix + "^{commit}", ok=(0, 1, 128))
        return out.decode().strip() if code == 0 else None

    def on_default(self, sha):
        return self.run("merge-base", "--is-ancestor", sha, self.head, ok=(0, 1))[0] == 0

    def behind(self, sha):
        return int(self.run("rev-list", "--count", f"{sha}..{self.head}")[1])

    def exists(self, paths):
        query = "".join(f"{self.head}:{path.rstrip('/')}\n" for path in paths).encode()
        lines = self.run("cat-file", "--batch-check", data=query)[1].decode().splitlines()
        return [not line.endswith(" missing") for line in lines]

    def in_history(self, path):
        return bool(self.run("log", "-1", "--format=%H", self.head, "--", path.rstrip("/"))[1].strip())

    def has_identifier(self, name):
        return self.run("grep", "-q", "-I", "-F", "-w", "-e", name, self.head, "--", ok=(0, 1))[0] == 0


def references(project, text):
    """Same-project references in text, in order: (kind, number), kind being issue, change or any (GitHub '#N')."""
    slug = re.escape(project.slug)
    pattern = re.compile(
        rf"(?i:{re.escape(project.url)})/(?:-/)?(issues|pull|merge_requests)/{NUMBER}"
        rf"|(?<![\w./-])(?i:{slug})([#!]){NUMBER}"
        rf"|(?<![\w./#!-])([#!]){NUMBER}")
    found = []
    for match in pattern.finditer(text or ""):
        if match.group(1):
            kind, number = ("issue" if match.group(1).lower() == "issues" else "change"), match.group(2)
        else:
            sigil, number = (match.group(3), match.group(4)) if match.group(3) else (match.group(5), match.group(6))
            if project.provider == "github":
                if sigil == "!":
                    continue
                kind = "any"
            else:
                kind = "issue" if sigil == "#" else "change"
        found.append((kind, int(number)))
    return found


def names_issue(project, kinds_numbers, number):
    return any(n == number and kind in ("issue", "any") for kind, n in kinds_numbers)


def relation(project, text, number):
    """How a change or commit refers to issue `number`: closes, refers, mentions, or None."""
    for words, name in ((CLOSING, "closes"), (REFERRING, "refers")):
        for match in re.finditer(rf"(?i)\b(?:{words})\b\s*:?{REF_LIST}", text or ""):
            if names_issue(project, references(project, match.group(1)), number):
                return name
    return "mentions" if names_issue(project, references(project, text), number) else None


def tokens(title):
    return {word for word in re.findall(r"[a-z0-9]+", (title or "").lower()) if len(word) >= 3 and word not in STOP}


class Context:
    """The listings, local Git and the read budget shared by every issue in one run."""

    def __init__(self, project, forge, deadline=None):
        self.project, self.forge = project, forge
        self.reads = 0
        self.known = {}
        self.notes = []
        self.git = Git(project.checkout, deadline)
        issues = forge.issues_updated()
        changes = forge.changes_updated()
        for name, listing in (("issue", issues), ("change", changes)):
            if listing.get("incomplete"):
                reason = listing.get("limitReason") or "incomplete"
                self.notes.append(f"{name} listing stopped early ({clean(reason, 40)})")
        self.changes = {row["number"]: row for row in changes.get("records", [])}
        # GitHub numbers issues and pull requests in one sequence: a number the change listing holds is never an issue.
        self.issues = {row["number"]: row for row in issues.get("records", [])
                       if not (project.provider == "github" and row["number"] in self.changes)}
        self.git.load(project)
        if self.git.shallow:
            self.notes.append("local history is shallow: commit facts may be missing")
        if self.git.scan_capped:
            self.notes.append(f"scanned the latest {COMMIT_SCAN} commits of the default branch")

    def read(self, numbers):
        """Read issues not yet read, within the budget. Returns how many were left unread."""
        wanted = [n for n in dict.fromkeys(numbers) if n not in self.known]
        allowed = wanted[:max(0, MAX_ISSUE_READS - self.reads)]
        for start in range(0, len(allowed), READ_BATCH):
            batch = allowed[start:start + READ_BATCH]
            self.reads += len(batch)
            answer = self.forge.issues(batch)
            for row in answer.get("items", []):
                if row.get("number") in batch:
                    self.known[row["number"]] = row
            for row in answer.get("refused", []):
                self.known.setdefault(row.get("number"), None)
            for n in batch:
                self.known.setdefault(n, None)
        return len(wanted) - len(allowed)

    def visible(self, number):
        """Whether an issue may be shown: on GitLab only one read and found not confidential."""
        if self.project.provider != "gitlab":
            return True
        row = self.known.get(number)
        return bool(row) and not row.get("confidential")

    def change_ref(self, number):
        return ("!" if self.project.provider == "gitlab" else "#") + str(number)


def mentions(ctx, target, notes):
    found = []
    for kind, number in references(ctx.project, f"{target.get('title', '')}\n{target.get('body', '')}"):
        if (kind, number) not in found and not (number == target["number"] and kind in ("issue", "any")):
            found.append((kind, number))
    if len(found) > MAX_MENTIONS:
        notes.append(f"only the first {MAX_MENTIONS} references were checked")
        found = found[:MAX_MENTIONS]
    issues = [n for kind, n in found if kind == "issue" or (kind == "any" and n not in ctx.changes)]
    if ctx.project.provider == "gitlab" and ctx.read(issues):
        notes.append("some referenced issues were not read: read budget spent")
    rows = []
    for kind, number in found:
        if kind == "change" or (kind == "any" and number in ctx.changes):
            row = ctx.changes.get(number)
            state = state_of(row) if row else "not listed"
            entry = {"kind": "change", "number": number, "state": state}
            if state == "merged":
                entry["merge_commit"] = ctx.git.merges.get(number)
            rows.append(entry)
        elif ctx.project.provider == "gitlab" and number not in ctx.known:
            rows.append({"kind": "issue", "number": number, "state": "not read"})
        elif ctx.visible(number):
            row = ctx.known.get(number) or ctx.issues.get(number)
            rows.append({"kind": "issue", "number": number, "state": state_of(row) if row else "not listed"})
    return sorted(rows, key=lambda row: row["number"])


def linked_changes(ctx, number):
    rows = []
    for change in ctx.changes.values():
        if state_of(change) != "merged":
            continue
        how = relation(ctx.project, f"{change.get('title', '')}\n{change.get('body', '')}", number)
        if how:
            rows.append({"number": change["number"], "title": clean(change.get("title")), "relation": how,
                         "merged_at": change.get("mergedAt"), "merge_commit": ctx.git.merges.get(change["number"])})
    return sorted(rows, key=lambda row: row["number"])


def naming_commits(ctx, number):
    rows = []
    for sha, subject, body in ctx.git.commits:
        how = relation(ctx.project, f"{subject}\n{body}", number)
        if how:
            rows.append({"sha": sha, "subject": clean(subject), "relation": how})
            if len(rows) == MAX_COMMITS:
                break
    return rows


def cited_commits(ctx, body, notes):
    # A run of digits alone is more often a number than a commit.
    cited = [sha for sha in dict.fromkeys(SHA.findall(body or "")) if re.search(r"[a-f]", sha)]
    if len(cited) > MAX_CITED:
        notes.append(f"only the first {MAX_CITED} cited commits were checked")
        cited = cited[:MAX_CITED]
    rows = []
    for sha in cited:
        resolved = ctx.git.resolve(sha)
        on_default = bool(resolved) and ctx.git.on_default(resolved)
        rows.append({"commit": sha, "resolved": resolved, "on_default_branch": on_default,
                     "behind": ctx.git.behind(resolved) if on_default else None})
    return rows


def named(body, notes):
    paths, identifiers = [], []
    for span in dict.fromkeys(match.strip() for match in SPAN.findall(body or "")):
        span = re.sub(r"(?::[0-9]+(?:-[0-9]+)?|#L[0-9]+(?:-L?[0-9]+)?)$", "", span.removeprefix("./"))
        if "://" in span or span.startswith(("-", "/")) or ".." in span.split("/"):
            continue
        if PATH.fullmatch(span) and ("/" in span or FILE_SUFFIX.search(span) or span in ("Dockerfile", "Makefile")):
            paths.append(span)
        elif IDENTIFIER.fullmatch(span) and len(span) >= 3:
            identifiers.append(span)
    if len(paths) + len(identifiers) > MAX_NAMES:
        notes.append(f"only the first {MAX_NAMES} named paths and identifiers were checked")
        paths = paths[:MAX_NAMES]
        identifiers = identifiers[:MAX_NAMES - len(paths)]
    return paths, identifiers


def check_names(ctx, body, notes):
    paths, identifiers = named(body, notes)
    path_rows = []
    if paths:
        for path, exists in zip(paths, ctx.git.exists(paths)):
            path_rows.append({"path": path, "exists": exists, "in_history": exists or ctx.git.in_history(path)})
    identifier_rows = [{"name": name, "exists": ctx.git.has_identifier(name)} for name in identifiers]
    return path_rows, identifier_rows


def candidates(ctx, target, notes):
    own = tokens(target.get("title"))
    if not own:
        return []
    scored = []
    for kind, rows in (("issue", ctx.issues), ("change", ctx.changes)):
        for number, row in rows.items():
            if kind == "issue" and number == target["number"]:
                continue
            theirs = tokens(row.get("title"))
            overlap = len(own & theirs)
            if not overlap:
                continue
            score = overlap / len(own | theirs)
            ratio = difflib.SequenceMatcher(None, (target.get("title") or "").lower(),
                                            (row.get("title") or "").lower()).ratio()
            scored.append((-score, -ratio, kind, number, row))
    scored.sort(key=lambda item: item[:4])
    picked = []
    for start in range(0, len(scored), CANDIDATES):
        if len(picked) == CANDIDATES:
            break
        chunk = scored[start:start + CANDIDATES]
        if ctx.project.provider == "gitlab":
            if ctx.read([number for _, _, kind, number, _ in chunk if kind == "issue"]):
                notes.append("some candidate issues were not read: read budget spent")
        for score, _, kind, number, row in chunk:
            if len(picked) == CANDIDATES:
                break
            if kind == "issue" and not ctx.visible(number):
                continue
            shown = ctx.known.get(number) if kind == "issue" and ctx.known.get(number) else row
            picked.append({"kind": kind, "number": number, "state": state_of(shown), "title": clean(shown.get("title")),
                           "score": round(-score, 3)})
    return picked


def facts(ctx, target):
    """Everything review-triage reports about one issue it may show."""
    notes = []
    number, body = target["number"], target.get("body") or ""
    linked = linked_changes(ctx, number)
    commits = naming_commits(ctx, number)
    cited = cited_commits(ctx, body, notes)
    paths, identifiers = check_names(ctx, body, notes)
    delivered = [f"change {ctx.change_ref(row['number'])} (merged) closes it" for row in linked
                 if row["relation"] == "closes"]
    delivered += [f"commit {row['sha'][:12]} on the default branch closes it" for row in commits
                  if row["relation"] == "closes"]
    stale = []
    for row in cited:
        if row["resolved"] is None and not ctx.git.shallow:
            stale.append(f"cited commit {row['commit'][:12]} is not in local Git")
        elif row["resolved"] and not row["on_default_branch"]:
            stale.append(f"cited commit {row['commit'][:12]} is not on the default branch")
    stale += [f"{row['path']} existed in history but not at the default branch" for row in paths
              if not row["exists"] and row["in_history"]]
    return {
        "number": number, "title": clean(target.get("title")), "state": state_of(target),
        "delivered": bool(delivered), "stale": bool(stale), "evidence": {"delivered": delivered, "stale": stale},
        "linked_changes": linked, "commits": commits, "mentions": mentions(ctx, target, notes),
        "cited_commits": cited, "paths": paths, "identifiers": identifiers,
        "candidates": candidates(ctx, target, notes), "incomplete": notes,
    }


def report_issue(project, number, forge, deadline=None):
    answer = forge.issues([number])
    target = next((row for row in answer.get("items", []) if row.get("number") == number), None)
    if target is None:
        raise TriageError(f"#{number} could not be read as an issue of {project.slug}")
    if project.provider == "gitlab" and target.get("confidential"):
        raise TriageError("confidential issues are excluded")
    ctx = Context(project, forge, deadline)
    ctx.reads += 1
    ctx.known[number] = target
    report = facts(ctx, target)
    report["incomplete"] = ctx.notes + report["incomplete"]
    report["default_branch"] = ctx.git.head
    report["reads"] = {"issue_reads": ctx.reads, "issue_read_budget": MAX_ISSUE_READS}
    return report


def sweep(project, forge, deadline=None):
    ctx = Context(project, forge, deadline)
    open_numbers = sorted(n for n, row in ctx.issues.items() if state_of(row) == "open")
    unread = skipped = failed = 0
    if project.provider == "gitlab":
        # The listing carries no confidential flag, so every open issue is read before it is shown or counted.
        unread = ctx.read(open_numbers)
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
    else:
        targets = [ctx.issues[n] for n in open_numbers]
    notes = list(ctx.notes)
    if unread:
        notes.append(f"{unread} open issues were not read: read budget of {MAX_ISSUE_READS} spent")
    if failed:
        notes.append(f"{failed} listed open issues could not be read as issues")
    unread += failed
    rows = []
    for target in targets:
        row = facts(ctx, target)
        rows.append(row)
    return {"project": project.slug, "default_branch": ctx.git.head, "open_issues": len(open_numbers) - skipped,
            "skipped_confidential": skipped, "unread": unread, "complete": not notes, "incomplete": notes,
            "reads": {"issue_reads": ctx.reads, "issue_read_budget": MAX_ISSUE_READS}, "issues": rows}


def flags(row):
    return " ".join(name + "?" for name in ("delivered", "stale") if row[name]) or "-"


def render_issue(report, provider):
    ref = "!" if provider == "gitlab" else "#"
    lines = [f"Issue #{report['number']} {report['title']} ({report['state']}) at {report['default_branch'][:12]}",
             f"flags: {flags(report)}"]
    lines += [f"  delivered? {line}" for line in report["evidence"]["delivered"]]
    lines += [f"  stale? {line}" for line in report["evidence"]["stale"]]
    sections = (
        ("linked merged changes", [f"{ref}{row['number']} {row['relation']}, merge commit "
                                   f"{(row['merge_commit'] or 'not found in local Git')[:12]}"
                                   for row in report["linked_changes"]]),
        ("commits naming it", [f"{row['sha'][:12]} {row['relation']}: {row['subject']}" for row in report["commits"]]),
        ("references", [f"{ref if row['kind'] == 'change' else '#'}{row['number']} {row['state']}"
                        + (f", merge commit {(row['merge_commit'] or 'not found in local Git')[:12]}"
                           if "merge_commit" in row else "") for row in report["mentions"]]),
        ("cited commits", [f"{row['commit'][:12]} " + ("not in local Git" if row["resolved"] is None else
                           f"{row['behind']} commits behind" if row["on_default_branch"] else "not on the default branch")
                           for row in report["cited_commits"]]),
        ("paths", [f"{row['path']} " + ("exists" if row["exists"] else "removed since" if row["in_history"]
                                        else "never in history") for row in report["paths"]]),
        ("identifiers", [f"{row['name']} " + ("found" if row["exists"] else "not found") for row in report["identifiers"]]),
        ("closest titles", [f"{ref if row['kind'] == 'change' else '#'}{row['number']} ({row['state']}, {row['score']})"
                            f" {row['title']}" for row in report["candidates"]]),
        ("incomplete", report["incomplete"]),
    )
    for title, rows in sections:
        lines.append(f"{title}: " + ("none" if not rows else ""))
        lines += [f"  {line}" for line in rows]
    return "\n".join(lines)


def render_sweep(report):
    lines = [f"{report['project']} at {report['default_branch'][:12]}: {report['open_issues']} open issues, "
             f"{report['skipped_confidential']} confidential skipped, {report['unread']} not read"]
    lines += [f"incomplete: {note}" for note in report["incomplete"]]
    for row in report["issues"]:
        evidence = "; ".join(row["evidence"]["delivered"] + row["evidence"]["stale"])
        lines.append(f"#{row['number']} {flags(row)} {row['title']}" + (f" -- {evidence}" if evidence else ""))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="review-triage", description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--issue", metavar="OWNER/REPO#N", help="Report on one issue of a configured project")
    mode.add_argument("--sweep", metavar="OWNER/REPO", help="Report on every open issue of a configured project")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args(argv)
    state = state_dir().resolve()
    try:
        apply_saved_setup(state, sync_only=True)
        if "REVIEW_PROJECTS" not in os.environ and not (state / "projects.json").exists():
            raise ValueError("No configured projects: run cursor-review-setup or set REVIEW_PROJECTS")
        projects = load_config(state)
    except (OSError, ValueError) as exc:
        print(f"review-triage: {clean(exc, 400)}", file=sys.stderr)
        return 1
    slug, _, number = (args.issue or "").rpartition("#") if args.issue else (args.sweep, "", "")
    project = next((p for p in projects.values() if p.slug == slug), None)
    if project is None or (args.issue and not re.fullmatch(r"[1-9][0-9]{0,8}", number)):
        print("review-triage: use an OWNER/REPO[#N] address from the configured review projects", file=sys.stderr)
        return 2
    deadline = time.monotonic() + RUN_SECONDS
    try:
        with forge_credentials(projects):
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
