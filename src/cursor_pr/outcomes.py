"""What becomes of posted findings: fixed, left unchanged, gone from the change, or raised again at a later review.

`fixed` needs evidence that the cited code changed: the later diff shows the cited place, next to a
neighboring line recorded when the finding was posted, holding other code. Code that left the diff
without such evidence (the change to that file or hunk was reverted, or a rebase moved it into the
base) is `gone`, and does not count as fixed.
"""
import hashlib
import json
from contextlib import closing, contextmanager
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


def occurrences(shown, quoted, anchors):
    for start in range(len(shown) - len(quoted) + 1):
        window = shown[start:start + len(quoted)]
        if [text for _, text in window] == quoted and contiguous(anchors, window[0][0], window[-1][0]):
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
    quoted = [text for _, text in shown[before:through]]
    neighbors = context(shown, before, through, numbers)
    texts = [text for _, text in shown]
    return {"lines": quoted, "context": neighbors,
            "fix_context": [text if text and texts.count(text) == 1 else "" for text in neighbors],
            "duplicates": sum(1 for _ in occurrences(shown, quoted, numbers)) > 1, "exact": True}


def replaced_in_diff(prior, anchors):
    """Whether this diff shows the cited place holding other code: evidence that the code changed.

    A recorded neighbor that was adjacent to the cited lines must appear exactly once, and the next
    shown line on the cited side, in the same hunk, must not be the cited line.
    """
    # Earlier ledgers stripped indentation and cannot prove that source changed.
    if not prior.get("exact"):
        return False
    shown = shown_lines(anchors)
    texts = [text for _, text in shown]
    for side, neighbor in enumerate(prior.get("fix_context", ())):
        if not neighbor or texts.count(neighbor) != 1:
            continue
        index = texts.index(neighbor)
        other = index + 1 if side == 0 else index - 1
        if not 0 <= other < len(shown):
            continue
        low, high = sorted((shown[index][0], shown[other][0]))
        expected = prior["lines"][0] if side == 0 else prior["lines"][-1]
        if contiguous(anchors, low, high) and texts[other] != expected:
            return True
    return False


def same_context(old, current):
    return any(before and before == after for before, after in zip(old, current, strict=True))


def recorded_context(prior):
    if prior.get("exact"):
        return prior["context"]
    return tuple(text if adjacent else "" for text, adjacent
                 in zip(prior["context"], prior.get("adjacent", (False, False)), strict=True))


def still_shown(prior, anchors, start):
    """Whether this diff still shows the cited lines, at the cited place when they occur more than once."""
    if isinstance(prior, list):
        return len(prior) == 1 and " ".join(anchors.get(start, "").split()) == prior[0]
    shown = shown_lines(anchors, exact=prior.get("exact", False))
    quoted = prior["lines"]
    matches = list(occurrences(shown, quoted, anchors))
    old = recorded_context(prior)
    if not any(old):
        return not prior["duplicates"] and len(matches) == 1 and shown[matches[0]][0] == start
    return any(same_context(old, context(shown, index, index + len(quoted), anchors)) for index in matches)


def repeated_at(path, start, old, prior, evidence):
    for index, (finding, key, current) in enumerate(evidence):
        if finding["path"] != path or key != old:
            continue
        if isinstance(prior, list):
            if finding["line"] == start and prior == [" ".join(line.split()) for line in current["lines"]]:
                return index
            continue
        exact = prior.get("exact", False)
        lines = current["lines"] if exact else [line.lstrip() for line in current["lines"]]
        neighbors = current["context"] if exact else [line.lstrip() for line in current["context"]]
        old_context = recorded_context(prior)
        same_place = (same_context(old_context, neighbors) if any(old_context)
                      else not prior["duplicates"] and not current["duplicates"] and finding["line"] == start)
        if prior["lines"] == lines and same_place:
            return index
    return None


@contextmanager
def ledger(state, *, persist):
    database = state / NAME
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


def prepare(state, address, head, findings, anchors, changed_paths=None):
    """Preview the summary and prepare the affected rows for the post-publication write."""
    project, _, number = address.rpartition("/")
    number = int(number)
    with ledger(state, persist=False) as db:
        evidence = [(f, digest(f), cited(f, anchors)) for f in findings]
        unmatched = evidence.copy()
        earlier = db.execute("""SELECT head, path, start, digest, cited, status, later_head FROM findings
                             WHERE project=? AND number=? AND head<>? AND status IN (?,?) ORDER BY rowid DESC""",
                             (project, number, head, *OPEN)).fetchall()
        updates = []
        for previous, path, start, old, raw, status_before, later_before in earlier:
            reverted = changed_paths is not None and path not in changed_paths
            # A present but unshown file might have been deselected or skipped for the budget.
            if not reverted and not anchors.get(path):
                continue
            prior = json.loads(raw)
            cited_lines = prior if isinstance(prior, list) else prior["lines"]
            repeated = repeated_at(path, start, old, prior, unmatched) if cited_lines else None
            if reverted or not cited_lines:
                status = "gone"
            elif repeated is not None:
                unmatched.pop(repeated)
                status = "repeated"
            elif still_shown(prior, anchors[path], start):
                status = "unaddressed"
            elif not isinstance(prior, list) and replaced_in_diff(prior, anchors[path]):
                status = "fixed"
            else:
                # The cited code left the diff and the diff does not show what replaced it: a revert or a
                # rebase looks the same as a fix that restored the base's code, so none of them counts.
                status = "gone"
            updates.append((status, previous, path, start, old, status_before, later_before))
        rows = [(f["path"], f["line"], f["end_line"], key, json.dumps(current)) for f, key, current in evidence]
        plan = (project, number, head, updates, rows)
        return apply(db, plan), plan


def apply(db, plan):
    project, number, head, updates, rows = plan
    # A prepared retry cannot overwrite an outcome advanced by another published review.
    for status, previous, path, start, old, status_before, later_before in updates:
        db.execute("""UPDATE findings SET status=?, later_head=?
                      WHERE project=? AND number=? AND head=? AND path=? AND start=? AND digest=?
                      AND ((status=? AND later_head IS ?)
                           OR (status='unaddressed' AND later_head=? AND ?='repeated'))""",
                   (status, head, project, number, previous, path, start, old, status_before, later_before, head, status))
    for row in rows:
        db.execute("INSERT OR IGNORE INTO findings VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (project, number, head, *row, "open", None))
    counts = dict.fromkeys(("fixed", "unaddressed", "gone", "repeated", "open"), 0)
    for status, n in db.execute("SELECT status, COUNT(*) FROM findings WHERE project=? AND number=? GROUP BY status",
                                (project, number)):
        counts[status] = n
    settled = counts["fixed"] + counts["unaddressed"]
    return dict(counts, accept_rate=round(100 * counts["fixed"] / settled) if settled else None)


def commit(state, plan):
    with ledger(state, persist=True) as db:
        return apply(db, plan)
