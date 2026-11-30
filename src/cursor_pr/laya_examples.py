"""Export labelled examples for laya-calibrate, or for laya's fine-tuning, from what happened to
the reviewer's own findings.

Reads the outcomes ledger (outcomes.sqlite3) read-only, in one deferred transaction, through
outcomes.derive(), dispositions() and confirmed(). Writes JSONL, one example per finding thread,
answering the question KIND_QUESTION ("defect" or "style"):

    {"text": ..., "question": "kind", "label": "defect" | "style", "source": ..., "evidence": ...}

or, with --format laya-train, {"state": ..., "questions": [...], "expected": {"kind": ...}}.

The text is a labelled state built from the finding as it was posted: its file and line, the
language, the title, the message and, unless --no-cited-line, the one line it cited. Never a diff.
It stays under about 300 tokens; the message is cut first, the title and file never. An example
is left out when its text holds what the reviewer would refuse to publish (scanners.withheld: a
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

DEFECT, STYLE = "defect", "style"
# The one question the examples answer. Laya judges the kind of claim a finding makes, not
# whether the claim is true. Measured on 26 real findings (laya-service/README.md), this
# two-option choice with descriptions read the kind at accuracy 0.96; a yes/no question did not.
KIND_QUESTION = {
    "id": "kind", "type": "choice", "instructions": "What kind of code review finding is this?",
    "options": [DEFECT, STYLE],
    "descriptions": {
        DEFECT: "changes how the program behaves: wrong result, crash, data loss, security or availability problem",
        STYLE: "naming, wording, formatting or structure only; behaviour is unchanged",
    },
}
QUESTION = KIND_QUESTION["id"]
FORMATS = ("calibrate", "laya-train")
LANGUAGES = {
    ".go": "Go", ".py": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript",
    ".jsx": "JavaScript", ".java": "Java", ".kt": "Kotlin", ".rs": "Rust", ".rb": "Ruby", ".php": "PHP", ".c": "C",
    ".h": "C", ".cc": "C++", ".cpp": "C++", ".hpp": "C++", ".cs": "C#", ".swift": "Swift", ".scala": "Scala",
    ".sh": "Shell", ".bash": "Shell", ".sql": "SQL", ".yaml": "YAML", ".yml": "YAML", ".json": "JSON", ".toml": "TOML",
    ".md": "Markdown", ".html": "HTML", ".css": "CSS", ".tf": "Terraform", ".proto": "Protocol Buffers",
}
BASENAMES = {"Dockerfile": "Dockerfile", "Makefile": "Makefile"}
DISPOSITIONS = "finding_dispositions"
# A finding raised at this many heads, never fixed, on a change quiet for this long, is taken
# as one the author chose to leave: the weakest label, and the only negative without dispositions.
IGNORED_MIN_HEADS = 3
# About 300 tokens at four characters a token. The model reads 512 per question, part of which
# the question and its options take, and a longer state made its first-option bias worse.
MAX_STATE_CHARS = 1200
# A title or path longer than this is cut, so the state cap holds whatever the ledger stored.
MAX_HEAD_CHARS = 300
# laya-calibrate's default --max-examples: an export never larger than the job accepts.
MAX_EXAMPLES = 20000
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
    # Rows of one change can sit under several spellings of its address; read them all, as the
    # ledger's own readers do: a head is placed by its first review under any spelling.
    keys = outcomes.spellings(db, project, number)
    seen = {}
    for head, at in db.execute(f"SELECT head, seen FROM reviewed_heads WHERE {outcomes.matching('project', keys)} "
                               "AND number=?", (*keys, number)):
        seen[head] = min(at, seen.get(head, at))
    _, _, cited = outcomes.sightings(db, project, number)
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
        return DEFECT, "disposition:fixed"
    if disposition == "dismissed":
        # #91 records one "dismissed" for a nit and for a finding that is wrong. Laya judges the
        # kind of claim, so a dismissed false alarm about behaviour is mislabelled here; the
        # ledger cannot tell the two apart (laya-service/README.md says so).
        return STYLE, "disposition:dismissed"
    if stale:
        # The finding came back after a person judged it: neither that judgement nor a guess
        # from the sightings is safe, so the thread gives no example.
        return None, "stale-disposition"
    if not derived:
        return None, "no-disposition"
    gone = last_seen < latest_seen
    if gone and len(sightings) >= 2:
        return DEFECT, "ledger:repeated-then-gone"
    if (not gone and len(sightings) >= IGNORED_MIN_HEADS
            and now - latest_seen >= SETTLED_DAYS * 86400):
        return STYLE, "ledger:ignored"
    return None, "unlabelled"


def language(path):
    name = Path(path).name
    return BASENAMES.get(name) or LANGUAGES.get(Path(name).suffix.lower(), "unknown")


def line_text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def state_of(raw, path, line, cited_line=True):
    """The labelled state for one sighting, and whether its message was kept; (None, False) when
    its citation cannot be read. Key facts first; the message is cut to keep the whole under
    MAX_STATE_CHARS, then the verification lines and the cited line; title and file never."""
    # outcomes.sightings() gives a citation folded from two spellings as a dict, others as JSON.
    cited = raw if isinstance(raw, dict) else outcomes.loaded(raw)
    if not isinstance(cited, dict) or not line_text(cited.get("title")):
        return None, False
    def short(text):
        return text if len(text) <= MAX_HEAD_CHARS else text[:MAX_HEAD_CHARS - 1] + "…"

    head = ["Code review finding", f"File: {short(path)} (line {line})", f"Language: {language(path)}",
            f"Finding: {short(line_text(cited['title']))}"]
    message = line_text(cited.get("message"))
    summary = cited.get("summary") if isinstance(cited.get("summary"), dict) else {}
    tail = [f"{name}: {line_text(summary.get(key))}" for name, key in (("Trigger", "trigger"), ("Consequence", "consequence"))
            if line_text(summary.get(key))]
    source = cited.get("source")
    if cited_line and isinstance(source, list) and source and line_text(source[0]):
        tail.append("Cited line: " + line_text(source[0]))

    def join(why):
        return "\n".join(head + ([f"Why it matters: {why}"] if why else []) + tail)

    while tail and len(join("")) > MAX_STATE_CHARS:
        tail.pop()  # the cited line first, then the verification lines
    room = MAX_STATE_CHARS - len(join("x")) + 1
    if message and len(message) > room:
        message = message[:max(room - 1, 0)].rstrip() + "…" if room > 1 else ""
    return join(message), bool(message)  # whether a message is in the state, not only in the ledger


def train_row(state, label):
    """One row for laya's own fine-tuning: its question form takes criteria, not descriptions."""
    question = {"id": QUESTION, "type": "choice", "instructions": KIND_QUESTION["instructions"],
                "criteria": KIND_QUESTION["descriptions"]}
    return {"state": state, "questions": [question], "expected": {QUESTION: label}}


def export(state, *, derived=True, cited_line=True, fmt="calibrate", now=None, limit=MAX_EXAMPLES):
    """The examples as JSONL lines, and the counts for the summary. Past limit, the threads last
    seen longest ago are left out, so the export stays within what laya-calibrate accepts."""
    now = time.time() if now is None else now
    counts, rows = Counter(), []
    with closing(open_read_only(state)) as db:
        counts["dispositions_table"] = int(has_dispositions(db))
        # One change under several spellings of its address is one change, named canonically.
        changes = sorted({(outcomes.canonical(project), number) for project, number in
                          db.execute("SELECT DISTINCT project, number FROM findings")})
        for project, number in changes:
            by_thread, latest_seen = threads(db, project, number)
            for thread in sorted(by_thread):
                sightings, disposition, stale = by_thread[thread]
                result, evidence = label(sightings, latest_seen, disposition, stale, now, derived=derived)
                if result is None:
                    counts["skipped:" + evidence] += 1
                    continue
                _, _, path, start, _, _, raw = sightings[-1]
                text, has_message = state_of(raw, path, start, cited_line)
                if not text:
                    counts["skipped:unreadable"] += 1
                    continue
                source = f"{project}/{number}#{thread}"
                if scanners.withheld(text) or any(name in source.lower() for name in withheld_identifiers()):
                    counts["skipped:withheld"] += 1
                    continue
                row = (train_row(text, result) if fmt == "laya-train" else
                       {"text": text, "question": QUESTION, "label": result, "source": source, "evidence": evidence})
                # ASCII escapes: a lone surrogate in a stored message stays writable.
                rows.append((sightings[-1][0], len(rows), json.dumps(row) + "\n", evidence, result, has_message))
        db.rollback()
    kept = sorted(sorted(rows, key=lambda r: (-r[0], r[1]))[:limit], key=lambda r: r[1])
    if len(rows) > len(kept):
        counts["skipped:over-limit"] = len(rows) - len(kept)
    for _, _, _, evidence, result, has_message in kept:
        counts[evidence] += 1
        counts["label:" + result] += 1
        counts["without_message"] += not has_message
    return [r[2] for r in kept], counts


def summary(counts, derived):
    lines = []
    if not counts["dispositions_table"]:
        lines.append("No disposition table in the ledger: every label is derived from the sightings alone, "
                     "which is weaker than a recorded fixed or dismissed.")
    if not derived:
        lines.append("Only recorded dispositions are used (--confirmed-only).")
    lines.append("Examples: " + ", ".join(f"{counts['label:' + name]} {name}" for name in (DEFECT, STYLE)) + ".")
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
    parser.add_argument("--no-cited-line", action="store_true",
                        help="leave out the line the finding cited (reviewed source code; on by default, as it helps the model)")
    parser.add_argument("--format", choices=FORMATS, default="calibrate",
                        help="calibrate: examples for laya-calibrate (default); laya-train: rows for laya's fine-tuning")
    args = parser.parse_args(argv)
    state = (args.state or state_dir()).resolve()
    derived = not args.confirmed_only
    try:
        if args.out is not None:
            check_out(args.out, state)
        load_private_repositories(state)
        # Read everything before writing anything, so a failed read leaves an earlier export intact.
        lines, counts = export(state, derived=derived, cited_line=not args.no_cited_line, fmt=args.format)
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
