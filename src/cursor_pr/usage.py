"""Private usage accounting for queued reviews and a local UTC date-range report."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
import uuid

from . import outcomes
from .receipt import USAGE_KEYS, usage_totals
from .setup import state_dir

NAME = "requests.sqlite3"  # The poller's request queue: usage settles in the same transactions as the request.
TOKEN_FIELDS = tuple(name for name, _ in USAGE_KEYS)  # The receipt names every stored counter.
SEVERITIES = ("critical", "high", "medium", "low", "unknown")
log = logging.getLogger(__name__)


def create(db):
    db.execute("""CREATE TABLE IF NOT EXISTS review_attempts (
        attempt TEXT PRIMARY KEY, project TEXT NOT NULL, number INTEGER NOT NULL, request INTEGER NOT NULL,
        provider TEXT NOT NULL, admitted TEXT NOT NULL, result TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS review_attempts_by_date ON review_attempts(admitted)")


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


class TransactionEnded(Exception):
    """A usage statement failed in a way that made SQLite end the caller's whole transaction.

    The caller repeats its own queue operation without usage, so usage never costs it."""


def isolated(db, statements, failure):
    """Run usage statements in a savepoint of the caller's transaction.

    Usage bookkeeping never blocks a claim, a run, a publication or a replay: on an SQLite error
    only the savepoint is undone and the caller's own statements commit unchanged. When the
    statements succeed they commit atomically with the caller's transaction."""
    db.execute("SAVEPOINT usage")
    try:
        statements()
    except sqlite3.Error as error:
        try:
            db.execute("ROLLBACK TO usage")
            db.execute("RELEASE usage")
        except sqlite3.Error:
            # SQLite has already ended the whole transaction, for example on SQLITE_FULL.
            raise TransactionEnded(str(error)) from error
        log.warning(failure)
        return False
    db.execute("RELEASE usage")
    return True


def start(db, request, provider):
    """Give every execution its own identity and start date, inside the caller's queue transaction.

    Returns None when the attempt could not be recorded; the review goes on without usage."""
    attempt = uuid.uuid4().hex
    now = datetime.now(timezone.utc).date().isoformat()

    def admit():
        create(db)
        db.execute("INSERT INTO review_attempts VALUES (?,?,?,?,?,?,NULL)", (attempt, *request, provider, now))

    if not isolated(db, admit, "Review usage admission could not be recorded"):
        return None
    return {"id": attempt, "admitted": now}


def record(db, request, attempt, report):
    """Settle an execution's usage inside the caller's queue transaction; a replay changes nothing."""
    try:
        result = summary(report)
    except (KeyError, TypeError, ValueError, AttributeError):
        # An unexpected report shape stays an incomplete attempt rather than blocking publication.
        log.warning("Review usage result could not be summarized")
        return
    isolated(db, lambda: db.execute("""UPDATE review_attempts SET result=?
        WHERE attempt=? AND project=? AND number=? AND request=? AND result IS NULL""",
               (result, attempt["id"], *request)), "Review usage result could not be recorded")


def provider_attempts(report, billed):
    """(reserved estimate, usage reported) for each attempt that started a provider call.

    A pass retried after an interruption records both attempts in its `retry` record and its
    estimate already holds both reservations; any other pass is one attempt."""
    passes = report.get("passes")
    if not passes:
        return [(report["estimated_input_tokens"], {"input", "output"} <= billed.keys())]
    # The review's total includes the proposed-guidance pass, which is stored outside `passes`.
    advisory = (report.get("proposed_guidance") or {}).get("pass")
    if advisory is not None:
        passes = [*passes, advisory]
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
    """Numeric metadata only: no patch, source, model text or credential.

    It reads the raw result that is saved for replay. Results from older workers carry every
    backend's counts under the deprecated `cursor_*` names."""
    calls = report["model_invocations"] if "model_invocations" in report else report["cursor_invocations"]
    billed = usage_totals(report.get("model_usage") if "model_invocations" in report else report.get("cursor_usage"))
    # An unknown call count (None) still keeps the reservations the passes record.
    attempts = provider_attempts(report, billed) if calls != 0 else []
    if calls and not attempts:
        # Calls outside any recorded pass have no estimate of their own; their usage is the receipt's.
        attempts = [(0, {"input", "output"} <= billed.keys())]
    estimated = sum(estimate for estimate, _ in attempts)
    findings = Counter()
    for row in report["findings"]:
        severity = row.get("severity")
        findings[severity if severity in SEVERITIES else "unknown"] += 1
    missing_usage = calls is None or not all(reported for _, reported in attempts)
    return json.dumps(dict(calls=calls, estimate=estimated, tokens=billed, severity=findings,
                           cache_hit=report.get("cache_hit", False), missing_usage=missing_usage))


def stored(result):
    """A stored result, or None (counted as incomplete) when it is missing or not in the expected shape."""
    try:
        value = json.loads(result) if result else None
    except (ValueError, RecursionError):
        return None
    return value if well_formed(value) else None


def rows(path, since, until):
    """Return whether the ledger is initialized, and its attempts in the date range."""
    # Resolved the way the review child opens the queue, so a queue linked to another volume is read too.
    try:
        path = path.resolve()
    except RuntimeError:  # A symlink loop, before Python 3.13 raised it as OSError.
        return False, []
    if not path.is_file():
        return False, []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_attempts'").fetchone() is None:
            return False, []  # No queued review has started since this version was installed.
        return True, [(project, number, request, provider, stored(result))
                      for project, number, request, provider, result in db.execute(
                          """SELECT project,number,request,provider,result FROM review_attempts
                          WHERE admitted>=? AND admitted<? ORDER BY project,provider,number""",
                          (since.isoformat(), until.isoformat()))]


def outcome_counts(state, changes):
    """Open findings and repeat sightings for the report's changes, derived from the finding ledger.

    The ledger stores only sightings; links are derived when read (`outcomes.derive`). None when
    there is no ledger or it was written by another build."""
    database = state / outcomes.NAME
    if database.is_symlink() or not database.is_file():
        return None  # The reviewer refuses a linked ledger too.
    counts = {"open": 0, "repeated": 0}
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != outcomes.VERSION:
                return None
            # Two spellings of one change name one ledger history; count it once.
            for project, number in {(outcomes.resolve(db, address, number), number) for address, number in changes}:
                for status, _ in outcomes.derive(db, project, number).values():
                    if status in counts:
                        counts[status] += 1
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
                                 providers=providers, finding_outcomes=outcome_counts(state, scoped)))
    return dict(since=since.isoformat(), until=until.isoformat(), ledger_available=available,
                repositories=repositories)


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
