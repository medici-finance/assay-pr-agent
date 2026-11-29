"""Record posted finding sightings. Link only unambiguous repeats."""
import hashlib
import json
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import os
import sqlite3
import stat
import time

NAME = "outcomes.sqlite3"


def scope(address):
    project, _, number = address.rpartition("/")
    return project, int(number)


def digest(finding):
    return hashlib.sha256(json.dumps([finding["title"], finding["message"]]).encode()).hexdigest()[:16]


def thread_id(head, path, start, end, key):
    return hashlib.sha256(json.dumps([head, path, start, end, key]).encode()).hexdigest()[:24]


def citation(finding, anchors, complete):
    start, end = finding["line"], finding["end_line"]
    result = {"title": finding["title"], "source": [], "unique": False, "context": [], "anchored": False}
    if end - start >= len(anchors) or any(n not in anchors for n in range(start, end + 1)):
        return result
    source = [anchors[n].removesuffix("\n") for n in range(start, end + 1)]
    result["source"] = source
    if not complete or not any(line.strip() for line in source):
        return result

    # A skipped part of the patch could contain another occurrence. Compare complete
    # numbered runs, so a quote cannot be found across the gap between two hunks.
    lines = {n: line.removesuffix("\n") for n, line in anchors.items()}
    first = source[0]
    occurrences = 0
    for n, value in lines.items():
        if value == first and all(line == lines.get(n + offset) for offset, line in enumerate(source)):
            occurrences += 1
            if occurrences > 1:
                return result
    result["unique"] = True
    neighbors = [lines.get(n) for n in (start - 1, end + 1)]
    result["context"] = neighbors
    if all(line and line.strip() for line in neighbors):
        counts = Counter(lines.values())
        result["anchored"] = all(counts[line] == 1 for line in neighbors)
    return result


def matches(earlier, sightings):
    """Link two sightings when each is the other's only candidate."""
    by_source = defaultdict(list)
    for previous, path, start, end, key, raw in earlier:
        prior = json.loads(raw)
        if isinstance(prior, dict) and prior.get("unique"):
            by_source[path, key, tuple(prior["source"])].append(((previous, path, start, end, key), prior))

    pairs = []
    for path, start, end, key, raw in sightings:
        current = json.loads(raw)
        if isinstance(current, dict) and current.get("unique"):
            for identity, prior in by_source[path, key, tuple(current["source"])]:
                if prior["context"] == current["context"] and (
                        start == identity[2] or (prior["anchored"] and current["anchored"])):
                    pairs.append((identity, (path, start, end, key)))
    old_counts = Counter(old for old, _ in pairs)
    new_counts = Counter(new for _, new in pairs)
    return [(old, new) for old, new in pairs if old_counts[old] == new_counts[new] == 1]


@contextmanager
def ledger(state, *, persist):
    database = state / NAME
    if database.is_symlink() or (database.exists() and not database.is_file()):
        raise OSError("The finding ledger must be a regular database file, not a symlink")
    if persist:
        fd = os.open(database, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("The finding ledger must be a regular database file")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    # A read without persist does not create a database file.
    with closing(sqlite3.connect(database if persist or database.exists() else ":memory:")) as db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        legacy = version < 2 and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='findings'").fetchone()
        if legacy:
            db.execute("ALTER TABLE findings RENAME TO original_findings")
        db.execute("""CREATE TABLE IF NOT EXISTS findings (
            project TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, path TEXT NOT NULL,
            start INTEGER NOT NULL, "end" INTEGER NOT NULL, digest TEXT NOT NULL, cited TEXT NOT NULL,
            status TEXT NOT NULL, thread TEXT NOT NULL,
            PRIMARY KEY(project, number, head, path, start, "end", digest))""")
        if legacy:
            # Keep the earlier sightings and reopen classifications inferred without a reliable successor.
            db.executemany("INSERT INTO findings VALUES (?,?,?,?,?,?,?,?,'open',?)", (
                (project, number, head, path, start, end, key, raw, thread_id(head, path, start, end, key))
                for project, number, head, path, start, end, key, raw in db.execute(
                    'SELECT project, number, head, path, start, "end", digest, cited FROM original_findings')
            ))
            db.execute("DROP TABLE original_findings")
        if version < 2:
            db.execute("PRAGMA user_version=2")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reviewed_heads'").fetchone():
            # When each head was first reviewed, including reviews with no findings. Heads recorded
            # before this table existed keep their order, ahead of every timed review.
            db.execute("""CREATE TABLE reviewed_heads (project TEXT NOT NULL, number INTEGER NOT NULL,
                head TEXT NOT NULL, seen REAL NOT NULL, PRIMARY KEY(project, number, head))""")
            db.execute("""INSERT INTO reviewed_heads SELECT project, number, head, MIN(rowid) * 1e-9 FROM findings
                GROUP BY project, number, head""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_open_sighting
                      ON findings(project, number, thread) WHERE status='open'""")
        yield db
        if persist:
            db.commit()


def publication_plan(address, head, findings, anchors, complete_paths):
    """Capture the reviewed sightings without opening the ledger."""
    project, number = scope(address)
    rows = [(f["path"], f["line"], f["end_line"], digest(f),
             json.dumps(citation(f, anchors.get(f["path"], {}), f["path"] in complete_paths))) for f in findings]
    # Captured before the post, so commits that arrive out of order keep the order of the reviews.
    return dict(project=project, number=number, head=head, rows=rows, seen=time.time())


def apply(db, plan):
    if isinstance(plan, (tuple, list)):
        # Preserve sightings from an older queued comment and discard its inferred outcomes.
        project, number, head, _, rows = plan
    else:
        project, number, head, rows = (plan[key] for key in ("project", "number", "head", "rows"))
    seen = plan.get("seen") if isinstance(plan, dict) else None
    if not isinstance(seen, float):
        seen = time.time()

    # The first review of a head places it in the change's history, even when it found nothing.
    db.execute("""INSERT INTO reviewed_heads VALUES (?,?,?,?)
        ON CONFLICT(project, number, head) DO UPDATE SET seen=MIN(seen, excluded.seen)""", (project, number, head, seen))
    recorded = {tuple(row[:4]): row[4] for row in db.execute(
        'SELECT path, start, "end", digest, cited FROM findings WHERE project=? AND number=? AND head=?',
        (project, number, head))}
    earlier = db.execute("""SELECT head, path, start, "end", digest, cited FROM findings
                         WHERE project=? AND number=? AND head<>? AND status='open'""",
                         (project, number, head)).fetchall()
    # One identity is one sighting, even if the review repeated a finding.
    new = list({tuple(row[:4]): row for row in rows if tuple(row[:4]) not in recorded}.values())
    for path, start, end, key, raw in rows:
        identity = (path, start, end, key)
        if identity not in recorded:
            continue
        prior, current = json.loads(recorded[identity]), json.loads(raw)
        if (isinstance(prior, dict) and isinstance(current, dict) and current.get("unique")
                and not prior.get("unique")
                and (not prior.get("source") or prior["source"] == current["source"])):
            db.execute("""UPDATE findings SET cited=?
                WHERE project=? AND number=? AND head=? AND path=? AND start=? AND "end"=? AND digest=?""",
                (raw, project, number, head, *identity))

    added = set()
    for path, start, end, key, raw in new:
        inserted = db.execute("""INSERT OR IGNORE INTO findings
            (project, number, head, path, start, "end", digest, cited, status, thread)
            VALUES (?,?,?,?,?,?,?,?,'open',?)""",
            (project, number, head, path, start, end, key, raw, thread_id(head, path, start, end, key)))
        if inserted.rowcount:
            added.add((path, start, end, key))

    # A same-head rerun can make an open sighting's citation unique. If it has not been
    # linked yet, it can now be linked to an earlier sighting like a new one.
    rechecked = {}
    for identity, raw in recorded.items():
        stored = db.execute("""SELECT cited FROM findings WHERE project=? AND number=? AND head=? AND path=?
            AND start=? AND "end"=? AND digest=? AND status='open' AND thread=?""",
            (project, number, head, *identity, thread_id(head, *identity))).fetchone()
        before, after = json.loads(raw), json.loads(stored[0]) if stored else None
        if (isinstance(before, dict) and isinstance(after, dict) and after.get("unique")
                and not before.get("unique")):
            rechecked[identity] = stored[0]
    added.update(rechecked)
    # Recompute from the ledger on a queued retry. The stored plan contains the original sightings.
    links = matches(earlier, new + [(*identity, raw) for identity, raw in rechecked.items()])

    def order(row_head, identity):
        """When the sighting's head was first reviewed, and the sighting's thread if it is open."""
        return db.execute("""SELECT h.seen, h.rowid, f.thread FROM findings f JOIN reviewed_heads h
            ON h.project=f.project AND h.number=f.number AND h.head=f.head WHERE f.project=? AND f.number=?
            AND f.head=? AND f.path=? AND f.start=? AND f."end"=? AND f.digest=? AND f.status='open'""",
            (project, number, row_head, *identity)).fetchone()

    where = 'WHERE project=? AND number=? AND head=? AND path=? AND start=? AND "end"=? AND digest=?'
    for previous, target in links:
        other, mine = order(previous[0], previous[1:]), order(head, target)
        if target not in added or other is None or mine is None:
            continue
        if other[:2] < mine[:2]:
            # The sighting from the head reviewed first is the one repeated; the later one continues its thread.
            db.execute(f"UPDATE findings SET status='repeated' {where}", (project, number, *previous))
            db.execute(f"UPDATE findings SET thread=? {where}", (other[2], project, number, head, *target))
        else:
            # This head was reviewed before the open sighting's head, as when an earlier review
            # commits late or a force-reset returns to it. Its sighting joins that thread.
            db.execute(f"UPDATE findings SET status='repeated', thread=? {where}",
                       (other[2], project, number, head, *target))
        added.discard(target)

    counts = {"open": 0, "repeated": 0}
    counts.update(db.execute("SELECT status, COUNT(*) FROM findings WHERE project=? AND number=? GROUP BY status",
                             (project, number)))
    return counts


def commit(state, plan):
    with ledger(state, persist=True) as db:
        return apply(db, plan)
