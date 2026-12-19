"""Opt-in history signals read from local Git: churn hotspots, revert history and changes that broke before.

The signals are advisories about the changed files, quoted to the model as untrusted data next to
Qualgen's. They are off by default until an evaluation shows whether they help (issue #157).

Every read is bounded. History is read from the reviewed change's base commit, never its head, so a
change's own commits are not its history. The window is WINDOW_DAYS before that commit's committer
time, at most MAX_COMMITS commits, for at most MAX_PATHS changed paths, in one `git log` within
DEADLINE seconds. Nothing a commit says is quoted: an advisory names only counts, commit IDs and dates.
"""
from datetime import datetime, timezone
import os
import re
import subprocess
import time
import unicodedata

from .scanners import fence
from .source import ReviewError, run, valid_sha

WINDOW_DAYS = 90
MAX_COMMITS = 500
MAX_PATHS = 40
DEADLINE = 15
# A file reaches either threshold within the window to be called a hotspot.
CHURN_COMMITS = 8
CHURN_AUTHORS = 4
# Commit IDs named in one revert advisory.
MAX_NAMED = 3
# The subject shapes counted as a revert or a hot fix: git's own `Revert "…"`, a conventional
# `revert:` or `hotfix:`, and the words at the start of a subject.
# A word form (Reverts, Reverted, Hotfixes) counts. A name that goes on (revert-button, hotfix/1.2,
# revert_handler, revert.ts) does not: the word must end the subject or be followed by a space or
# punctuation, and a full stop, comma or semicolon only when a space or the end follows it.
ENDS = r"(?=$|[\s:!(\"'\[]|[,.;](?:\s|$))"
REVERTED = re.compile(r"\s*(revert(s|ed|ing)?|hot-?fix(es|ed|ing)?)" + ENDS, re.IGNORECASE)
# A fix: a subject that starts with the word fix or bugfix in any form (`Fix the parser`, `fix:`, `fix(api):`,
# `Fixes #12`, `bugfix:`), under the same ending rule. `fixup!`, `prefix` and `fix-ups` do not count.
FIXED = re.compile(r"\s*(bug-?)?fix(es|ed|ing)?" + ENDS, re.IGNORECASE)
# A commit to a file whose next commit to that file is a fix, within this many days, broke before.
FOLLOW_DAYS = 14
# Pairs of commit IDs named in one broke-before advisory, so its detail stays within the prompt's 300 characters.
MAX_PAIRS = 2
CHURN, REVERT, BROKE = "churn-hotspot", "revert-history", "broke-before"
FIX = "fix"
SUMMARY_ROWS = 20
# The last second a date can be written for (9999-12-31). A later committer time is unreadable history.
LAST_SECOND = 253402300799
# git parses a written date only up to the end of 2099. A base dated later has no window git can read.
LAST_BASE_SECOND = 4102444799
# The walk stops at ancestors dated this long before the window. Commits are kept by their own time,
# so ancestors dated wrongly within this margin do not hide older commits dated in the window, and the
# walk of a quiet file in a large repository still ends near the window instead of at the root.
WALK_MARGIN_DAYS = 365


def _git(repo, deadline, *args):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("history signal time budget exhausted")
    # A partial clone would fetch the trees it lacks: from Git 2.44 the reads stay local and fail instead.
    return run(["git", "--literal-pathspecs", "-C", str(repo), "--no-replace-objects", "-c", "log.showSignature=false",
                "-c", "log.showRoot=true", "-c", "log.follow=false", *args], timeout=remaining,
               env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))


def commits(output):
    """[(sha, committer time, author e-mail, subject, [paths])] from NUL-separated `git log` output.

    Each record is an empty field, four header fields and the paths. A path is never empty, so the
    empty field is where the next record starts.
    """
    fields = output.split("\0")
    rows, index = [], 0
    while index < len(fields):
        if fields[index] == "" and index + 4 < len(fields) and valid_sha(fields[index + 1]):
            sha, stamp, author, subject = fields[index + 1:index + 5]
            if not stamp.isdigit() or int(stamp) > LAST_SECOND:
                raise ValueError("invalid committer time")
            index += 5
            paths = []
            while index < len(fields) and fields[index] != "":
                # git puts a newline between the header and the first path.
                paths.append(fields[index][1:] if not paths and fields[index].startswith("\n") else fields[index])
                index += 1
            rows.append((sha, int(stamp), author, subject, paths))
        elif fields[index] == "" and index == len(fields) - 1:
            break
        else:
            raise ValueError("unreadable git log record")
    return rows


def moment(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000")


def day(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d")


def screen(repo, base, paths):
    """Churn, revert and broke-before advisories for `paths`, from history up to and including `base`."""
    result = {"state": "unavailable", "advisories": [], "unscreened": [], "window_days": WINDOW_DAYS,
              "max_commits": MAX_COMMITS, "follow_days": FOLLOW_DAYS}
    if not valid_sha(base):
        return dict(result, reason="no base commit")
    # Only what cannot be a filename in a diff is held back: control characters, which the forge comment
    # and the NUL-separated log cannot carry, an absolute path and a parent step. Any other character
    # Git takes in a name, a non-breaking space among them, is screened.
    wanted = sorted(path for path in paths if path and not any(ord(c) < 32 or 127 <= ord(c) < 160 for c in path)
                    and not path.startswith("/")
                    and ".." not in path.split("/"))
    screened = wanted[:MAX_PATHS]
    deadline = time.monotonic() + DEADLINE
    try:
        if _git(repo, deadline, "rev-parse", "--is-shallow-repository").decode().strip() != "false":
            return dict(result, reason="shallow checkout")
        cutoff = _git(repo, deadline, "show", "-s", "--format=%H%x00%ct", "--end-of-options",
                      base + "^{commit}").decode().strip().split("\0")
        if len(cutoff) != 2 or cutoff[0] != base or not cutoff[1].isdigit() or int(cutoff[1]) > LAST_BASE_SECOND:
            raise ValueError("unreadable base commit")
        until = int(cutoff[1])
        since = max(0, until - WINDOW_DAYS * 86400)
        start = day(since)
        # Both ends are filters, applied before the commit limit, not limits on the walk: --since would stop
        # at an ancestor dated before the window and miss older commits dated inside it (Git 2.37 or later).
        # A clock that ran fast leaves ancestors dated after the base, outside the window too. The times are
        # written out in full, as git reads `@<seconds>` as a time only from nine digits on.
        window = [f"--since={moment(max(0, since - WALK_MARGIN_DAYS * 86400))}",
                  f"--since-as-filter={moment(since)}", f"--until={moment(until)}"]
        # One commit over the limit tells a window that was cut short from one that held exactly the limit.
        rows = commits(_git(repo, deadline, "log", f"--max-count={MAX_COMMITS + 1}", *window,
                            # Without full history, a merge that matches one parent hides the other side,
                            # where a change and its revert often sit together.
                            "--full-history", "--no-merges", "--no-renames", "--name-only", "-z",
                            "--format=%x00%H%x00%ct%x00%ae%x00%s", "--end-of-options", base, "--",
                            *screened).decode("utf-8", "replace") if screened else "")
    except (ReviewError, OSError, ValueError, TimeoutError, subprocess.SubprocessError):
        return dict(result, reason="history could not be read")
    try:
        return advise(result, base, paths, screened, rows, since, until, start)
    except (ValueError, OverflowError, OSError):
        # A date a commit carries can be past what this platform writes.
        return dict(result, reason="history could not be read")


def advise(result, base, paths, screened, rows, since, until, start):
    truncated = len(rows) > MAX_COMMITS
    # A cut read leaves commits unread, and a skewed clock can date one between two commits that were read.
    # Only a commit no older than every commit read, and than the first one left unread, is paired then.
    floor = max(min(row[1] for row in rows[:MAX_COMMITS]), rows[MAX_COMMITS][1]) if truncated else None
    rows = rows[:MAX_COMMITS]
    churn = {path: [0, set()] for path in screened}
    reverts = {path: [] for path in screened}
    # Every commit to a path, with whether it is a revert, a fix or neither.
    touches = {path: [] for path in screened}
    for index, (sha, stamp, author, subject, touched) in enumerate(rows):
        if not since <= stamp <= until:
            continue
        reverted = REVERTED.match(subject)
        # A revert or hot fix is named by the revert-history signal already, so it is neither side of a pair
        # here and one commit does not take two of the prompt's history entries. It still ends the run of
        # commits before it: the fix after a revert follows the revert.
        mended = REVERT if reverted else FIX if FIXED.match(subject) else None
        # Of two commits with the same time, the one git lists first is taken as the later: true for a child
        # and its parent, an arbitrary pick for commits on different branches.
        made = (stamp, -index, sha, mended)
        for path in set(touched) & churn.keys():
            churn[path][0] += 1
            churn[path][1].add(author.lower())
            touches[path].append(made)
            if reverted:
                reverts[path].append((sha, stamp))
    least = "at least " if truncated else ""
    span = f"in the {WINDOW_DAYS} days up to base {base[:12]}"
    revert_rows, broke_rows, churn_rows = [], [], []
    for path in screened:
        if found := reverts[path]:
            named = ", ".join(f"{sha[:12]} ({day(stamp)})" for sha, stamp in found[:MAX_NAMED])
            more = f" and {len(found) - MAX_NAMED} more" if len(found) > MAX_NAMED else ""
            revert_rows.append({"path": path, "kind": REVERT, "detail":
                                f"{least}{len(found)} revert or hot-fix commit(s) touched this file {span}: {named}{more}."})
        if broke := [pair for pair in followed(touches[path]) if floor is None or pair[0][0] >= floor]:
            named = ", ".join(f"{sha[:12]} ({day(stamp)}) then {fix[:12]} ({day(fixed)})"
                              for (stamp, _, sha, _), (fixed, _, fix, _) in broke[:MAX_PAIRS])
            more = f" and {len(broke) - MAX_PAIRS} more" if len(broke) > MAX_PAIRS else ""
            broke_rows.append({"path": path, "kind": BROKE, "detail":
                               f"{least}{len(broke)} commit(s) to this file were followed, as the next commit to it and "
                               f"within {FOLLOW_DAYS} days, by a fix {span}: {named}{more}."})
        count, authors = churn[path][0], len(churn[path][1])
        if count >= CHURN_COMMITS or authors >= CHURN_AUTHORS:
            churn_rows.append({"path": path, "kind": CHURN, "detail":
                               f"{least}{count} commit(s) by {authors} author(s) touched this file {span}."})
    # Reverts are rarer and more specific than a change a fix followed, and both more than churn, so they come
    # first when the prompt has little room.
    result.update(state="complete", advisories=revert_rows + broke_rows + churn_rows, history_head=base, since=start,
                  commits_read=len(rows), truncated=truncated, unscreened=sorted(set(paths) - set(screened)))
    return result


def followed(touches):
    """[(commit, the fix after it)], newest first: each commit to a file whose next commit to that file, by
    committer time, is a fix and comes within FOLLOW_DAYS. Each commit is a (time, -position in git's
    listing, sha, REVERT, FIX or None). A revert is never paired: revert history names it. Only the next commit counts, so a fix
    is not laid on every commit of the days before it. The order is by time, not ancestry: on parallel
    branches the commit just before a fix can be one the fix does not descend from."""
    ordered = sorted(touches, reverse=True)
    return [(made, after) for after, made in zip(ordered, ordered[1:])
            if after[3] == FIX and made[3] != REVERT and after[0] - made[0] <= FOLLOW_DAYS * 86400]


def shown(path):
    """A path with its control, format and line-separator characters written out, so none reaches the
    comment raw: no bidi override can reorder a row, and no separator can split one."""
    return "".join(f"\\u{ord(c):04x}" if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c
                   for c in path)


def summary(result):
    if result["state"] == "unavailable":
        return [f"History signals unavailable for this review ({result.get('reason', 'unknown reason')})."]
    lines = [f"History signals (opt-in; base {result['history_head'][:12]}, {result['window_days']} days from "
             f"{result['since']}, {result['commits_read']} of at most {result['max_commits']} commits read)"]
    if result.get("truncated"):
        lines.append("The commit limit was reached, so older commits in the window were not read.")
    advisories = result["advisories"]
    unscreened = result["unscreened"]
    if not advisories and not unscreened:
        return lines + ["No history signals for the selected files."]
    shown_advisories = advisories[:SUMMARY_ROWS]
    shown_unscreened = unscreened[:SUMMARY_ROWS - len(shown_advisories)]
    rows = [f"{shown(a['path'])} — {a['kind']}: {a['detail']}" for a in shown_advisories]
    rows.extend(f"{shown(path)} — not screened (over the path limit or not a diff path)" for path in shown_unscreened)
    lines.extend(f"- {fence(row, 500)}" for row in rows)
    omitted = len(advisories) + len(unscreened) - SUMMARY_ROWS
    if omitted > 0:
        hidden_unscreened = len(unscreened) - len(shown_unscreened)
        suffix = f" ({hidden_unscreened} unscreened)" if hidden_unscreened else ""
        lines.append(f"{omitted} additional history signal entries omitted from this comment{suffix}.")
    return lines
