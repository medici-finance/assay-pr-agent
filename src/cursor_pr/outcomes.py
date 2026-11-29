"""What becomes of posted findings: fixed, left unchanged, gone from the change, or raised again at a later review.

`fixed` needs evidence that the cited code changed: the later diff shows the cited place, next to a
neighboring line recorded when the finding was posted, holding other code. Code that left the diff
without such evidence (the change to that file or hunk was reverted, or a rebase moved it into the
base) is `gone`, and does not count as fixed.
"""
import hashlib
import json
from collections import Counter
from contextlib import closing, contextmanager
import fcntl
import os
import sqlite3

NAME = "outcomes.sqlite3"
# A finding raised again is tracked by its newer row, so only open and unaddressed rows are resolved again.
OPEN = ("open", "unaddressed")


def digest(finding):
    return hashlib.sha256((finding["title"] + "\n" + finding["message"]).encode()).hexdigest()[:16]


def normalize(line):
    return line.rstrip("\r\n") if line.strip() else ""


def shown_lines(anchors, *, exact=True):
    return [(n, text if exact else text.lstrip())
            for n, value in sorted(anchors.items()) if (text := normalize(value))]


def source_lines(shown, anchors):
    return [anchors[n].rstrip("\r\n") for n in range(shown[0][0], shown[-1][0] + 1)]


def occurrences(shown, quoted, anchors, source=None):
    for start in range(len(shown) - len(quoted) + 1):
        window = shown[start:start + len(quoted)]
        if [text for _, text in window] == quoted and contiguous(anchors, window[0][0], window[-1][0]):
            if source is None or source_lines(window, anchors) == source:
                yield start


def contiguous(numbers, low, high):
    return high - low < len(numbers) and all(n in numbers for n in range(low, high + 1))


def context(shown, start, end, anchors):
    before = shown[start - 1][1] if start and contiguous(anchors, shown[start - 1][0], shown[start][0]) else ""
    after = (shown[end][1] if end < len(shown) and contiguous(anchors, shown[end - 1][0], shown[end][0]) else "")
    return before, after


def cited(finding, anchors):
    """Keep the cited code and the visible neighbors within the same hunk."""
    numbers = anchors.get(finding["path"], {})
    shown = shown_lines(numbers)
    before = sum(n < finding["line"] for n, _ in shown)
    through = sum(n <= finding["end_line"] for n, _ in shown)
    if through == before or not contiguous(numbers, finding["line"], finding["end_line"]):
        return {"lines": [], "context": ("", ""), "duplicates": False, "exact": True}
    window = shown[before:through]
    quoted = [text for _, text in window]
    source = source_lines(window, numbers)
    neighbors = context(shown, before, through, numbers)
    texts = [text for _, text in shown]
    return {"lines": quoted, "source": source, "context": neighbors,
            "fix_context": [text if text and texts.count(text) == 1 else "" for text in neighbors],
            "duplicates": sum(1 for _ in occurrences(shown, quoted, numbers, source)) > 1, "exact": True}


def citation_span(prior, shown, anchors):
    """Find the visible portion of the original location using its unique neighbors."""
    texts = [text for _, text in shown]
    neighbors = recorded_context(prior)
    before, after = (texts.index(text) if text and texts.count(text) == 1 else None for text in neighbors)
    if before is not None and after is not None:
        if before < after and contiguous(anchors, shown[before][0], shown[after][0]):
            return before + 1, after, "both"
    elif before is not None:
        end = before + 1
        while end < len(shown) and contiguous(anchors, shown[end - 1][0], shown[end][0]):
            end += 1
        return before + 1, end, "before"
    elif after is not None:
        start = after
        while start and contiguous(anchors, shown[start - 1][0], shown[start][0]):
            start -= 1
        return start, after, "after"
    return None


def same_context(old, current):
    return any(before and before == after for before, after in zip(old, current, strict=True))


def recorded_context(prior):
    if prior.get("exact"):
        return prior.get("fix_context", ("", ""))
    return tuple(text if adjacent else "" for text, adjacent
                 in zip(prior["context"], prior.get("adjacent", (False, False)), strict=True))


def disposition(prior, anchors, start):
    """Classify the visible source after checking it is at the recorded location."""
    if isinstance(prior, list):
        return "unaddressed" if len(prior) == 1 and " ".join(anchors.get(start, "").split()) == prior[0] else "gone"
    shown = shown_lines(anchors, exact=prior.get("exact", False))
    quoted = prior["lines"]
    matches = list(occurrences(shown, quoted, anchors, prior.get("source")))
    if span := citation_span(prior, shown, anchors):
        low, high, side = span
        relocated = False
        for index in matches:
            end = index + len(quoted)
            if low <= index and end <= high:
                if side == "both" or (side == "before" and index == low) or (side == "after" and end == high):
                    return "unaddressed"
                relocated = True
        # With only one anchor, relocated identical code leaves the original location ambiguous.
        if prior.get("exact") and not relocated and (side == "both" or high - low >= len(quoted)):
            return "fixed"
    elif not any(recorded_context(prior)) and not prior["duplicates"] and len(matches) == 1:
        if shown[matches[0]][0] == start:
            return "unaddressed"
    return "gone"


def matches_bracketed_location(finding, prior, anchors):
    """Use the source between both old neighbors to compare different citation ranges."""
    shown = shown_lines(anchors, exact=prior.get("exact", False))
    span = citation_span(prior, shown, anchors)
    if not span or span[2] != "both":
        return False
    low, high, _ = span
    if low == high:
        return False
    first, last = finding["line"], finding["end_line"]
    inside_first, inside_last = shown[low][0], shown[high - 1][0]
    if last < inside_first or first > inside_last:
        return False
    quoted = prior["lines"]
    region = shown[low:high]
    matches = list(occurrences(region, quoted, anchors, prior.get("source")))
    # A nearby new warning must not take over an unchanged original occurrence.
    if matches:
        if len(matches) != 1:
            return False
        index = matches[0]
        old_first, old_last = region[index][0], region[index + len(quoted) - 1][0]
        return (first <= old_first <= old_last <= last) or (old_first <= first <= last <= old_last)
    if shown[low - 1][0] <= first <= inside_first <= inside_last <= last <= shown[high][0]:
        return True
    if not inside_first <= first <= last <= inside_last:
        return False
    # A narrower citation must itself match part of the old quote, even if other lines shifted.
    # A unique line in both ranges lets us locate that part without guessing among identical lines.
    narrowed = [line for number, line in region if first <= number <= last]
    before, after = Counter(quoted), Counter(line for _, line in region)
    for offset, line in enumerate(narrowed):
        if before[line] == after[line] == 1:
            start = quoted.index(line) - offset
            return start >= 0 and quoted[start:start + len(narrowed)] == narrowed
    return False


def repeated_at(path, start, old, prior, evidence, anchors):
    range_match = None
    for index, (finding, key, current) in enumerate(evidence):
        if finding["path"] != path or key != old:
            continue
        if isinstance(prior, list):
            if finding["line"] == start and prior == [" ".join(line.split()) for line in current["lines"]]:
                return index
            continue
        exact = prior.get("exact", False)
        lines = current["lines"] if exact else [line.lstrip() for line in current["lines"]]
        neighbors = recorded_context(current)
        if not exact:
            neighbors = [line.lstrip() for line in neighbors]
        old_context = recorded_context(prior)
        anchored = same_context(old_context, neighbors)
        bracketed = all(old and old == new for old, new in zip(old_context, neighbors, strict=True))
        same_line = not any(old_context) and not prior["duplicates"] and not current["duplicates"] and finding["line"] == start
        if bracketed or (prior["lines"] == lines and not current["duplicates"] and (anchored or same_line)):
            return index
        if range_match is None and lines and matches_bracketed_location(finding, prior, anchors):
            range_match = index
    return range_match


@contextmanager
def ledger(state, *, persist):
    database = state / NAME
    if persist:
        fd = os.open(database, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    # A preview for the first post does not create a database file.
    with closing(sqlite3.connect(database if persist or database.exists() else ":memory:")) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS findings (
            project TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, path TEXT NOT NULL,
            start INTEGER NOT NULL, "end" INTEGER NOT NULL, digest TEXT NOT NULL, cited TEXT NOT NULL,
            status TEXT NOT NULL, later_head TEXT, PRIMARY KEY(project, number, head, path, start, digest))""")
        if db.execute("PRAGMA user_version").fetchone()[0] < 1:
            # Rows resolved before version 1 were `fixed` as soon as the cited line left the diff.
            # That is what `gone` means now: no evidence that the code changed.
            db.execute("UPDATE findings SET status='gone' WHERE status='fixed'")
            db.execute("PRAGMA user_version=1")
        yield db
        if persist:
            db.commit()


def prepare(state, address, head, findings, anchors, changed_paths=None, complete_paths=None):
    """Preview the summary and prepare the affected rows for the post-publication write."""
    project, _, number = address.rpartition("/")
    number = int(number)
    with ledger(state, persist=False) as db:
        evidence = [(f, digest(f), cited(f, anchors)) for f in findings]
        unmatched = evidence.copy()
        earlier = db.execute("""SELECT head, path, start, digest, cited, status, later_head FROM findings
                             WHERE project=? AND number=? AND head<>?
                             AND (status IN (?,?) OR (status IN ('fixed', 'gone') AND later_head=?)) ORDER BY rowid DESC""",
                             (project, number, head, *OPEN, head)).fetchall()
        updates = []
        for previous, path, start, old, raw, status_before, later_before in earlier:
            reverted = changed_paths is not None and path not in changed_paths
            # A present but unshown file might have been deselected or skipped for the budget.
            if not reverted and not anchors.get(path):
                continue
            prior = json.loads(raw)
            cited_lines = prior if isinstance(prior, list) else prior["lines"]
            repeated = repeated_at(path, start, old, prior, unmatched, anchors.get(path, {})) if cited_lines else None
            if repeated is not None and not reverted:
                unmatched.pop(repeated)
                status = "repeated"
            elif status_before not in OPEN or (not reverted and complete_paths is not None and path not in complete_paths):
                continue
            elif reverted or not cited_lines:
                status = "gone"
            else:
                status = disposition(prior, anchors[path], start)
            updates.append((status, previous, path, start, old, status_before, later_before))
        rows = [(f["path"], f["line"], f["end_line"], key, json.dumps(current)) for f, key, current in evidence]
        plan = (project, number, head, updates, rows)
        return apply(db, plan), plan


def enrich_citation(db, identity, end, raw):
    """Preserve a finding's state while adding context discovered on the same head."""
    previous_end, previous_raw = db.execute(
        'SELECT "end", cited FROM findings WHERE project=? AND number=? AND head=? AND path=? AND start=? AND digest=?',
        identity,
    ).fetchone()
    previous, current = json.loads(previous_raw), json.loads(raw)
    if not current["lines"]:
        return
    if isinstance(previous, dict) and previous["lines"]:
        if previous_end > end or current["lines"][:len(previous["lines"])] != previous["lines"]:
            return
        neighbors = list(current["context"])
        unique = list(recorded_context(current))
        # A wider citation keeps its own following neighbor and duplicate count.
        for index, text in enumerate(previous["context"] if previous_end == end else previous["context"][:1]):
            if not neighbors[index]:
                neighbors[index] = text
                unique[index] = recorded_context(previous)[index]
            elif text == neighbors[index] and not recorded_context(previous)[index]:
                unique[index] = ""
        current.update(context=neighbors, fix_context=unique,
                       duplicates=current["duplicates"] or (previous_end == end and previous["duplicates"]))
    db.execute('UPDATE findings SET "end"=?, cited=? WHERE project=? AND number=? AND head=? AND path=? AND start=? AND digest=?',
               (end, json.dumps(current), *identity))


def apply(db, plan):
    project, number, head, updates, rows = plan
    # A prepared retry cannot overwrite an outcome advanced by another published review.
    for status, previous, path, start, old, status_before, later_before in updates:
        db.execute("""UPDATE findings SET status=?, later_head=?
                      WHERE project=? AND number=? AND head=? AND path=? AND start=? AND digest=?
                      AND ((status=? AND later_head IS ?)
                           OR (status IN ('unaddressed', 'fixed', 'gone') AND later_head=? AND ?='repeated'))""",
                   (status, head, project, number, previous, path, start, old, status_before, later_before, head, status))
    for path, start, end, key, raw in rows:
        inserted = db.execute("INSERT OR IGNORE INTO findings VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (project, number, head, path, start, end, key, raw, "open", None))
        if not inserted.rowcount:
            enrich_citation(db, (project, number, head, path, start, key), end, raw)
    counts = dict.fromkeys(("fixed", "unaddressed", "gone", "repeated", "open"), 0)
    for status, n in db.execute("SELECT status, COUNT(*) FROM findings WHERE project=? AND number=? GROUP BY status",
                                (project, number)):
        counts[status] = n
    settled = counts["fixed"] + counts["unaddressed"]
    return dict(counts, accept_rate=round(100 * counts["fixed"] / settled) if settled else None)


def preview(state, plan):
    with ledger(state, persist=False) as db:
        return apply(db, plan)


def commit(state, plan):
    with ledger(state, persist=True) as db:
        return apply(db, plan)


@contextmanager
def publication_lock(state, address):
    """Serialize outcome previews with publication for a single forge change."""
    locks = state / "outcome-locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(address.encode()).hexdigest()
    with (locks / key).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
