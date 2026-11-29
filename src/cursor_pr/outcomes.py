"""Record posted finding sightings. Link only unambiguous repeats."""
import hashlib
import json
import math
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import fcntl
import os
import sqlite3
import stat
import sys
import time

NAME = "outcomes.sqlite3"
VERSION = 3
# A stalled run must not hold up the commits of others.
LOCK_WAIT_SECONDS = 10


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
    # Whether the whole patch of the file was shown, so the quote's uniqueness was really checked.
    result["complete"] = bool(complete)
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


def loaded(raw):
    """A stored citation, or None for one that cannot be read."""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def linkable(raw):
    """The citation if it can identify a repeat; a stored row that cannot be read stays unlinked."""
    cited = loaded(raw)
    try:
        if isinstance(cited, dict) and cited.get("unique"):
            source = tuple(cited["source"])
            hash(source)
            return dict(cited, source=source, context=list(cited["context"]), anchored=bool(cited["anchored"]))
    except (TypeError, ValueError, KeyError):
        pass
    return None


def set_aside_unsupported(database):
    """Move a ledger written by a pre-release build, or a file that is not a database, out of the way.

    Nothing is migrated. A ledger from a newer build is left alone and refused when it is opened.
    Runs that set a ledger aside take turns, so none can move a ledger another has just started.
    """
    lock = os.open(database.with_name(f"{database.name}.lock"), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise OSError("The finding ledger lock must be a regular file")
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Another run is setting the finding ledger aside") from None
                time.sleep(0.05)
        if not database.exists():
            return
        with closing(sqlite3.connect(database)) as db:
            try:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                unsupported = version < VERSION and db.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            except sqlite3.DatabaseError as err:
                if type(err) is not sqlite3.DatabaseError:  # A busy or locked ledger is not set aside.
                    raise
                unsupported = True
        if not unsupported:
            return
        aside = database.with_name(f"{database.name}.unsupported-{time.time_ns()}")
        os.rename(database, aside)
    finally:
        os.close(lock)
    print(f"cursor-review: set aside an unsupported finding ledger as {aside.name}", file=sys.stderr)


@contextmanager
def ledger(state, *, persist):
    """Open the ledger of facts: each posted sighting and when each head was first reviewed."""
    database = state / NAME
    if database.is_symlink() or (database.exists() and not database.is_file()):
        raise OSError("The finding ledger must be a regular database file, not a symlink")
    if persist:
        if database.exists():
            set_aside_unsupported(database)
        fd = os.open(database, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("The finding ledger must be a regular database file")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    if not persist:
        # A read takes no write lock, so it never holds up a commit, and it writes nothing.
        if database.exists():
            # Not read-only: SQLite must be able to roll back a journal a crashed writer left behind.
            with closing(sqlite3.connect(database)) as db:
                # One snapshot for both checks, so a ledger being created is seen whole or not at all.
                db.execute("BEGIN")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                tables = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
                db.rollback()
                if version == VERSION:
                    yield db
                    return
                if tables:
                    raise OSError("The finding ledger was written by an unsupported build")
        with closing(sqlite3.connect(":memory:")) as db:
            create(db)
            yield db
        return
    with closing(sqlite3.connect(database)) as db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != VERSION:
            if db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]:
                raise OSError("The finding ledger was written by an unsupported build")
            create(db)
        yield db
        db.commit()


def create(db):
    db.execute("""CREATE TABLE findings (
        project TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, path TEXT NOT NULL,
        start INTEGER NOT NULL, "end" INTEGER NOT NULL, digest TEXT NOT NULL, cited TEXT NOT NULL,
        PRIMARY KEY(project, number, head, path, start, "end", digest))""")
    db.execute("""CREATE TABLE reviewed_heads (project TEXT NOT NULL, number INTEGER NOT NULL,
        head TEXT NOT NULL, seen REAL NOT NULL, PRIMARY KEY(project, number, head))""")
    db.execute(f"PRAGMA user_version={VERSION}")


def publication_plan(address, head, findings, anchors, complete_paths, *, seen=None):
    """Capture the reviewed sightings without opening the ledger."""
    project, number = scope(address)
    rows = [(f["path"], f["line"], f["end_line"], digest(f),
             json.dumps(citation(f, anchors.get(f["path"], {}), f["path"] in complete_paths))) for f in findings]
    # When the review started, so reviews that finish or commit out of order keep their order.
    return dict(project=project, number=number, head=head, rows=rows, seen=time.time() if seen is None else seen)


def apply(db, plan):
    """Record the plan's facts. Nothing derived from other sightings is stored."""
    project, number, head, rows = (plan[key] for key in ("project", "number", "head", "rows"))
    seen = plan.get("seen")
    if not isinstance(seen, float) or not math.isfinite(seen):
        seen = time.time()

    # The first review of a head places it in the change's history, even when it found nothing.
    db.execute("""INSERT INTO reviewed_heads VALUES (?,?,?,?)
        ON CONFLICT(project, number, head) DO UPDATE SET seen=MIN(seen, excluded.seen)""", (project, number, head, seen))
    recorded = {tuple(row[:4]): row[4] for row in db.execute(
        'SELECT path, start, "end", digest, cited FROM findings WHERE project=? AND number=? AND head=?',
        (project, number, head))}
    for path, start, end, key, raw in rows:
        identity = (path, start, end, key)
        if identity not in recorded:
            db.execute("INSERT INTO findings VALUES (?,?,?,?,?,?,?,?)", (project, number, head, *identity, raw))
            recorded[identity] = raw
            continue
        merged = merge(loaded(recorded[identity]), loaded(raw))
        if merged is not None:
            db.execute("""UPDATE findings SET cited=?
                WHERE project=? AND number=? AND head=? AND path=? AND start=? AND "end"=? AND digest=?""",
                (merged, project, number, head, *identity))
            recorded[identity] = merged
    return project, number


EVIDENCE = ("source", "unique", "context", "anchored")


def merge(prior, current):
    """The stored citation after a same-head rerun, or None to keep the stored one.

    The stored citation keeps every distinct citation of the sighting under `citations`, and
    the rest of it is a pure function of that set, so any arrival order gives the same result:

    - It is conflicted, non-unique and unlinkable when the set holds two different quotes (partial
      or complete) or two complete citations whose quote, uniqueness or neighbouring lines differ.
    - Otherwise it is a complete citation if there is one, else a partial one with a quote, else
      any of them. Complete citations that differ only in `anchored` agree: a same-line link never
      needs unique neighbours, and a moved-line link takes the weaker value, so `anchored` holds
      only if every complete citation found both neighbours unique.
    """
    if not (isinstance(prior, dict) and isinstance(current, dict)):
        return None
    seen = members(prior) | members(current)
    cites = [json.loads(member) for member in sorted(seen)]
    quotes = {json.dumps(cited["source"]) for cited in cites if cited.get("source")}
    whole = [cited for cited in cites if complete(cited)]
    evidence = {json.dumps([cited.get(key) for key in EVIDENCE if key != "anchored"]) for cited in whole}
    if len(quotes) > 1 or len(evidence) > 1:
        chosen = dict((whole or cites)[0], unique=False, conflicted=True)
    else:
        chosen = (whole or [cited for cited in cites if cited.get("source")] or cites)[0]
        if whole:
            chosen = dict(chosen, anchored=all(cited.get("anchored") for cited in whole))
    result = dict(chosen, citations=sorted(seen))
    return None if result == prior else json.dumps(result)


def members(cited):
    """The distinct citations a stored citation stands for."""
    if isinstance(cited.get("citations"), list):
        return set(cited["citations"])
    return {json.dumps({key: value for key, value in cited.items() if key != "conflicted"}, sort_keys=True)}


def complete(cited):
    # Citations stored before the flag existed were unique only when complete.
    return cited.get("complete", bool(cited.get("unique")))


def derive(db, project, number):
    """Replay the change's sightings in the order their heads were first reviewed.

    Returns {(head, path, start, end, digest): (status, thread)}. Only facts are stored, so the
    links always follow the recorded order, whenever each fact arrived. The open sightings stay
    indexed by path, wording and quote across the replay, so each sighting is read once.
    """
    heads, recorded = defaultdict(list), {}
    for head, path, start, end, key, raw, order in db.execute("""
            SELECT f.head, f.path, f.start, f."end", f.digest, f.cited, f.rowid FROM findings f
            LEFT JOIN reviewed_heads h ON h.project=f.project AND h.number=f.number AND h.head=f.head
            WHERE f.project=? AND f.number=? ORDER BY COALESCE(h.seen, 0), h.rowid, f.rowid""", (project, number)):
        heads[head].append((path, start, end, key, raw))
        recorded[head, path, start, end, key] = order
    states, open_by_quote, quote_of, chain_of = {}, defaultdict(dict), {}, {}
    for head, rows in heads.items():
        pairs, cited = [], []
        for path, start, end, key, raw in rows:
            identity = (head, path, start, end, key)
            states[identity] = ["open", None]
            chain_of[identity] = [identity]
            current = linkable(raw)
            if current:
                quote = (path, key, current["source"])
                cited.append((identity, quote, current))
                # Link two sightings only when each is the other's only candidate.
                for previous, prior in open_by_quote.get(quote, {}).items():
                    if prior["context"] == current["context"] and (
                            start == previous[2] or (prior["anchored"] and current["anchored"])):
                        pairs.append((previous, identity))
        earlier_counts = Counter(previous for previous, _ in pairs)
        later_counts = Counter(target for _, target in pairs)
        for previous, target in pairs:
            if earlier_counts[previous] == later_counts[target] == 1:
                states[previous][0] = "repeated"
                chain_of[previous].append(target)
                chain_of[target] = chain_of[previous]
                del open_by_quote[quote_of.pop(previous)][previous]
        for identity, quote, current in cited:
            open_by_quote[quote][identity] = current
            quote_of[identity] = quote
    # A thread keeps the id of its first recorded sighting, even when an earlier review arrives later.
    for chain in {id(chain): chain for chain in chain_of.values()}.values():
        thread = thread_id(*min(chain, key=recorded.__getitem__))
        for identity in chain:
            states[identity][1] = thread
    return {identity: tuple(state) for identity, state in states.items()}


def summary(db, project, number):
    counts = Counter(status for status, _ in derive(db, project, number).values())
    return {"open": counts["open"], "repeated": counts["repeated"]}


def commit(state, plan):
    """Record the plan's facts, then derive the counts. A derivation error never loses the facts."""
    with ledger(state, persist=True) as db:
        project, number = apply(db, plan)
        db.commit()
        # Read after the commit, in the same connection, without taking the write lock again.
        return summary(db, project, number)
