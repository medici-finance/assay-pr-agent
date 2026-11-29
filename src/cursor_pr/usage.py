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

from .receipt import usage_totals
from .setup import state_dir

NAME = "review-usage.sqlite3"
TOKEN_FIELDS = ("input", "cached", "cache_write", "output")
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


def start(state, request, provider):
    """Give every execution its own identity and start date."""
    attempt = uuid.uuid4().hex
    now = datetime.now(timezone.utc).date().isoformat()
    try:
        with ledger(state) as db:
            db.execute("INSERT INTO review_attempts VALUES (?,?,?,?,?,?,NULL)", (attempt, *request, provider, now))
    except (OSError, sqlite3.Error):
        log.warning("Review usage admission could not be recorded")
    return {"id": attempt, "admitted": now}


def finish(state, request, provider, attempt, report):
    """Save only numeric metadata and leave prepared publication replays idempotent."""
    calls = report["receipt"]["model_calls"]
    passes = report.get("passes")
    if calls == 0:
        estimated = 0
    elif passes:
        estimated = sum(row["estimated_input_tokens"] for row in passes if row.get("model_invocations"))
    else:
        estimated = report["estimated_input_tokens"]
    findings = Counter()
    for row in report["findings"]:
        severity = row.get("severity")
        findings[severity if severity in SEVERITIES else "unknown"] += 1
    billed = report["receipt"]["usage"]
    measured = [usage_totals(row.get("model_usage")) for row in passes or () if row.get("model_invocations")]
    missing_usage = calls is None or any(
        not {"input", "output"} <= sample.keys() for sample in measured or ([billed] if calls else []))
    result = json.dumps(dict(calls=calls, estimate=estimated, tokens=billed, severity=findings,
                             cache_hit=report.get("cache_hit", False), missing_usage=missing_usage))
    try:
        with ledger(state) as db:
            db.execute("INSERT OR IGNORE INTO review_attempts VALUES (?,?,?,?,?,?,NULL)",
                       (attempt["id"], *request, provider, attempt["admitted"]))
            db.execute("""UPDATE review_attempts SET result=?
                WHERE attempt=? AND project=? AND number=? AND request=? AND provider=? AND result IS NULL""",
                       (result, attempt["id"], *request, provider))
    except (OSError, sqlite3.Error):
        # A local reporting failure must not block inference or publication.
        log.warning("Review usage result could not be recorded")


def rows(path, since, until):
    if not path.is_file() or path.is_symlink():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_attempts'").fetchone() is None:
            return  # A process may have created the file and stopped before initializing its schema.
        for project, number, request, provider, result in db.execute("""SELECT project,number,request,provider,result
                FROM review_attempts WHERE admitted>=? AND admitted<? ORDER BY project,provider,number""",
                (since.isoformat(), until.isoformat())):
            yield project, number, request, provider, json.loads(result) if result else None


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
                for disposition, count in db.execute("""SELECT d.disposition, COUNT(*)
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
    for project, number, request, provider, value in rows(state / NAME, since, until):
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
    path = state / NAME
    return dict(since=since.isoformat(), until=until.isoformat(),
                ledger_available=path.is_file() and not path.is_symlink(), repositories=repositories)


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
