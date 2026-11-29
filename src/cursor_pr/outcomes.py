"""Record posted finding sightings. Link only unambiguous repeats."""
import hashlib
import json
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import fcntl
import os
import sqlite3
import stat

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
    result = {"title": finding["title"], "message": finding["message"],
              "source": [], "unique": False, "context": [], "anchored": False}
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
    # A preview for the first post does not create a database file.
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
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_open_sighting
                      ON findings(project, number, thread) WHERE status='open'""")
        db.execute("""CREATE TABLE IF NOT EXISTS finding_dispositions (
            project TEXT NOT NULL, number INTEGER NOT NULL, thread TEXT NOT NULL, head TEXT NOT NULL,
            disposition TEXT NOT NULL CHECK(disposition IN ('fixed','dismissed')),
            PRIMARY KEY(project, number, thread))""")
        yield db
        if persist:
            db.commit()


def publication_plan(address, head, findings, anchors, complete_paths):
    """Capture the reviewed sightings without opening the ledger."""
    project, number = scope(address)
    rows = [(f["path"], f["line"], f["end_line"], digest(f),
             json.dumps(citation(f, anchors.get(f["path"], {}), f["path"] in complete_paths))) for f in findings]
    return dict(project=project, number=number, head=head, rows=rows)


def prepare(state, address, head, findings, anchors, complete_paths):
    """Prepare a plan and preview its counts without writing to the ledger."""
    plan = publication_plan(address, head, findings, anchors, complete_paths)
    return preview(state, plan), plan


def apply(db, plan):
    if isinstance(plan, (tuple, list)):
        # Preserve sightings from an older queued comment and discard its inferred outcomes.
        project, number, head, _, rows = plan
    else:
        project, number, head, rows = (plan[key] for key in ("project", "number", "head", "rows"))

    recorded = {tuple(row[:4]): row[4] for row in db.execute(
        'SELECT path, start, "end", digest, cited FROM findings WHERE project=? AND number=? AND head=?',
        (project, number, head))}
    earlier = db.execute("""SELECT head, path, start, "end", digest, cited FROM findings
                         WHERE project=? AND number=? AND head<>? AND status='open'""",
                         (project, number, head))
    new = [row for row in rows if tuple(row[:4]) not in recorded]
    # Recompute from the ledger on a queued retry. The stored plan contains the original sightings.
    links = matches(earlier, new)

    for path, start, end, key, raw in rows:
        identity = (path, start, end, key)
        if identity not in recorded:
            continue
        prior, current = json.loads(recorded[identity]), json.loads(raw)
        if not (isinstance(prior, dict) and isinstance(current, dict)):
            continue
        if (current.get("unique") and not prior.get("unique")
                and (not prior.get("source") or prior["source"] == current["source"])):
            cited = raw
        elif "message" not in prior and "message" in current:
            # A sighting recorded before messages were kept. The digest covers the
            # title and message, so the same identity carries the same message.
            cited = json.dumps(dict(prior, message=current["message"]))
        else:
            continue
        db.execute("""UPDATE findings SET cited=?
            WHERE project=? AND number=? AND head=? AND path=? AND start=? AND "end"=? AND digest=?""",
            (cited, project, number, head, *identity))

    added = set()
    for path, start, end, key, raw in new:
        inserted = db.execute("""INSERT OR IGNORE INTO findings
            (project, number, head, path, start, "end", digest, cited, status, thread)
            VALUES (?,?,?,?,?,?,?,?,'open',?)""",
            (project, number, head, path, start, end, key, raw, thread_id(head, path, start, end, key)))
        if inserted.rowcount:
            added.add((path, start, end, key))

    for previous, target in links:
        if target not in added:
            continue
        prior_key = (project, number, *previous)
        predecessor = db.execute("""SELECT thread FROM findings
            WHERE project=? AND number=? AND head=? AND path=? AND start=? AND "end"=? AND digest=? AND status='open'""",
            prior_key).fetchone()
        if predecessor is not None:
            db.execute("""UPDATE findings SET status='repeated'
                WHERE project=? AND number=? AND head=? AND path=? AND start=? AND "end"=? AND digest=?""", prior_key)
            db.execute("""UPDATE findings SET thread=?
                WHERE project=? AND number=? AND head=? AND path=? AND start=? AND "end"=? AND digest=?""",
                (predecessor[0], project, number, head, *target))
            added.remove(target)

    return summary(db, project, number)


def summary(db, project, number):
    counts = {"open": 0, "repeated": 0, "fixed": 0, "dismissed": 0}
    counts.update(db.execute("SELECT status, COUNT(*) FROM findings WHERE project=? AND number=? GROUP BY status",
                             (project, number)))
    counts.update(db.execute("""SELECT d.disposition, COUNT(*) FROM findings f JOIN finding_dispositions d
        ON d.project=f.project AND d.number=f.number AND d.thread=f.thread AND d.head=f.head
        WHERE f.project=? AND f.number=? AND f.status='open'
        GROUP BY d.disposition""", (project, number)))
    confirmed = counts["fixed"] + counts["dismissed"]
    counts["open"] -= confirmed
    return dict(counts, accept_rate=100 * counts["fixed"] / confirmed if confirmed else None)


def disposition_report(state, address):
    project, number = scope(address)
    with ledger(state, persist=False) as db:
        findings = []
        rows = db.execute("""SELECT f.thread, f.head, f.path, f.start, f."end", f.cited, COALESCE(d.disposition,'pending')
            FROM findings f LEFT JOIN finding_dispositions d
            ON d.project=f.project AND d.number=f.number AND d.thread=f.thread AND d.head=f.head
            WHERE f.project=? AND f.number=? AND f.status='open' ORDER BY f.path, f.start, f."end", f.thread""",
            (project, number))
        for thread, head, path, start, end, raw, disposition in rows:
            citation = json.loads(raw)
            details = citation if isinstance(citation, dict) else {}
            findings.append(dict(id=thread, head=head, path=path, line=start, end_line=end,
                                 title=details.get("title"), message=details.get("message"), disposition=disposition))
        return {"outcomes": summary(db, project, number), "findings": findings}


def record_disposition(state, address, thread, head, disposition):
    project, number = scope(address)
    with publication_lock(state, f"{project}/{number}"), ledger(state, persist=True) as db:
        sighting = db.execute("""SELECT head FROM findings
            WHERE project=? AND number=? AND thread=? AND status='open'""", (project, number, thread)).fetchone()
        if sighting is None:
            raise ValueError("Unknown finding for this change")
        if sighting[0] != head:
            raise ValueError("The latest recorded sighting has a different head. List the findings again.")
        if disposition == "pending":
            db.execute("DELETE FROM finding_dispositions WHERE project=? AND number=? AND thread=?",
                       (project, number, thread))
        else:
            db.execute("""INSERT INTO finding_dispositions VALUES (?,?,?,?,?)
                ON CONFLICT(project,number,thread) DO UPDATE SET head=excluded.head, disposition=excluded.disposition""",
                (project, number, thread, head, disposition))
        return summary(db, project, number)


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
    lock = os.open(locks / key, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise OSError("The finding ledger lock must be a regular file")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)
