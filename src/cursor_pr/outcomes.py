"""Record posted finding sightings. Link only unambiguous repeats."""
import hashlib
import json
import math
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import fcntl
import os
import re
import sqlite3
import stat
import sys
import time
from urllib.parse import urlsplit

NAME = "outcomes.sqlite3"
VERSION = 3
# A stalled run must not hold up the commits of others.
LOCK_WAIT_SECONDS = 10


DEFAULT_PORTS = {"https": 443, "http": 80}


# A change address: an optional installation path, the forge's owner/project (configured projects
# have exactly two segments), the route, and optionally the number.
CHANGE_PATH = re.compile(r"(?P<prefix>.*?)(?P<project>/[^/]+/[^/]+)(?P<route>/(?:pull|-/merge_requests))(?P<rest>/[0-9]+)?",
                         re.IGNORECASE)


def canonical(address, *, whole_path=False):
    """One spelling for an address: lower-case scheme and host, no default port, no trailing slash.

    GitHub owners and repositories, GitLab project paths and the route are compared without case,
    so they are lower-cased. A GitLab installation path before the project keeps its case: two
    installations on one host can differ only in it. An address that cannot be read this way is
    returned unchanged. With `whole_path`, the whole path is lower-cased, as the build merged in
    #91 stored it.
    """
    try:
        url = urlsplit(address)
        port = url.port
    except ValueError:
        return address
    if not url.scheme or not url.hostname or url.username or url.password or url.query or url.fragment:
        return address
    scheme = url.scheme.lower()
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname  # An IPv6 literal keeps its brackets.
    netloc = host if port in (None, DEFAULT_PORTS.get(scheme)) else f"{host}:{port}"
    path = url.path.rstrip("/")
    if whole_path:
        path = path.lower()
    elif parts := CHANGE_PATH.fullmatch(path):
        path = parts["prefix"] + (parts["project"] + parts["route"]).lower() + (parts["rest"] or "")
    return f"{scheme}://{netloc}{path}"


def scope(address):
    project, _, number = canonical(address).rpartition("/")
    return project, int(number)


def spellings(db, project, number):
    """Every project key the ledger holds for this change, or the canonical one when it holds none.

    Rows written before addresses were made canonical keep the spelling they were recorded under,
    and one change can have rows under several. Readers read them together, so no history is hidden.
    The build merged in #91 lower-cased the whole path, an installation path included; the key it
    would have written for this address is read too.
    """
    wanted, legacy = canonical(project), canonical(project, whole_path=True)
    recorded = sorted({name for name, in db.execute(
        "SELECT project FROM reviewed_heads WHERE number=? UNION SELECT project FROM findings WHERE number=?",
        (number, number)) if canonical(name) == wanted or name == legacy})
    return recorded or [wanted]


def resolve(db, project, number):
    """The project key a new row of this change is written under: the canonical one, unless the
    ledger holds the change only under other spellings of the same canonical address.

    The key #91's build wrote is read but never written to: on a host whose installation paths
    differ only in case it can be another installation's canonical key.
    """
    wanted, recorded = canonical(project), spellings(db, project, number)
    same = [name for name in recorded if canonical(name) == wanted]
    return wanted if wanted in same or not same else same[0]


def matching(column, keys):
    return f"{column} IN ({','.join('?' * len(keys))})"


def digest(finding):
    return hashlib.sha256(json.dumps([finding["title"], finding["message"]]).encode()).hexdigest()[:16]


def thread_id(head, path, start, end, key):
    return hashlib.sha256(json.dumps([head, path, start, end, key]).encode()).hexdigest()[:24]


def citation(finding, anchors, complete):
    start, end = finding["line"], finding["end_line"]
    # The message tells apart findings with the same title and range when an operator confirms one.
    result = {"title": finding["title"], "message": finding["message"],
              "source": [], "unique": False, "context": [], "anchored": False}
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
    project = resolve(db, project, number)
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


def sightings(db, project, number):
    """The change's sightings under every spelling, in replay order.

    Returns ({head: [identity]}, {identity: rowid}, {identity: citation}).
    """
    heads, recorded, citations, keys = defaultdict(list), {}, {}, spellings(db, project, number)
    # A head is placed by its first review under any spelling of the change, ties by that row's age.
    for head, path, start, end, key, raw, order in db.execute(f"""
            WITH ranked AS (SELECT head, seen, rowid AS placed,
                                   ROW_NUMBER() OVER (PARTITION BY head ORDER BY seen, rowid) AS rank
                            FROM reviewed_heads WHERE {matching("project", keys)} AND number=?),
                 h AS (SELECT head, seen, placed FROM ranked WHERE rank=1)
            SELECT f.head, f.path, f.start, f."end", f.digest, f.cited, f.rowid FROM findings f
            LEFT JOIN h ON h.head=f.head
            WHERE {matching("f.project", keys)} AND f.number=? ORDER BY COALESCE(h.seen, 0), h.placed, f.rowid""",
            (*keys, number, *keys, number)):
        identity = (head, path, start, end, key)
        if identity in recorded:
            # The same sighting recorded under two spellings of the change is one sighting. Its
            # citations are folded by the same rules as a same-head rerun, so disagreeing ones conflict.
            recorded[identity] = min(recorded[identity], order)
            merged = merge(loaded(citations[identity]), loaded(raw))
            if merged is not None:
                citations[identity] = merged
            continue
        heads[head].append(identity)
        recorded[identity], citations[identity] = order, raw
    return heads, recorded, citations


def derive(db, project, number):
    """Replay the change's sightings in the order their heads were first reviewed.

    Returns {(head, path, start, end, digest): (status, thread)}. Only facts are stored, so the
    links always follow the recorded order, whenever each fact arrived. The open sightings stay
    indexed by path, wording and quote across the replay, so each sighting is read once.
    """
    heads, recorded, citations = sightings(db, project, number)
    states, open_by_quote, quote_of, chain_of = {}, defaultdict(dict), {}, {}
    for head, identities in heads.items():
        pairs, cited = [], []
        for identity in identities:
            _, path, start, end, key = identity
            raw = citations[identity]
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


def commit(state, plan, *, accepted=None):
    """Record the plan's facts, then derive the counts. A derivation error never loses the facts.

    A dict passed as `accepted` receives the change's confirmed dispositions, read in the same
    connection after the counts. It stays empty when they cannot be read.
    """
    with ledger(state, persist=True) as db:
        project, number = apply(db, plan)
        db.commit()
        # Read after the commit, in the same connection, without taking the write lock again.
        counts = summary(db, project, number)
        if accepted is not None:
            try:
                accepted.update(acceptance(db, project, number))
            except Exception as err:  # The counts are read; the dispositions are optional.
                print(f"cursor-review: finding dispositions could not be read: {type(err).__name__}", file=sys.stderr)
        return counts


DISPOSITIONS = ("fixed", "dismissed", "pending")


def dispositions(db, project, number):
    """The latest disposition an operator recorded for each sighting: {identity: (disposition, by, at)}.

    Dispositions are facts about one sighting, keyed by the sighting itself, never by a derived
    thread id. A ledger no operator has written to has no table for them.
    """
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='finding_dispositions'").fetchone():
        return {}
    latest, keys = {}, spellings(db, project, number)
    for head, path, start, end, key, disposition, by, at in db.execute(f"""
            SELECT head, path, start, "end", digest, disposition, recorded_by, recorded FROM finding_dispositions
            WHERE {matching("project", keys)} AND number=? ORDER BY rowid""", (*keys, number)):
        latest[(head, path, start, end, key)] = (disposition, by, at)
    return latest


def confirmed(derived, recorded):
    """The disposition that counts for each open sighting. A repeated sighting's confirmation no longer counts."""
    return {identity: recorded.get(identity, ("pending", None, None))
            for identity, (status, _) in derived.items() if status == "open"}


def tally(current):
    counts = Counter(disposition for disposition, _, _ in current.values())
    fixed, dismissed = counts["fixed"], counts["dismissed"]
    return {"fixed": fixed, "dismissed": dismissed, "pending": len(current) - fixed - dismissed,
            "accept_rate": 100 * fixed / (fixed + dismissed) if fixed + dismissed else None}


def acceptance(db, project, number):
    """Fixed findings as a share of the confirmed ones, among the change's open sightings."""
    return tally(confirmed(derive(db, project, number), dispositions(db, project, number)))


def finding_report(db, project, number):
    """The open sighting of each thread with its disposition, for an operator to confirm."""
    derived = derive(db, project, number)
    current = confirmed(derived, dispositions(db, project, number))
    cited = {identity: loaded(raw) for identity, raw in sightings(db, project, number)[2].items()}
    findings = []
    for identity in sorted(current, key=lambda identity: (identity[1:4], thread_id(*identity))):
        head, path, start, end, _ = identity
        details = cited.get(identity) if isinstance(cited.get(identity), dict) else {}
        disposition, by, at = current[identity]
        findings.append(dict(id=thread_id(*identity), thread=derived[identity][1], head=head, path=path, line=start,
                             end_line=end, title=details.get("title"), message=details.get("message"),
                             disposition=disposition, recorded_by=by, recorded_at=at))
    counts = Counter(status for status, _ in derived.values())
    return {"outcomes": {"open": counts["open"], "repeated": counts["repeated"]},
            "dispositions": tally(current), "findings": findings}


def record_disposition(db, project, number, finding, head, disposition, by, at):
    """Record an operator's disposition of an open sighting, named by its own id and head."""
    if disposition not in DISPOSITIONS:
        raise ValueError("Unknown disposition")
    derived = derive(db, project, number)
    matches = [identity for identity in derived if thread_id(*identity) == finding]
    if not matches:
        raise ValueError("Unknown finding for this change")
    identity, = matches
    if identity[0] != head:
        raise ValueError("The finding was recorded at a different head. List the findings again.")
    if derived[identity][0] != "open":
        raise ValueError("A later review repeated this finding. List the findings again and confirm its latest sighting.")
    db.execute("""CREATE TABLE IF NOT EXISTS finding_dispositions (
        project TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, path TEXT NOT NULL,
        start INTEGER NOT NULL, "end" INTEGER NOT NULL, digest TEXT NOT NULL,
        disposition TEXT NOT NULL CHECK(disposition IN ('fixed','dismissed','pending')),
        recorded_by TEXT NOT NULL, recorded TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS finding_dispositions_change ON finding_dispositions(project, number)")
    db.execute("INSERT INTO finding_dispositions VALUES (?,?,?,?,?,?,?,?,?,?)",
               (project, number, *identity, disposition, by, at))
