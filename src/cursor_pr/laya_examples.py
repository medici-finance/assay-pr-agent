"""Export labelled examples for laya-calibrate from what happened to the reviewer's own findings.

Reads the outcomes ledger (outcomes.sqlite3) read-only, in one deferred transaction, through
outcomes.derive(), dispositions() and confirmed(). Writes JSONL, one example per finding thread:

    {"text": ..., "question": "real", "label": "real" | "nit", "source": ..., "evidence": ...}

The text is the finding as it was posted (title, and message where the ledger kept it), never
the reviewed source, unless --with-cited-line adds the line the finding cited. An example is
left out when its text holds what the reviewer would refuse to publish (scanners.withheld: a
withheld identifier, a private repository's name, a personal-data shape) or its source names a
withheld identifier. A private repository's own findings are kept: the examples stay in the
cluster, and the source must name the change they came from.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import time

from . import outcomes, scanners
from .config import project_from
from .setup import active_bundle, locked, state_dir
from .source import withheld_identifiers

QUESTION = "real"
REAL, NIT = "real", "nit"
DISPOSITIONS = "finding_dispositions"
# A finding raised at this many heads, never fixed, on a change quiet for this long, is taken
# as one the author chose to leave: the weakest label, and the only negative without dispositions.
IGNORED_MIN_HEADS = 3
# The model reads 512 tokens; the job refuses a text over 64 KiB. Longer text is cut, not dropped.
MAX_TEXT_CHARS = 8000
SETTLED_DAYS = 14


def open_read_only(state):
    database = state / outcomes.NAME
    if database.is_symlink() or not database.is_file():
        raise OSError(f"No finding ledger at {database}")
    db = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        # One snapshot for every change read: a review committing meanwhile is either all in or all out.
        db.execute("BEGIN DEFERRED")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != outcomes.VERSION:
            raise OSError(f"The finding ledger is version {version}; this build reads version {outcomes.VERSION}")
    except BaseException:
        db.close()
        raise
    return db


def has_dispositions(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (DISPOSITIONS,)).fetchone() is not None


def threads(db, project, number):
    """For one change: {thread: (sightings, disposition, stale)} and when its last head was reviewed.

    sightings are [(seen, head, path, start, end, digest, cited)], oldest first. disposition is
    what outcomes.confirmed() counts for the thread's open sighting ("fixed", "dismissed" or
    "pending"); stale says a fixed or dismissed was recorded on one of its earlier sightings,
    which a later review then repeated.
    """
    seen = dict(db.execute("SELECT head, seen FROM reviewed_heads WHERE project=? AND number=?", (project, number)))
    cited = {row[:5]: row[5] for row in db.execute(
        'SELECT head, path, start, "end", digest, cited FROM findings WHERE project=? AND number=?', (project, number))}
    derived = outcomes.derive(db, project, number)
    recorded = outcomes.dispositions(db, project, number)
    current = outcomes.confirmed(derived, recorded)
    by_thread = defaultdict(lambda: ([], ["pending"], [False]))
    for identity, (status, thread) in derived.items():
        sightings, disposition, stale = by_thread[thread]
        sightings.append((seen.get(identity[0], 0.0), *identity, cited.get(identity)))
        if status == "open":
            disposition[0] = current[identity][0]
        elif recorded.get(identity, ("pending",))[0] in ("fixed", "dismissed"):
            stale[0] = True
    out = {}
    for thread, (sightings, disposition, stale) in by_thread.items():
        sightings.sort(key=lambda s: s[0])
        out[thread] = (sightings, disposition[0], stale[0])
    return out, max(seen.values(), default=0.0)


def label(sightings, latest_seen, disposition, stale, now, *, derived):
    """(label, evidence) for one thread, or (None, reason) when it gives no label."""
    last_seen = sightings[-1][0]
    if disposition == "fixed":
        return REAL, "disposition:fixed"
    if disposition == "dismissed":
        return NIT, "disposition:dismissed"
    if stale:
        # The finding came back after a person judged it: neither that judgement nor a guess
        # from the sightings is safe, so the thread gives no example.
        return None, "stale-disposition"
    if not derived:
        return None, "no-disposition"
    gone = last_seen < latest_seen
    if gone and len(sightings) >= 2:
        return REAL, "ledger:repeated-then-gone"
    if (not gone and len(sightings) >= IGNORED_MIN_HEADS
            and now - latest_seen >= SETTLED_DAYS * 86400):
        return NIT, "ledger:ignored"
    return None, "unlabelled"


def text_of(raw, with_cited_line):
    cited = outcomes.loaded(raw)
    if not isinstance(cited, dict) or not isinstance(cited.get("title"), str):
        return None, False
    parts = [cited["title"].strip()]
    message = cited.get("message")
    has_message = isinstance(message, str) and bool(message.strip())
    if has_message:
        parts.append(message.strip())
    source = cited.get("source")
    if with_cited_line and isinstance(source, list) and source and isinstance(source[0], str) and source[0].strip():
        parts.append("Cited line: " + source[0].strip())
    return "\n\n".join(p for p in parts if p)[:MAX_TEXT_CHARS], has_message


def export(state, *, derived=True, with_cited_line=False, now=None):
    """The examples as JSONL lines, and the counts for the summary."""
    now = time.time() if now is None else now
    counts, lines = Counter(), []
    with closing(open_read_only(state)) as db:
        counts["dispositions_table"] = int(has_dispositions(db))
        changes = db.execute("SELECT DISTINCT project, number FROM findings ORDER BY project, number").fetchall()
        for project, number in changes:
            by_thread, latest_seen = threads(db, project, number)
            for thread in sorted(by_thread):
                sightings, disposition, stale = by_thread[thread]
                result, evidence = label(sightings, latest_seen, disposition, stale, now, derived=derived)
                if result is None:
                    counts["skipped:" + evidence] += 1
                    continue
                text, has_message = text_of(sightings[-1][-1], with_cited_line)
                if not text:
                    counts["skipped:unreadable"] += 1
                    continue
                source = f"{project}/{number}#{thread}"
                if scanners.withheld(text) or any(name in source.lower() for name in withheld_identifiers()):
                    counts["skipped:withheld"] += 1
                    continue
                lines.append(json.dumps({"text": text, "question": QUESTION, "label": result, "source": source,
                                         "evidence": evidence}, ensure_ascii=False) + "\n")
                counts[evidence] += 1
                counts["label:" + result] += 1
                counts["without_message"] += not has_message
        db.rollback()
    return lines, counts


def summary(counts, derived):
    lines = []
    if not counts["dispositions_table"]:
        lines.append("No disposition table in the ledger: every label is derived from the sightings alone, "
                     "which is weaker than a recorded fixed or dismissed.")
    if not derived:
        lines.append("Only recorded dispositions are used (--confirmed-only).")
    lines.append("Examples: " + ", ".join(f"{counts['label:' + name]} {name}" for name in (REAL, NIT)) + ".")
    for key in sorted(counts):
        if ":" in key and not key.startswith("label:"):
            lines.append(f"  {key}: {counts[key]}")
    if counts["without_message"]:
        lines.append(f"{counts['without_message']} examples carry the finding title only: "
                     "the ledger did not keep their message.")
    return "\n".join(lines)


def configured_rows(state):
    """The configured project rows, read as the reviewer reads them, without writing anything."""
    if "REVIEW_PROJECTS" in os.environ:
        return json.loads(os.environ["REVIEW_PROJECTS"])
    if (state / "setup").is_symlink():
        with locked(state, fcntl.LOCK_SH):
            bundle = active_bundle(state)
            if bundle is not None:
                return json.loads((bundle / "settings.json").read_text())["projects"]
    for name in ("projects.json", "hooks.json"):
        if (state / name).is_file():
            return json.loads((state / name).read_text())["projects"]
    raise OSError("No project configuration to read the private repositories from; set REVIEW_PRIVATE_REPOSITORIES")


def load_private_repositories(state):
    """Set REVIEW_PRIVATE_REPOSITORIES as the reviewer does at run time, unless the environment sets it."""
    if "REVIEW_PRIVATE_REPOSITORIES" in os.environ:
        return
    try:
        projects = [project_from(row) for row in configured_rows(state)]
    except (KeyError, TypeError, ValueError) as err:
        raise OSError(f"Cannot read the project configuration: {err}") from err
    os.environ["REVIEW_PRIVATE_REPOSITORIES"] = ",".join(p.slug for p in projects if p.visibility == "private")


def check_out(out, state):
    """Refuse an output path that is the ledger or one of its sidecar files, however it is named."""
    database = state / outcomes.NAME
    guarded = [database, *(database.with_name(database.name + suffix) for suffix in ("-journal", "-wal", "-shm", ".lock"))]
    real = Path(os.path.realpath(out))
    for path in guarded:
        same = real == Path(os.path.realpath(path))
        try:
            same = same or os.path.samefile(out, path)  # also a hard link
        except OSError:
            pass
        if same:
            raise OSError(f"--out {out} is the finding ledger's {path.name}; it would be replaced")


def write_private(path, text):
    """Write text to path through a temporary file renamed into place: mode 0600, or an existing
    file's stricter mode."""
    data = text.encode("utf-8")
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode) & 0o600
    except FileNotFoundError:
        mode = 0o600
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)  # mode 0600
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="cursor-review-laya-examples",
        description="Export labelled examples for laya-calibrate from the finding ledger, read-only.")
    parser.add_argument("--state", type=Path, default=None, help="state directory (default: REVIEW_STATE_DIR)")
    parser.add_argument("--out", type=Path, default=None, help="write here (mode 0600) instead of standard output")
    parser.add_argument("--confirmed-only", action="store_true",
                        help="use recorded dispositions only, no labels derived from the sightings")
    parser.add_argument("--with-cited-line", action="store_true",
                        help="append the first line the finding cited, which is reviewed source code")
    args = parser.parse_args(argv)
    state = (args.state or state_dir()).resolve()
    derived = not args.confirmed_only
    try:
        if args.out is not None:
            check_out(args.out, state)
        load_private_repositories(state)
        # Read everything before writing anything, so a failed read leaves an earlier export intact.
        lines, counts = export(state, derived=derived, with_cited_line=args.with_cited_line)
        if args.out is None:
            sys.stdout.writelines(lines)
        else:
            write_private(args.out, "".join(lines))
    except (OSError, sqlite3.Error, UnicodeError) as err:
        print(f"cursor-review-laya-examples: {err}", file=sys.stderr)
        return 1
    print(summary(counts, derived), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
