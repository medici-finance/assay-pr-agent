"""Private usage accounting for queued reviews and a local UTC date-range report."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import uuid

from .receipt import USAGE_KEYS, usage_totals
from .setup import state_dir

NAME = "review-usage.sqlite3"
PENDING = "review-usage-pending"
TOKEN_FIELDS = tuple(name for name, _ in USAGE_KEYS)  # The receipt names every stored counter.
SEVERITIES = ("critical", "high", "medium", "low", "unknown")
log = logging.getLogger(__name__)


@contextmanager
def ledger(state):
    path = state / NAME
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS review_attempts (
            attempt TEXT PRIMARY KEY, project TEXT NOT NULL, number INTEGER NOT NULL, request INTEGER NOT NULL,
            provider TEXT NOT NULL, admitted TEXT NOT NULL, result TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS review_attempts_by_date ON review_attempts(admitted)")
        yield db


def well_formed(value):
    """Whether a stored result has the shape `summary` writes."""
    if not isinstance(value, dict) or not {"calls", "estimate", "tokens", "severity", "cache_hit",
                                           "missing_usage"} <= value.keys():
        return False
    numbers = [value["estimate"], *value["tokens"].values(), *value["severity"].values()] \
        if isinstance(value["tokens"], dict) and isinstance(value["severity"], dict) else None
    return (numbers is not None and value["severity"].keys() <= set(SEVERITIES)
            and value["tokens"].keys() <= set(TOKEN_FIELDS)
            and all(type(n) is int for n in numbers) and type(value["calls"]) in (int, type(None))
            and type(value["cache_hit"]) is bool and type(value["missing_usage"]) is bool)


def record(db, attempt, request, provider, admitted, result):
    db.execute("INSERT OR IGNORE INTO review_attempts VALUES (?,?,?,?,?,?,NULL)",
               (attempt, *request, provider, admitted))
    db.execute("""UPDATE review_attempts SET result=?
        WHERE attempt=? AND project=? AND number=? AND request=? AND provider=? AND result IS NULL""",
               (result, attempt, *request, provider))


def defer(state, attempt, request, provider, result):
    """Keep a result the ledger refused so the next successful write can settle it."""
    if not isinstance(attempt.get("id"), str) or len(attempt["id"]) != 32 or \
            any(c not in "0123456789abcdef" for c in attempt["id"]):
        return
    directory = state / PENDING
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        return
    body = json.dumps(dict(attempt=attempt["id"], admitted=attempt["admitted"], request=list(request),
                           provider=provider, result=result)).encode()
    temporary = directory / (attempt["id"] + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, body)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, directory / (attempt["id"] + ".json"))


def settle(state, db):
    """Apply deferred results inside the caller's transaction; return the files to remove after commit."""
    directory = state / PENDING
    if directory.is_symlink() or not directory.is_dir():
        return []
    settled = []
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            continue
        try:
            text = path.read_bytes()
        except OSError:
            log.warning("A deferred review usage result could not be read and stays pending")
            continue
        try:
            row = json.loads(text.decode())
            project, number, request = row["request"]
            if not well_formed(json.loads(row["result"])):
                raise ValueError("unexpected result shape")
            record(db, str(row["attempt"]), (str(project), int(number), int(request)), str(row["provider"]),
                   str(row["admitted"]), str(row["result"]))
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError,
                sqlite3.InterfaceError, sqlite3.ProgrammingError):
            # These are raised before the statement runs, so the caller's transaction is intact.
            # Set the file aside so it is neither retried nor counted as waiting.
            log.warning("A malformed deferred review usage result was set aside")
            try:
                path.replace(path.with_suffix(".rejected"))
            except OSError:
                pass
            continue
        settled.append(path)
    return settled


def write(state, statement):
    settled = []
    with ledger(state) as db:
        statement(db)
        settled = settle(state, db)
    for path in settled:
        # The results are committed. A file left behind is a no-op the next write removes.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.warning("A settled review usage result could not be removed")


def start(state, request, provider):
    """Give every execution its own identity and start date."""
    attempt = uuid.uuid4().hex
    now = datetime.now(timezone.utc).date().isoformat()
    try:
        write(state, lambda db: db.execute("INSERT INTO review_attempts VALUES (?,?,?,?,?,?,NULL)",
                                           (attempt, *request, provider, now)))
    except (OSError, sqlite3.Error):
        log.warning("Review usage admission could not be recorded")
    return {"id": attempt, "admitted": now}


def provider_attempts(report):
    """(reserved estimate, usage reported) for each attempt that started a provider call.

    A pass retried after an interruption records both attempts in its `retry` record and its
    estimate already holds both reservations; any other pass is one attempt."""
    passes = report.get("passes")
    if not passes:
        return [(report["estimated_input_tokens"], {"input", "output"} <= report["receipt"]["usage"].keys())]
    attempts = []
    for row in passes:
        if not row.get("model_invocations"):
            continue
        recorded = [entry for entry in (row.get("retry") or {}).get("attempts", ()) if entry["model_invocations"]]
        if not recorded:
            sample = usage_totals(row.get("model_usage"))
            attempts.append((row["estimated_input_tokens"], {"input", "output"} <= sample.keys()))
            continue
        # The pass estimate holds one equal reservation per attempt that called the provider, and
        # the pass usage is their sum, so each attempt is judged by the usage it reported itself.
        share = row["estimated_input_tokens"] // len(recorded)
        attempts += [(share, entry["usage_complete"]) for entry in recorded]
    return attempts


def summary(report):
    """Numeric metadata only: no patch, source, model text or credential."""
    calls = report["receipt"]["model_calls"]
    # An unknown call count (None) still keeps the reservations the passes record.
    attempts = provider_attempts(report) if calls != 0 else []
    if calls and not attempts:
        # Calls outside any recorded pass have no estimate of their own; their usage is the receipt's.
        attempts = [(0, {"input", "output"} <= report["receipt"]["usage"].keys())]
    estimated = sum(estimate for estimate, _ in attempts)
    findings = Counter()
    for row in report["findings"]:
        severity = row.get("severity")
        findings[severity if severity in SEVERITIES else "unknown"] += 1
    billed = report["receipt"]["usage"]
    missing_usage = calls is None or not all(reported for _, reported in attempts)
    return json.dumps(dict(calls=calls, estimate=estimated, tokens=billed, severity=findings,
                           cache_hit=report.get("cache_hit", False), missing_usage=missing_usage))


def finish(state, request, provider, attempt, report):
    """Save the summary and leave prepared publication replays idempotent."""
    try:
        result = summary(report)
    except (KeyError, TypeError, ValueError, AttributeError):
        # An unexpected report shape stays an incomplete attempt rather than blocking publication.
        log.warning("Review usage result could not be summarized")
        return
    try:
        write(state, lambda db: record(db, attempt["id"], request, provider, attempt["admitted"], result))
    except (OSError, sqlite3.Error):
        # A local reporting failure must not block inference or publication. Keep the numbers for a later write.
        try:
            defer(state, attempt, request, provider, result)
            log.warning("Review usage result was deferred until the ledger is writable")
        except OSError:
            log.warning("Review usage result could not be recorded")


def stored(result):
    """A stored result, or None (counted as incomplete) when it is missing or not in the expected shape."""
    try:
        value = json.loads(result) if result else None
    except (ValueError, RecursionError):
        return None
    return value if well_formed(value) else None


def rows(path, since, until):
    """Return whether the ledger is initialized, and its attempts in the date range."""
    if not path.is_file() or path.is_symlink():
        return False, []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_attempts'").fetchone() is None:
            return False, []  # A process may have created the file and stopped before initializing its schema.
        return True, [(project, number, request, provider, stored(result))
                      for project, number, request, provider, result in db.execute(
                          """SELECT project,number,request,provider,result FROM review_attempts
                          WHERE admitted>=? AND admitted<? ORDER BY project,provider,number""",
                          (since.isoformat(), until.isoformat()))]


def outcome_counts(state, changes):
    """Current exact-head confirmations for changes in the report, when the ledger supports them."""
    database = state / "outcomes.sqlite3"
    if not database.is_file() or database.is_symlink():
        return None
    counts = {"fixed": 0, "dismissed": 0}
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            present = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='finding_dispositions'")
            if present.fetchone() is None:
                return None
            for address, number in changes:
                for disposition, count in db.execute("""SELECT d.disposition, COUNT(DISTINCT d.thread)
                        FROM finding_dispositions d JOIN findings f USING (project,number,thread,head)
                        WHERE f.project=? AND f.number=? AND f.status='open' GROUP BY d.disposition""", (address, number)):
                    if disposition in counts:
                        counts[disposition] += count
    except (OSError, sqlite3.Error):
        return None
    return counts


def project_address(project):
    provider, _, path = project.partition("/")
    return "https://" + path + ("/-/merge_requests" if provider == "gitlab" else "/pull")


def report(state, since, until):
    """Group numeric receipts by project and provider, reporting partial coverage explicitly."""
    groups, changes, requests = defaultdict(dict), defaultdict(set), defaultdict(set)
    available, attempts = rows(state / NAME, since, until)
    for project, number, request, provider, value in attempts:
        row = groups[project].setdefault(provider, dict(
            request_ids=set(), changes=set(), model_calls=0, estimated_input_tokens=0, cache_hits=0,
            provider_tokens={}, provider_usage_missing=0, incomplete_attempts=0, severity=dict.fromkeys(SEVERITIES, 0),
        ))
        changes[project].add((project_address(project), number))
        requests[project].add((number, request))
        row["request_ids"].add((number, request))
        row["changes"].add(number)
        if value is None:
            row["incomplete_attempts"] += 1
            continue
        calls = value["calls"]
        row["model_calls"] += calls or 0
        row["estimated_input_tokens"] += value["estimate"] or 0
        row["cache_hits"] += int(value["cache_hit"])
        row["provider_usage_missing"] += int(value["missing_usage"])
        for key in TOKEN_FIELDS:
            if key in value["tokens"]:
                row["provider_tokens"][key] = row["provider_tokens"].get(key, 0) + value["tokens"][key]
        for key, count in value["severity"].items():
            row["severity"][key] += count
    repositories = []
    for project, scoped in changes.items():
        providers = []
        for name, row in groups[project].items():
            unique_changes, unique_reviews = len(row.pop("changes")), len(row.pop("request_ids"))
            providers.append(dict(row, provider=name, changes=unique_changes, reviews=unique_reviews))
        repositories.append(dict(project=project, changes=len(scoped), reviews=len(requests[project]),
                                 providers=providers, confirmed_dispositions=outcome_counts(state, scoped)))
    pending = state / PENDING
    # A `.tmp` file is a deferral interrupted before its rename: counted so it is not lost from view.
    deferred = 0 if pending.is_symlink() or not pending.is_dir() else \
        sum(1 for path in pending.iterdir() if path.suffix in (".json", ".tmp"))
    # Deferred results are not dated in this report until a later review writes them to the ledger.
    return dict(since=since.isoformat(), until=until.isoformat(), ledger_available=available,
                deferred_results=deferred, repositories=repositories)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read aggregate queued-review usage from a private state directory.")
    parser.add_argument("--state-dir", type=Path, default=state_dir())
    parser.add_argument("--since", required=True, type=date.fromisoformat, help="First UTC date to include")
    parser.add_argument("--until", required=True, type=date.fromisoformat, help="First UTC date to exclude")
    args = parser.parse_args(argv)
    if args.since >= args.until:
        parser.error("--since must precede --until")
    try:
        output = report(args.state_dir, args.since, args.until)
    except (OSError, sqlite3.Error, ValueError):
        parser.exit(2, "Unable to read the local review usage ledger.\n")
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
