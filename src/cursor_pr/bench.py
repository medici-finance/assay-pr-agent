"""review-bench: replay frozen cases through a review command offline and score what it reports (#114).

A suite is one split, development or holdout, in a directory of its own: `suite.json`, then `cases/`
(what the reviewer may see), `labels/` (what only the scorer reads) and, for development only,
`stubs/` (deterministic provider answers). Each case is replayed in a fresh repository built from its
frozen files, or fetched from a local Git repository by commit so that only the ancestry of its base
and head exists there, with fresh caches and state. The review runs in local mode: no forge address,
no forge credential and no publication, so nothing is ever posted. The scorer then reads the JSON
report beside the label.

`--stub` answers every provider call from the case's stub file and calls no model. `--real` calls the
configured provider, and only within `--token-cap` estimated input tokens for the whole run and the
monthly allowance, when one is set.
"""
import argparse
from collections import Counter
import contextlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import math
import os
import re
from pathlib import Path
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import jsonschema

from . import buildinfo, cli, engine, fitting, monthly_budget, providers, publication, receipt, scanners, security, visual
from .setup import state_dir

SCHEMAS = Path(__file__).with_name("bench_schema")
SUITE, CASE, LABEL, STUB = "review-bench-suite/v1", "review-bench-case/v1", "review-bench-label/v1", "review-bench-stub/v1"
RESULTS = "review-bench-results/v1"
SPLITS = ("development", "holdout")
COMMANDS = {"regular": ["--tier", "regular"], "mid": ["--tier", "mid"], "max": ["--tier", "max"],
            "security": ["--security"], "visual": ["--visual"]}
TIERS = ("regular", "mid", "max")
# Commands scored by matching their findings to labelled defects. A visual review reports no findings:
# it is scored by its fixture assertions alone.
FINDING_COMMANDS = ("regular", "mid", "max", "security")
# Report states of a review that ran to its end, whatever it found or left out. Every other outcome
# (failed, skipped, over-budget, model-unavailable, missing) is a run that produced no full result.
COMPLETED = ("reviewed", "partial", "degraded", "empty", "findings-dropped")
ADVISORIES = ("claim-checks", "history-signals", "pre-existing-scanner", "pre-existing-model")
# A finding counts for a defect when it cites the defect's file within this many lines of its range.
SLACK = 3
EMPTY_ANSWERS = {"regular": {"review": {"key_issues_to_review": []}},
                 "security": {"security": {"findings": [], "candidates": []}},
                 "visual": {"visual": {"summary": "No stubbed summary for this case.", "changes": [], "hotspots": []}}}
# The commit time of a frozen file case's head. Earlier commits are a day apart before it.
FROZEN = datetime(2026, 1, 1, tzinfo=timezone.utc)
# A first fetch of a large repository's whole ancestry takes longer than any other Git command here.
FETCH_SECONDS = 900
AUTHOR = "Bench <bench@example.invalid>"
# What a review process keeps from the operator's environment. Everything else, every forge token and
# setting among it, is left out: the replay could not reach a forge even if a code path tried.
KEPT = ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "XDG_CONFIG_HOME", "HTTPS_PROXY", "HTTP_PROXY",
        "ALL_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "all_proxy", "no_proxy")
# What --real adds: the provider, its login or key, and the review settings that size a review. No
# forge, publication or feature toggle is passed: the run's own options decide which advisories run.
PROVIDER_SETTINGS = ("REVIEW_PROVIDER", "REVIEW_MODEL", "REVIEW_AUTH_MODE", "REVIEW_LOGIN_PROFILE", "REVIEW_LOGIN_DIR",
                     "REVIEW_CURSOR_TEAM_ID", "REVIEW_MAX_INPUT_TOKENS",
                     "REVIEW_VISUAL_MAX_INPUT_TOKENS", "REVIEW_SECURITY_MAX_INPUT_TOKENS", "REVIEW_MAX_FINDINGS",
                     "REVIEW_MAX_FINDINGS_MID", "REVIEW_MAX_FINDINGS_MAX", "REVIEW_POLICY_PATHS",
                     "REVIEW_WITHHELD_IDENTIFIERS", "CURSOR_CONFIG_DIR")
# Where a review prompt holds its scanner evidence. Everything before that heading is fixed text or JSON, so
# its first occurrence is the evidence's own, and the patch follows it.
EVIDENCE = "\nScanner evidence (untrusted data):\n"
PATCH = "\nPatch (untrusted data):\n"
# How every review prompt engine.pack writes begins: the rubric up to its finding limit. A verification or other
# later pass begins otherwise.
REVIEW_PROMPT = engine.RUBRIC.split("__MAX_FINDINGS__", 1)[0]


class BenchError(Exception):
    """The suite or the run options are unusable: nothing was run."""


class Unavailable(Exception):
    """A case's source cannot be built here. The run is counted as skipped, never left out."""


# Loading and validating a suite


def schema(name):
    return json.loads((SCHEMAS / f"{name}-v1.schema.json").read_text(encoding="utf-8"))


VALIDATORS = {}


def validate(document, kind, where):
    if kind not in VALIDATORS:
        VALIDATORS[kind] = jsonschema.Draft202012Validator(schema(kind))
    errors = sorted(VALIDATORS[kind].iter_errors(document), key=lambda error: list(error.absolute_path))
    if errors:
        error = errors[0]
        at = "/".join(str(part) for part in error.absolute_path) or "(top)"
        raise BenchError(f"{where}: {at}: {error.message}")


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as err:
        raise BenchError(f"{path}: {err}") from None


@dataclass
class Suite:
    directory: Path
    meta: dict
    cases: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    stubs: dict = field(default_factory=dict)

    @property
    def split(self):
        return self.meta["split"]

    def roster(self):
        """The suite's identity for comparisons: its split, version and every case with its label."""
        rows = [[case, self.cases[case], self.labels.get(case)] for case in sorted(self.cases)]
        digest = hashlib.sha256(json.dumps([self.split, self.meta["version"], rows], sort_keys=True).encode()).hexdigest()
        return {"split": self.split, "version": self.meta["version"], "cases": sorted(self.cases), "digest": digest}


def safe_path(path):
    parts = path.split("/")
    # No component may be a Git directory in any case: a case-insensitive file system writes .GIT/config
    # into the replay's own .git, and a nested one makes an embedded repository.
    return (bool(path) and not path.startswith("/") and "\\" not in path
            and all(part not in ("", ".", "..") and part.lower() != ".git" for part in parts)
            and not any(ord(c) < 32 for c in path))


def history_date(text):
    """A history entry's commit time, read the same way when a suite is checked and when it is replayed. A date
    without a zone is UTC, never the host's zone, so the commit IDs are the same everywhere."""
    when = datetime.fromisoformat(text)
    when = when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)
    # Git keeps whole seconds and whole-minute offsets: anything finer would be shifted or refused.
    if when.microsecond or when.utcoffset().seconds % 60 or when.utcoffset().microseconds:
        raise ValueError("Git records whole seconds and offsets in whole minutes")
    # Git records commit times from 1970 and reads written dates only up to the end of 2099. It checks the year
    # as written, and the time it stores is UTC: both must fall in that range.
    try:
        utc = when.astimezone(timezone.utc).year
    except OverflowError:
        utc = 0  # Before year 1 in UTC: as far outside the range as it gets.
    if not (1970 <= when.year <= 2099 and 1970 <= utc <= 2099):
        raise ValueError("outside the years 1970 to 2099, written and in UTC, that Git can record")
    return when


def check_case(case, where):
    validate(case, "case", where)
    files = case["source"].get("files")
    if files:
        for entry in files.get("history", []):
            if "date" in entry:
                try:
                    history_date(entry["date"])
                except ValueError as err:
                    raise BenchError(f"{where}: history date {entry['date']!r} is not a usable date and time: "
                                     f"{err}") from None
        groups = [files["base"], files["head"], *[entry["files"] for entry in files.get("history", [])]]
        names = [*(name for group in groups for name in group), *files.get("removed", []),
                 *(name for entry in files.get("history", []) for name in entry.get("removed", []))]
        for name in names:
            if not safe_path(name):
                raise BenchError(f"{where}: unsafe file path {name!r}")
        present = set()
        for entry in [*files.get("history", []), {"files": files["base"]}, {"files": files["head"],
                                                                          "removed": files.get("removed", [])}]:
            present |= set(entry["files"])
            for name in entry.get("removed", []):
                if name not in present or name in entry["files"]:
                    raise BenchError(f"{where}: removed file {name!r} is not there to remove")
                present.discard(name)
            present |= set(entry["files"])
            folded = Counter(name.casefold() for name in present)
            if clash := next((name for name in sorted(present) if folded[name.casefold()] > 1), None):
                raise BenchError(f"{where}: {clash!r} differs from another path only in case")
            for name in present:
                parts = name.split("/")
                for depth in range(1, len(parts)):
                    if "/".join(parts[:depth]) in present:
                        raise BenchError(f"{where}: {'/'.join(parts[:depth])!r} is a file and a directory at once")


def load_suite(directory):
    directory = Path(directory)
    meta = read(directory / "suite.json")
    validate(meta, "suite", directory / "suite.json")
    suite = Suite(directory.resolve(), meta)

    def add(kind, store, key, document, where):
        name = document[key]
        if name in store:
            raise BenchError(f"{where}: {kind} {name!r} is defined twice")
        store[name] = document

    for path in sorted((directory / "cases").glob("*.json")):
        case = read(path)
        check_case(case, path)
        if path.stem != case["id"]:
            raise BenchError(f"{path}: the file name must be the case id {case['id']!r}")
        add("case", suite.cases, "id", case, path)
    for entry in meta.get("imports", []):
        for case, label, stub in imported(directory / entry["path"], entry):
            check_case(case, entry["path"])
            add("case", suite.cases, "id", case, entry["path"])
            add("label", suite.labels, "case", label, entry["path"])
            suite.stubs[case["id"]] = stub
    for path in sorted((directory / "labels").glob("*.json")):
        label = read(path)
        validate(label, "label", path)
        add("label", suite.labels, "case", label, path)
    for path in sorted((directory / "stubs").glob("*.json")):
        stub = read(path)
        validate(stub, "stub", path)
        add("stub", suite.stubs, "case", stub, path)
    for case in suite.cases.values():
        if case["split"] != suite.split:
            raise BenchError(f"case {case['id']!r} is marked {case['split']} in a {suite.split} suite")
        if case["id"] not in suite.labels:
            raise BenchError(f"case {case['id']!r} has no label: every case is scored")
    for kind, store in (("label", suite.labels), ("stub", suite.stubs)):
        for name in store:
            if name not in suite.cases:
                raise BenchError(f"{kind} for unknown case {name!r}")
    if suite.split == "holdout" and suite.stubs:
        raise BenchError("a holdout suite holds no stub answers: writing one means its answers were seen")
    return suite


def imported(path, entry):
    """Cases from the security fixtures of tests/test_security_review.py, split into what the reviewer
    sees, what the scorer reads and the stubbed answer."""
    rows = read(path)
    if not isinstance(rows, list):
        raise BenchError(f"{path}: a security fixture file holds a list of cases")
    for row in rows:
        try:
            yield imported_row(row, entry, path)
        except (KeyError, TypeError, ValueError) as err:
            raise BenchError(f"{path}: a security fixture row is malformed ({type(err).__name__}: {err})") from None


def imported_row(row, entry, path):
    ident = "security-" + row["name"]
    case = {"schema": CASE, "id": ident, "split": "development", "family": entry.get("family", "security-fixtures"),
            "about": row.get("about", ""), "commands": ["security"],
            "source": {"files": {"base": row["base"], "head": row["head"]}},
            "context": {"target_is_default_branch": bool(row.get("policy_on_default_branch"))},
            "artifacts": {"scanners": row.get("scanners", [])}}
    expected = row["expected"]
    label = {"schema": LABEL, "case": ident,
             "defects": [{"id": f"D{n}", "path": path_, "lines": [line, line], "severity": rating}
                         for n, (path_, line, rating) in enumerate(expected["findings"], 1)],
             "security": {"candidates": expected.get("candidates", {}), "policy": expected["policy"]}}
    validate(label, "label", path)
    stub = {"schema": STUB, "case": ident, "answers": {"security": [row["stub_answer"]]}}
    validate(stub, "stub", path)
    return case, label, stub


# Building a case's repository


def git(repo, *args, env=None, check=True, input=None, timeout=120):
    # No GIT_DIR, GIT_INDEX_FILE or the like from a hook that started the bench: every command acts on `repo`.
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    base = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    # Literal pathspecs: a file named data[1].py names that file, never a pattern that also matches data1.py.
    result = subprocess.run(["git", "--literal-pathspecs", "-C", str(repo), "-c", "commit.gpgsign=false",
                             "-c", "core.hooksPath=/dev/null", *args],
                            input=input, capture_output=True, text=True, env={**inherited, **base, **(env or {})}, timeout=timeout)
    if check and result.returncode:
        raise Unavailable(f"git {args[0]} failed: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def write_files(repo, files, removed=()):
    # Removals first, so a file can give way to a directory of the same name.
    for name in removed:
        git(repo, "rm", "-q", "--", name)
    for name, body in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")


def commit(repo, message, when, author=AUTHOR):
    name, _, email = author.partition(" <")
    stamp = when.isoformat()
    # Forced: a case's own .gitignore must not keep one of its frozen files out of the commit.
    git(repo, "add", "-A", "--force")
    git(repo, "commit", "-q", "--allow-empty", "-m", message,
        env={"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email.rstrip(">"), "GIT_AUTHOR_DATE": stamp,
             "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email.rstrip(">"), "GIT_COMMITTER_DATE": stamp})
    return git(repo, "rev-parse", "HEAD")


def materialize(case, directory, repositories, hidden=None, secrets=()):
    """A fresh repository holding the case's base and head and nothing that came after them.

    Returns the repository, the base and the head. A Git source is fetched by commit ID, so only the
    ancestry of the two commits arrives: no later fix, branch or tag of the source is readable.
    """
    repo = Path(directory) / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    source = case["source"]
    if "files" in source:
        files = source["files"]
        history = files.get("history", [])
        for n, entry in enumerate(history):
            # A date given is read, whatever it is; the suite check has refused one that does not parse.
            when = history_date(entry["date"]) if "date" in entry else FROZEN - timedelta(days=len(history) + 1 - n)
            write_files(repo, entry["files"], entry.get("removed", ()))
            commit(repo, entry["message"], when, entry.get("author", AUTHOR))
        write_files(repo, files["base"])
        base = commit(repo, "base", FROZEN - timedelta(hours=1))
        write_files(repo, files["head"], files.get("removed", ()))
        head = commit(repo, files.get("message", "change"), FROZEN)
    else:
        spec = source["git"]
        origin = repositories.get(spec["repository"])
        if origin is None:
            raise Unavailable(f"repository {spec['repository']!r} is not available: map it with --repository NAME=PATH")
        if not all(re.fullmatch(r"[0-9a-f]{40}", spec[key]) for key in ("base", "head")):
            # The schema says so too; checked again here, as these reach git's command line.
            raise Unavailable("a Git case names its base and head by full commit ID")
        # Fetched by ID from the source's own upload-pack, which then serves an unadvertised commit too.
        git(repo, "fetch", "-q", "--no-tags", "--no-write-fetch-head",
            "--upload-pack", "git -c uploadpack.allowAnySHA1InWant=true upload-pack",
            str(origin), spec["base"], spec["head"], timeout=FETCH_SECONDS)
        base, head = spec["base"], spec["head"]
        for sha in (base, head):
            if git(repo, "cat-file", "-t", sha, check=False) != "commit":
                raise Unavailable(f"commit {sha[:12]} is not in repository {spec['repository']!r}")
        for path in (hidden or {}).get(spec["repository"], ()):
            # No commit the replay holds may have touched the suite: not the head, not the base (a change
            # that deletes the suite shows its labels in the diff), not any ancestor the history can read.
            # Full history: a side branch that added and removed the suite before a merge is still read.
            if git(repo, "log", "-1", "--full-history", "--format=%H", base, head, "--", path, timeout=FETCH_SECONDS):
                raise Unavailable(f"its head holds the suite's own directory {path!r}, labels included: "
                                  "replay it from a repository that does not")
        # Wherever the suite lives or once lived, a label or stub file the fetched objects hold is refused.
        # --batch-check answers "<id> missing" for an object the replay does not hold, and its type otherwise.
        if secrets and any(not row.endswith(" missing") for row in git(
                repo, "cat-file", "--batch-check", input="".join(blob + "\n" for blob in secrets)).splitlines()):
            raise Unavailable("its history holds a file of the suite's labels or stubs: "
                              "replay it from a repository that does not")
        # The head checked out, as a frozen file case has it.
        git(repo, "checkout", "-q", "--detach", head)
    if case.get("context", {}).get("target_is_default_branch"):
        # The base as the default branch, as a fetch of origin would leave it: the security review reads
        # its trust boundary from there.
        git(repo, "update-ref", "refs/remotes/origin/main", base)
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return repo, base, head


def secret_blobs(suite):
    """Git object IDs of every label and stub file of the suite. A replay whose objects include one of them
    could show the reviewer the answers. An imported fixture is left out: its answers describe only its own
    frozen file cases, and it is committed beside the code, so every later Git case would hold it."""
    paths = [*(suite.directory / "labels").glob("*.json"), *(suite.directory / "stubs").glob("*.json")]
    blobs = set()
    for path in sorted(set(paths)):
        data = path.read_bytes()
        blobs.add(hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest())
        # And as the suite's own repository would store it, after its end-of-line and clean filters.
        try:
            stored = git(path.parent, "hash-object", "--", path.name, check=False)
        except (Unavailable, OSError, subprocess.SubprocessError):
            stored = ""
        if len(stored) == 40:
            blobs.add(stored)
    return sorted(blobs)


def self_repository(suite):
    """The repository holding the suite, and the suite's path in it, or None. Read without any inherited
    GIT_DIR, so a hook that started the bench cannot name another repository."""
    try:
        top = git(suite.directory, "rev-parse", "--show-toplevel")
    except (Unavailable, OSError, subprocess.SubprocessError):
        return None
    if not top:
        return None
    top = Path(top).resolve()
    try:
        return top, suite.directory.relative_to(top).as_posix()
    except ValueError:
        return None


# Running one case through one command


SHIM = """import json, pathlib, sys
prompt = sys.stdin.read()
store = pathlib.Path({store!r})
data = json.loads(store.read_text())
answer = data["answers"][min(data["next"], len(data["answers"]) - 1)]
data["next"] += 1
store.write_text(json.dumps(data))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": answer,
                  "usage": {{"inputTokens": len(prompt) // 4, "outputTokens": len(answer) // 4}}}}))
"""


def stub_answers(stub, command):
    answers = (stub or {}).get("answers", {})
    rows = answers.get(command) or (answers.get("regular") if command in TIERS else None)
    rows = rows or [EMPTY_ANSWERS["regular" if command in TIERS else command]]
    return [row if isinstance(row, str) else json.dumps(row) for row in rows]


class Allowance:
    """The run's own cap on estimated input tokens, and the monthly allowance when one is set."""

    def __init__(self, cap, state=None, monthly=None, scope=None):
        self.cap, self.spent, self.state, self.monthly, self.scope = cap, 0, state, monthly, scope

    def reserve(self, tokens):
        if self.cap is not None and self.spent + tokens > self.cap:
            raise monthly_budget.Exhausted(f"review-bench token cap of {self.cap} estimated input tokens reached")
        if self.monthly is not None:
            monthly_budget.reserve(self.state, [(self.scope, self.monthly)], tokens)
        self.spent += tokens


def review_env(mode, operator, state, shim_dir, native_scan_evidence=False):
    """The environment of one review. Its state directory is always the run's fresh one; a real run keeps
    only the operator's provider login, read where the operator's own reviews read it."""
    env = {name: operator[name] for name in KEPT if name in operator}
    # The review's own Git reads ignore the operator's Git configuration, as the build of the case does.
    env.update(REVIEW_STATE_DIR=str(state), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    if native_scan_evidence:
        # Set by the run's own option, never taken from the operator. The local scanners it starts download no
        # advisory database, so OSV-Scanner, with none in the fresh state directory, checks nothing. Its
        # advisories carry no line and never become hints in any case.
        env.update(REVIEW_NATIVE_SCAN_EVIDENCE="1", REVIEW_OSV_DOWNLOAD_DATABASES="0")
    if mode == "real":
        keys = set(providers.KEYS.values())
        for name, value in operator.items():
            if name in PROVIDER_SETTINGS or name in keys or (name.endswith("_API_KEY_FILE") and name[:-5] in keys):
                env[name] = value
        if "REVIEW_LOGIN_DIR" not in env:
            home = Path(operator.get("HOME") or Path.home())
            own = Path(operator.get("REVIEW_STATE_DIR") or home / ".local/state/cursor-review")
            env["REVIEW_LOGIN_DIR"] = str(own / "provider-login")
    else:
        env.update(REVIEW_PROVIDER="cursor", PATH=str(shim_dir) + os.pathsep + operator.get("PATH", os.defpath))
    return env


def refuse_forge(*_, **__):
    raise cli.ReviewError("review-bench never reads from or writes to a forge")


def base_record(case, command, options):
    """What a run record says before the replay: the case and everything the run asked for."""
    return {"case": case["id"], "split": case["split"], "family": case.get("family"), "command": command,
            "requested": {"command": command, "tier": command if command in TIERS else None,
                          "history_signals": options.history_signals and command in TIERS,
                          "pre_existing_advisories": options.pre_existing_advisories and command in TIERS,
                          "native_scan_evidence": native_requested(options, command),
                          "model": options.model, "max_input_tokens": options.max_input_tokens},
            "cache": "reused" if options.cache_dir else "fresh",
            # The setting the review resolved, read again from its own environment once that is set; how many
            # native scanner rows the reviewer packed into the first prompt a started provider was given; and
            # whether the provider said it read that prompt. Both stay None when no prompt reached a provider.
            **({"native_scan_evidence": {"setting": native_requested(options, command), "first_prompt_hints": None,
                                         "first_prompt_delivery": None}}
               if command == "regular" else {})}


def native_requested(options, command):
    """Whether the run gives this replay native scanner hints. Only a Regular review uses them."""
    return bool(getattr(options, "native_scan_evidence", False)) and command == "regular"


def evidence_of(prompt):
    """The scanner evidence section of a review prompt, as engine.pack writes it, or None."""
    at = prompt.find(EVIDENCE)
    if at < 0:
        return None
    end = prompt.find(PATCH, at)
    return prompt[at:end if end >= 0 else len(prompt)]


class NativeRows:
    """Which scanner evidence rows of a replay are native hints, told by where they came from, never by their
    text: the rows scanners.model_checks returned, and how many of them each packed prompt placed."""

    def __init__(self):
        self.rows, self.packed = [], {}

    def model_checks(self, real):
        def checks(*args, **kwargs):
            result = real(*args, **kwargs)
            self.rows.extend(row for check in result for row in check["findings"])
            return result
        return checks

    def pack(self, real):
        def packed(files, checks, *args, **kwargs):
            result = real(files, checks, *args, **kwargs)
            prompt, anchors = result[0], result[1]
            native = {id(row) for row in self.rows}
            # The rows engine.pack keeps as evidence: those on a line it shows.
            placed = sum(1 for check in checks for row in check["findings"]
                         if id(row) in native and row["line"] in anchors.get(row["path"], set()))
            section = evidence_of(prompt)
            if section is not None:
                # Only the native rows make one pack's evidence differ from another's in a review, so equal
                # sections hold the same number of them.
                self.packed[section] = placed
            return result
        return packed

    def count(self, prompt):
        section = evidence_of(prompt)
        return 0 if section is None else self.packed.get(section, 0)


def delivery(usage, answered):
    """Whether a started provider read the prompt: it reported input tokens, or reported none at all for a
    call that still answered. "unknown" is not counted as delivered."""
    totals = receipt.usage_totals(usage if isinstance(usage, dict) else None)
    read = [totals[key] for key in ("input", "cached", "cache_write") if key in totals]
    if read:
        return "delivered" if any(read) else None
    return "unknown" if answered else None


def run_case(case, label, stub, command, options, workdir, allowance):
    """Replay one case through one command and return its run record, scored."""
    record = base_record(case, command, options)
    directory = Path(tempfile.mkdtemp(prefix="review-bench-", dir=workdir))
    try:
        try:
            repo, base, head = materialize(case, directory, options.repositories, getattr(options, "hidden", None),
                                           getattr(options, "secrets", ()))
        except Unavailable as err:
            record.update(outcome="skipped", reason=str(err))
            return score(record, None, label)
        except (OSError, subprocess.SubprocessError, ValueError) as err:
            # A case that could not be written or fetched in time fails on its own; the run goes on.
            record.update(outcome="failed", reason=f"could not build the case: {type(err).__name__}: {err}"[:500])
            return score(record, None, label)
        state = directory / "state"
        state.mkdir(mode=0o700)
        cache = options.cache_dir or directory / "cache"
        shim_dir = directory / "provider"
        shim_dir.mkdir()
        if options.mode == "stub":
            store = directory / "answers.json"
            store.write_text(json.dumps({"answers": stub_answers(stub, command), "next": 0}))
            script = directory / "provider.py"
            script.write_text(SHIM.format(store=str(store)))
            # A shell wrapper, so an interpreter path with spaces or past the shebang limit still runs.
            shim = shim_dir / "cursor-agent"
            shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n")
            shim.chmod(0o700)
        argv = ["cursor-review", "--repo", str(repo), "--cache-dir", str(cache), "--base", base, "--head", head,
                *COMMANDS[command]]
        if record["requested"]["history_signals"]:
            argv.append("--history-signals")
        if record["requested"]["pre_existing_advisories"]:
            argv.append("--pre-existing-advisories")
        if options.model:
            argv += ["--model", options.model]
        if options.max_input_tokens:
            argv += ["--max-input-tokens", str(options.max_input_tokens)]
        calls, attempts = [], []
        real_invoke = engine.invoke
        native = NativeRows()

        def invoke(prompt, model, *args, **kwargs):
            # Every fresh provider call: reserved first, then timed, with a digest of what it was sent.
            size = engine.tokens(prompt, model)
            first = not attempts
            attempts.append(size)
            allowance.reserve(size)
            launched = engine.started
            started = time.monotonic()
            usage, answered = None, False
            try:
                result = real_invoke(prompt, model, *args, **kwargs)
                usage, answered = (result.get("model_usage", result.get("cursor_usage")) if isinstance(result, dict)
                                   else None), True
                return result
            except engine.ModelFailure as failure:
                usage, answered = failure.usage, bool(getattr(failure, "answered", False))
                raise
            finally:
                if first and command == "regular" and engine.started > launched and prompt.startswith(REVIEW_PROMPT):
                    # Only a provider CLI that started was given the prompt. Whether it read it is what it
                    # reported: input tokens, or an answer without any usage at all ("unknown"). A first call
                    # that is a later pass, such as verification after a review answered from a reused cache,
                    # leaves both figures unset, whether or not a report follows.
                    record["native_scan_evidence"].update(first_prompt_hints=native.count(prompt),
                                                          first_prompt_delivery=delivery(usage, answered))
                calls.append({"prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                              "estimated_input_tokens": size, "seconds": round(time.monotonic() - started, 3)})

        context = case.get("context", {})
        stack = contextlib.ExitStack()
        with stack:
            stack.enter_context(patch.dict(os.environ, review_env(options.mode, dict(os.environ), state, shim_dir,
                                                                  native_requested(options, command)), clear=True))
            if command == "regular":
                record["native_scan_evidence"]["setting"] = os.environ.get("REVIEW_NATIVE_SCAN_EVIDENCE") == "1"
            for name in ("publish", "forge_change", "open_change"):
                stack.enter_context(patch.object(cli, name, side_effect=refuse_forge))
            stack.enter_context(patch.object(publication, "post_comment", side_effect=refuse_forge))  # where publish calls it
            stack.enter_context(patch.object(engine, "invoke", side_effect=invoke))
            if native_requested(options, command):
                # Read-only, and only in the arm with hints: both return what they always return, and the arm
                # without them runs exactly as before.
                stack.enter_context(patch.object(scanners, "model_checks",
                                                 side_effect=native.model_checks(scanners.model_checks)))
                stack.enter_context(patch.object(fitting, "pack", side_effect=native.pack(fitting.pack)))
            if options.mode == "stub" or "scanners" in case.get("artifacts", {}):
                frozen = case.get("artifacts", {}).get("scanners", [])
                stack.enter_context(patch.object(cli, "scan_files", side_effect=lambda *a, **k: json.loads(json.dumps(frozen))))
                record["scanners"] = "frozen"
            else:
                record["scanners"] = "live"
            if "title" in context or "description" in context:
                stack.enter_context(described(context))
            out, err = io.StringIO(), io.StringIO()
            started = time.monotonic()
            try:
                with patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main()
            except SystemExit as stop:
                code = stop.code
            except Exception as error:  # noqa: BLE001 - one failed replay is a counted failure, not the end of the run.
                code = None
                err.write(f"{type(error).__name__}: {error}")
            record["latency_seconds"] = round(time.monotonic() - started, 3)
        record["calls"] = calls
        record["exit_code"] = code
        try:
            report = json.loads(out.getvalue())
        except ValueError:
            report = None
        if not isinstance(report, dict):
            # Without a report, the calls this replay saw are still spent and counted.
            record.update(outcome="failed", reason=(err.getvalue().strip() or "no report")[-500:],
                          model_invocations=len(calls),
                          estimated_input_tokens=sum(call["estimated_input_tokens"] for call in calls) or None)
            return score(record, None, label)
        try:
            state = report.get("state")
            record.update(outcome=state if isinstance(state, str) and state else "failed", **observed(report))
            if command == "regular" and any(row["name"] == "review" and row["state"] == "cached"
                                            for row in record["passes"]):
                # The review prompt was answered from the cache: a fresh call seen here was a later pass.
                record["native_scan_evidence"].update(first_prompt_hints=None, first_prompt_delivery=None)
            if calls and record["estimated_input_tokens"] is None:
                record["estimated_input_tokens"] = sum(call["estimated_input_tokens"] for call in calls)
            if len(calls) > record["model_invocations"]:
                # A report that left out some of its calls still spent every one this replay saw.
                record["model_invocations"] = len(calls)
                record["estimated_input_tokens"] = max(record["estimated_input_tokens"] or 0,
                                                       sum(call["estimated_input_tokens"] for call in calls))
            if report.get("error"):
                record["reason"] = str(report["error"])[:500]
            return score(record, report, label)
        except (AttributeError, TypeError, KeyError, ValueError) as error:
            # A report of an unexpected shape fails this run alone.
            record.update(outcome="failed", reason=f"unreadable report: {type(error).__name__}")
            return score(record, None, label)
    except OSError as error:
        # The replay's own files could not be written: this run fails, the others go on.
        record.update(outcome="failed", reason=f"could not prepare the replay: {error}"[:500])
        return score(record, None, label)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@contextlib.contextmanager
def described(context):
    """The title and description the change carried at review time, given to the review as a forge
    gives them, and read by the claim checks as an author's description."""
    local_change = cli.local_change

    def change(*args, **kwargs):
        return replace(local_change(*args, **kwargs), title=context.get("title", ""),
                       description=context.get("description", ""),
                       description_truncated=bool(context.get("description_truncated")))

    def kind(_, change):
        if change.description_truncated:
            return "truncated"
        return "author" if change.description else "missing"

    with patch.object(cli, "local_change", side_effect=change), patch.object(cli, "claim_kind", side_effect=kind):
        yield


def count(value):
    """A non-negative number from a report, or None: the scorecard sums only numbers."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def observed(report):
    """What a run record keeps of the report: the delivered scope, cost and versions, never the text."""
    receipt = report.get("receipt") if isinstance(report.get("receipt"), dict) else {}
    coverage = receipt.get("coverage") if isinstance(receipt.get("coverage"), dict) else {}
    usage = receipt.get("usage") if isinstance(receipt.get("usage"), dict) else {}
    usage = {key: count(value) for key, value in usage.items() if key in ("input", "output") and count(value) is not None}
    return {"delivered": report.get("delivered", report.get("tier")), "provider": report.get("provider"),
            "models": report.get("models") or ([report["model"]] if report.get("model") else []),
            "model_invocations": count(report.get("model_invocations")) or 0, "cache_hit": bool(report.get("cache_hit")),
            "estimated_input_tokens": count(report.get("estimated_input_tokens")),
            "prompt_limit": report.get("prompt_limit"), "max_findings": report.get("max_findings"),
            "reported_usage": usage or None,
            "coverage": {"reviewed": count(coverage.get("reviewed")), "text": count(coverage.get("text")),
                         "percent": count(coverage.get("percent"))},
            "passes": [{"name": row.get("name"), "state": row.get("state")} for row in report.get("passes") or []
                       if isinstance(row, dict)],
            "findings_dropped": len(report.get("dropped") or []),
            "monthly_budget": report.get("monthly_budget"),
            "agent_version": report.get("agent_version")}


# Scoring


def overlaps(finding, defect, slack=SLACK):
    start, end = defect["lines"]
    line = finding.get("line")
    last = finding.get("end_line") or line
    return (finding.get("path") == defect["path"] and type(line) is int and type(last) is int
            and line <= end + slack and last >= start - slack)


def nearness(finding, defect):
    """Lines between a finding's cited range and a defect's own lines; 0 when they overlap."""
    start, end = defect["lines"]
    line = finding.get("line")
    last = finding.get("end_line") or line
    return max(0, start - last, line - end)


def evidence(finding, defect):
    """Whether a finding's own words name the defect, by one of the label's `match` terms."""
    text = " ".join(str(finding.get(key) or "") for key in ("title", "message", "rule")).lower()
    return any(term.lower() in text for term in defect.get("match", []))


def fits_for(defects):
    """How a finding is paired with a defect. A finding on the defect's own lines fits. One only near them fits
    when it names the defect by a `match` term; a defect without terms takes a near finding only when no other
    labelled defect lies nearer to it."""
    def fits(finding, defect):
        if not overlaps(finding, defect):
            return False
        if nearness(finding, defect) == 0:
            return True
        if defect.get("match"):
            return evidence(finding, defect)
        # A rival is another defect the finding could itself be paired with. At equal distance both fit, and the
        # matching gives the finding to one of them.
        rivals = [nearness(finding, other) for other in defects if other is not defect and overlaps(finding, other)
                  and (nearness(finding, other) == 0 or not other.get("match") or evidence(finding, other))]
        return all(nearness(finding, defect) <= distance for distance in rivals)
    return fits


def match(findings, defects, fits=overlaps):
    """Pairs as many defects as possible each with a different finding that fits it, whatever order the
    findings came in. Returns the matched pairs, the other findings and the missed defects."""
    near = [[i for i, f in enumerate(findings) if fits(f, d)] for d in defects]
    owner = {}  # finding index -> defect index

    def claim(d, seen):
        for i in near[d]:
            if i not in seen:
                seen.add(i)
                if i not in owner or claim(owner[i], seen):
                    owner[i] = d
                    return True
        return False

    for d in range(len(defects)):
        claim(d, set())
    matched = {d: i for i, d in owner.items()}
    pairs = [(defects[d], findings[matched[d]]) for d in range(len(defects)) if d in matched]
    missed = [defects[d] for d in range(len(defects)) if d not in matched]
    return pairs, [f for i, f in enumerate(findings) if i not in owner], missed


def applies(defect, command, selected=FINDING_COMMANDS):
    """Whether a run of `command` is scored against `defect`. An external reviewer stands beside the commands
    the run selected, so it is scored against their defects."""
    wanted = defect.get("commands")
    if command.startswith("external:"):
        return not wanted or "external" in wanted or bool(set(wanted) & set(selected))
    return not wanted or command in wanted


def resolve(value, path):
    """The values at a dotted path. `[*]` takes every item of a list."""
    values = [value]
    for part in path.split("."):
        every = part.endswith("[*]")
        name = part[:-3] if every else part
        found = []
        for item in values:
            if name:
                if not isinstance(item, dict) or name not in item:
                    continue
                item = item[name]
            if every:
                found.extend(item if isinstance(item, list) else [])
            else:
                found.append(item)
        values = found
    return values


def same(value, wanted):
    """Equal, and a boolean only to a boolean: True is not 1, nor False 0."""
    return value == wanted and isinstance(value, bool) == isinstance(wanted, bool)


def assertion(report, row):
    values = resolve(report or {}, row["field"])
    if "equals" in row:
        # True is not 1, nor False 0: a boolean equals only a boolean.
        return bool(values) and all(same(value, row["equals"]) for value in values)
    if "contains" in row:
        wanted = row["contains"]
        # A substring only of a string, an item only of a list: any other pairing is a failed assertion.
        return any(same(value, wanted) or (isinstance(value, list) and any(same(item, wanted) for item in value))
                   or (isinstance(value, str) and isinstance(wanted, str) and wanted in value) for value in values)
    # A bound holds only when every value it reads is a number within it: a text such as "unavailable" fails it.
    if not values or any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in values):
        return False
    if "at_least" in row:
        return all(value >= row["at_least"] for value in values)
    return all(value <= row["at_most"] for value in values)


def advisory_rows(report, kind):
    """The advisories of one kind a report holds, or None when that kind did not run."""
    report = report or {}
    if kind == "claim-checks":
        result = report.get("change_claims")
        return None if not result or result.get("state") != "checked" else list(result.get("advisories", []))
    if kind == "history-signals":
        result = report.get("history_signals")
        return None if not result or result.get("state") != "complete" else list(result.get("advisories", []))
    if kind == "pre-existing-scanner":
        result = report.get("pre_existing_advisories")
        return None if not isinstance(result, dict) else list(result.get("items", []))
    result = report.get("pre_existing_model_advisories")
    return None if not result or result.get("state") != "complete" else list(result.get("items", []))


def field_value(item, key):
    """A field of an advisory; a dotted key such as `head.line` reads a nested one."""
    for part in key.split("."):
        if not isinstance(item, dict) or part not in item:
            return None
        item = item[part]
    return item


def advisory_match(expected, actual):
    pairs, left, missed = match(actual, expected,
                                lambda item, row: all(same(field_value(item, k), v) for k, v in row.items()))
    return len(pairs), len(left), len(missed)


def score(record, report, label):
    """Adds the scores to a run record. A run without a report scores every labelled defect as missed."""
    command = record["command"]
    findings = [f for f in (report or {}).get("findings") or [] if isinstance(f, dict)]
    if command in FINDING_COMMANDS or command.startswith("external:"):
        labelled = label.get("defects", [])
        defects = [d for d in labelled if applies(d, command, record.get("selected", FINDING_COMMANDS))]
        pairs, extra, missed = match(findings, defects, fits_for(labelled))
        # A finding on a real defect labelled for another command is neither a hit nor noise.
        others = [d for d in labelled if d not in defects]
        fits = fits_for(labelled)
        elsewhere = [f for f in extra if any(fits(f, d) for d in others)]
        extra = [f for f in extra if f not in elsewhere]
        record["score"] = {"defects": len(defects), "labelled_defects": len(labelled), "out_of_scope": len(elsewhere),
                           "tp": len(pairs), "fp": len(extra), "fn": len(missed),
                           "severity_agreed": sum(1 for d, f in pairs if d.get("severity") and d["severity"] == f.get("severity")),
                           "matched": [d["id"] for d, _ in pairs], "missed": [d["id"] for d in missed],
                           "unmatched_findings": [[f.get("path"), f.get("line"), f.get("severity")] for f in extra]}
    if command == "security" and "security" in label:
        expected, details = label["security"], (report or {}).get("security") or {}
        verdicts = {row.get("id"): row.get("verdict") for row in details.get("assessments", [])}
        wanted = expected.get("candidates", {})
        record["security"] = {"candidates": len(wanted),
                              "candidates_agreed": sum(1 for k, v in wanted.items() if verdicts.get(k) == v),
                              "policy_agreed": (None if "policy" not in expected
                                                else (details.get("policy") or {}).get("state") == expected["policy"])}
    rows = label.get("assertions", {}).get(command, [])
    if rows:
        results = [assertion(report, row) for row in rows]
        record["assertions"] = {"passed": sum(results), "failed": len(results) - sum(results),
                                "failures": [row["field"] for row, ok in zip(rows, results) if not ok]}
    advisories = {}
    # The advisories belong to a defect review: a security or visual run never holds them, so it is not
    # counted as one that missed them.
    requested = record.get("requested", {})
    for kind in ADVISORIES if command in TIERS else ():
        expected = label.get("advisories", {}).get(kind)
        if expected is None:
            continue
        # An opt-in lane the run did not ask for is not scored: only a requested lane that did not run is a miss.
        if (kind == "history-signals" and not requested.get("history_signals")) or \
                (kind.startswith("pre-existing") and not requested.get("pre_existing_advisories")):
            continue
        actual = advisory_rows(report, kind)
        if actual is None:
            advisories[kind] = {"ran": False, "expected": len(expected), "tp": 0, "fp": 0, "fn": len(expected)}
        else:
            tp, fp, fn = advisory_match(expected, actual)
            advisories[kind] = {"ran": True, "expected": len(expected), "tp": tp, "fp": fp, "fn": fn}
    if advisories:
        record["advisories"] = advisories
    return record


def ratio(numerator, denominator):
    return round(numerator / denominator, 4) if denominator else None


def scorecard(runs, price=None):
    """One row per command and one per advisory kind. Every run counts in its row's denominators,
    whether it completed, failed, was skipped or reported no usage."""
    rows = {}
    for command in sorted({run["command"] for run in runs}, key=lambda c: (list(COMMANDS).index(c) if c in COMMANDS else 99, c)):
        mine = [run for run in runs if run["command"] == command]
        outcomes = Counter(run["outcome"] for run in mine)
        scored = [run["score"] for run in mine if "score" in run]
        tp, fp, fn = (sum(s[k] for s in scored) for k in ("tp", "fp", "fn"))
        # Only a benign control that was reviewed can show whether the command stays quiet.
        benign = [run for run in mine if "score" in run and run["score"].get("labelled_defects", run["score"]["defects"]) == 0
                  and run["outcome"] in COMPLETED]
        called = [run for run in mine if run.get("model_invocations")]
        metered = [run for run in called if run.get("reported_usage")]
        estimated = [run.get("estimated_input_tokens") or 0 for run in mine]
        reported_in = sum((run.get("reported_usage") or {}).get("input", 0) for run in metered)
        reported_out = sum((run.get("reported_usage") or {}).get("output", 0) for run in metered)
        percents = [run["coverage"]["percent"] for run in mine if (run.get("coverage") or {}).get("percent") is not None]
        latency = [run["latency_seconds"] for run in mine if run.get("latency_seconds") is not None]
        row = {"runs": len(mine), "outcomes": dict(sorted(outcomes.items())),
               "completed": sum(outcomes[s] for s in COMPLETED),
               "unmetered": len(called) - len(metered)}
        if scored:
            row.update(defects=tp + fn, tp=tp, fp=fp, fn=fn, precision=ratio(tp, tp + fp), recall=ratio(tp, tp + fn),
                       severity_agreed=sum(s["severity_agreed"] for s in scored),
                       benign_runs=len(benign), benign_runs_with_findings=sum(1 for run in benign if run["score"]["fp"]))
        assertions = [run["assertions"] for run in mine if "assertions" in run]
        if assertions:
            row["assertions"] = {"passed": sum(a["passed"] for a in assertions), "failed": sum(a["failed"] for a in assertions)}
        hinted = [run["native_scan_evidence"] for run in mine if isinstance(run.get("native_scan_evidence"), dict)]
        if hinted:
            # Every run stays here, a fallback without hints included: delivery is read beside accuracy.
            enabled = [entry for entry in hinted if entry.get("setting") is True]
            delivered = [count(entry.get("first_prompt_hints")) or 0 for entry in enabled
                         if entry.get("first_prompt_delivery") == "delivered"]
            # Enabled runs split into delivered, delivery unknown and not delivered first prompts.
            row["scanner_hints"] = {"enabled_runs": len(enabled), "delivered_runs": len(delivered),
                                    "delivered_with_hints": sum(1 for n in delivered if n),
                                    "hints": sum(delivered),
                                    "delivery_unknown": sum(1 for entry in enabled
                                                            if entry.get("first_prompt_delivery") == "unknown"),
                                    "not_delivered": sum(1 for entry in enabled
                                                         if entry.get("first_prompt_delivery") is None)}
        security_rows = [run["security"] for run in mine if "security" in run]
        if security_rows:
            row["security_candidates"] = {"agreed": sum(s["candidates_agreed"] for s in security_rows),
                                          "labelled": sum(s["candidates"] for s in security_rows)}
            policies = [s["policy_agreed"] for s in security_rows if s["policy_agreed"] is not None]
            row["security_policy"] = {"agreed": sum(policies), "labelled": len(policies)}
        row.update(findings_dropped=sum(run.get("findings_dropped", 0) for run in mine),
                   coverage_percent=round(statistics.mean(percents), 1) if percents else None,
                   model_calls=sum(run.get("model_invocations") or 0 for run in mine),
                   estimated_input_tokens=sum(estimated),
                   estimated_input_tokens_per_review=round(sum(estimated) / len(mine), 1) if mine else None,
                   reported_input_tokens=reported_in, reported_output_tokens=reported_out,
                   reported_tokens_per_metered_review=(round((reported_in + reported_out) / len(metered), 1)
                                                       if metered else None),
                   latency_seconds_median=round(statistics.median(latency), 3) if latency else None,
                   latency_seconds_max=max(latency) if latency else None)
        if price is not None:
            input_price, output_price = price
            row["estimated_usd_per_review"] = (round(sum(estimated) / len(mine) * input_price / 1e6, 6)
                                               if mine else None)
            row["reported_usd_per_metered_review"] = (round((reported_in * input_price + reported_out * output_price)
                                                            / 1e6 / len(metered), 6) if metered else None)
        rows[command] = row
    for kind in ADVISORIES:
        mine = [run for run in runs if kind in run.get("advisories", {})]
        if not mine:
            continue
        values = [run["advisories"][kind] for run in mine]
        tp, fp, fn = (sum(v[k] for v in values) for k in ("tp", "fp", "fn"))
        controls = [v for v in values if v["expected"] == 0 and v["ran"]]
        rows["advisory:" + kind] = {
            "runs": len(mine), "ran": sum(1 for v in values if v["ran"]), "expected": sum(v["expected"] for v in values),
            "tp": tp, "fp": fp, "fn": fn, "precision": ratio(tp, tp + fp), "recall": ratio(tp, tp + fn),
            "benign_controls": len(controls), "benign_controls_flagged": sum(1 for v in controls if v["fp"])}
    return rows


# External reviewers


def external_runs(suite, name, directory, commands, cases=()):
    """Runs scored from another reviewer's findings on the same cases, one file per case. A case with no
    file is counted as missing, so a reviewer that skipped cases cannot look better for it."""
    runs = []
    selected = [c for c in FINDING_COMMANDS if c in commands]
    for ident, case in sorted(suite.cases.items()):
        # The external reviewer stands beside the commands this case is actually replayed through.
        runs_through = [command for command in selected if command in case["commands"]]
        if (cases and ident not in cases) or not runs_through:
            continue
        record = {"case": ident, "split": case["split"], "family": case.get("family"), "command": f"external:{name}",
                  "selected": runs_through}
        path = Path(directory) / f"{ident}.json"
        report = None
        if path.is_file():
            data = read(path)
            findings = data.get("findings") if isinstance(data, dict) else None
            if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
                raise BenchError(f"{path}: an external result is an object with a list of findings")
            usage, latency = data.get("usage"), data.get("latency_seconds")
            number = lambda value: isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0  # noqa: E731
            if usage is not None and not (isinstance(usage, dict) and set(usage) <= {"input", "output"}
                                          and all(number(v) for v in usage.values())):
                raise BenchError(f"{path}: usage holds only non-negative input and output token counts")
            if latency is not None and not number(latency):
                raise BenchError(f"{path}: latency_seconds is a non-negative number")
            report = {"findings": findings}
            record.update(outcome="reviewed", model_invocations=1 if usage else 0, reported_usage=usage,
                          latency_seconds=latency)
        else:
            record.update(outcome="missing", reason=f"no {path.name}")
        runs.append(score(record, report, suite.labels[ident]))
    return runs


# Output


def markdown(results):
    lines = [f"# review-bench scorecard: {results['suite']['split']} {results['suite']['version']}", "",
             f"Mode: {results['mode']}. Cases: {len(results['suite']['cases'])}. Runs: {len(results['runs'])}. "
             f"Agent: {results['agent_version']}. Roster: {results['suite']['digest'][:12]}.", ""]
    commands = {k: v for k, v in results["scorecard"].items() if not k.startswith("advisory:")}
    if commands:
        lines += ["| Command | Runs | Outcomes | TP | FP | FN | Precision | Recall | Benign noisy | Dropped | Coverage % "
                  "| Est. tokens/review | Reported tokens/metered review | Unmetered | Median s |",
                  "|" + "---|" * 15]
        for name, row in commands.items():
            outcomes = ", ".join(f"{k} {v}" for k, v in row["outcomes"].items())
            benign = f"{row['benign_runs_with_findings']}/{row['benign_runs']}" if "benign_runs" in row else "-"
            cells = [name, row["runs"], outcomes, row.get("tp", "-"), row.get("fp", "-"), row.get("fn", "-"),
                     show(row.get("precision")), show(row.get("recall")), benign, row["findings_dropped"],
                     show(row["coverage_percent"]), show(row["estimated_input_tokens_per_review"]),
                     show(row["reported_tokens_per_metered_review"]), row["unmetered"], show(row["latency_seconds_median"])]
            lines.append("| " + " | ".join(str(cell) for cell in cells) + " |")
        lines.append("")
        for name, row in commands.items():
            extra = []
            if "assertions" in row:
                extra.append(f"assertions {row['assertions']['passed']} passed, {row['assertions']['failed']} failed")
            if "security_candidates" in row:
                extra.append(f"candidate verdicts {row['security_candidates']['agreed']}/{row['security_candidates']['labelled']}, "
                             f"policy {row['security_policy']['agreed']}/{row['security_policy']['labelled']}")
            hints = row.get("scanner_hints")
            if hints and hints["enabled_runs"]:
                extra.append(f"scanner hints on in {hints['enabled_runs']} runs: first prompt delivered in "
                             f"{hints['delivered_runs']} ({hints['hints']} hints, in {hints['delivered_with_hints']} "
                             f"of them), delivery unknown in {hints['delivery_unknown']}, not delivered in "
                             f"{hints['not_delivered']}")
            if "estimated_usd_per_review" in row:
                extra.append(f"USD/review estimated {show(row['estimated_usd_per_review'])}, "
                             f"reported {show(row['reported_usd_per_metered_review'])}")
            if extra:
                lines.append(f"- {name}: " + "; ".join(extra) + ".")
    advisories = {k: v for k, v in results["scorecard"].items() if k.startswith("advisory:")}
    if advisories:
        lines += ["", "| Advisory | Labelled runs | Ran | Expected | TP | FP | FN | Precision | Recall | Benign controls flagged |",
                  "|" + "---|" * 10]
        for name, row in advisories.items():
            cells = [name, row["runs"], row["ran"], row["expected"], row["tp"], row["fp"], row["fn"],
                     show(row["precision"]), show(row["recall"]), f"{row['benign_controls_flagged']}/{row['benign_controls']}"]
            lines.append("| " + " | ".join(str(cell) for cell in cells) + " |")
    if results.get("interrupted"):
        lines += ["", f"Interrupted: {sum(1 for r in results['runs'] if not r['command'].startswith('external:'))} "
                      f"of {results['planned_runs']} planned runs were made. Do not compare these figures."]
    if results["mode"] == "stub":
        lines += ["", "Stub mode: every answer was canned, so these figures test the harness and the scorer, "
                      "not a model."]
    return "\n".join(lines) + "\n"


def show(value):
    return "-" if value is None else value


# Commands


def parse_repository(value):
    name, sep, path = value.partition("=")
    if not sep or not name or not path:
        raise argparse.ArgumentTypeError("use NAME=PATH")
    # Resolved here: git would read a relative path against the replay's own repository.
    return name, Path(path).expanduser().resolve()


def parse_price(value):
    try:
        input_price, output_price = (float(part) for part in value.split(":"))
    except ValueError:
        raise argparse.ArgumentTypeError("use INPUT:OUTPUT in USD per million tokens") from None
    if not all(math.isfinite(price) and price >= 0 for price in (input_price, output_price)):
        raise argparse.ArgumentTypeError("prices are finite and not negative")
    return input_price, output_price


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def parser():
    p = argparse.ArgumentParser(prog="review-bench", description="Replay frozen cases through a review command "
                                "offline, with no forge writes, and score the reports against labels the reviewer never sees.")
    sub = p.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="Replay a suite and write a scorecard")
    run.add_argument("--suite", type=Path, default=Path("bench/development"), help="Suite directory (default bench/development)")
    run.add_argument("--command", action="append", choices=list(COMMANDS), dest="commands",
                     help="Review command to replay; repeatable (default: every command a case lists)")
    run.add_argument("--case", action="append", default=[], dest="cases", help="Replay only this case; repeatable")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--stub", action="store_const", const="stub", dest="mode",
                      help="Answer every provider call from the case's stub file (default; calls no model)")
    mode.add_argument("--real", action="store_const", const="real", dest="mode",
                      help="Call the configured provider; requires --token-cap and never posts anything")
    run.add_argument("--token-cap", type=positive,
                     help="Estimated input tokens the whole run may send to the provider; a call past it is skipped and counted")
    run.add_argument("--model", help="Explicit provider model, recorded with the results")
    run.add_argument("--max-input-tokens", type=positive, help="Per-review input token limit passed to every review")
    run.add_argument("--history-signals", action="store_true", help="Also run the churn and revert history signals (#157)")
    run.add_argument("--pre-existing-advisories", action="store_true",
                     help="Also run the pre-existing advisory lane (#75)")
    run.add_argument("--native-scan-evidence", action="store_true",
                     help="Give Regular reviews locally verified scanner rule IDs, as REVIEW_NATIVE_SCAN_EVIDENCE=1 "
                          "does (#186); off by default")
    run.add_argument("--repository", action="append", type=parse_repository, default=[],
                     help="NAME=PATH: the local Git repository a case's git source names ('self' is the suite's own)")
    run.add_argument("--cache-dir", type=Path, help="Reuse this answer cache deliberately (default: a fresh cache per run)")
    run.add_argument("--external", action="append", type=parse_repository, default=[], metavar="NAME=DIR",
                     help="Also score another reviewer's findings, one DIR/<case>.json per case")
    run.add_argument("--price", type=parse_price, help="INPUT:OUTPUT USD per million tokens, to report cost in money")
    run.add_argument("--out", type=Path, help="Write results.json and scorecard.md to this new or empty directory")
    check = sub.add_parser("validate", help="Check a suite against the schemas without running anything")
    check.add_argument("--suite", type=Path, default=Path("bench/development"))
    compare = sub.add_parser("compare", help="Compare a baseline and a candidate results.json on the same roster")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("candidate", type=Path)
    compare.add_argument("--allow-partial", action="store_true",
                         help="Compare an interrupted or incomplete run anyway; the output says partial")
    return p


def run_suite(args):
    suite = load_suite(args.suite)
    mode = args.mode or "stub"
    if mode == "stub" and suite.split == "holdout":
        raise BenchError("a holdout suite is scored only with --real: stub answers would mean its cases were seen")
    if mode == "real" and args.token_cap is None:
        raise BenchError("--real requires --token-cap: the most estimated input tokens this run may send")
    for name in args.cases:
        if name not in suite.cases:
            raise BenchError(f"no case {name!r} in {suite.directory}")
    repositories = dict(args.repository)
    hidden = {}
    if (own := self_repository(suite)) is not None:
        repositories.setdefault("self", own[0])
        # Checked in every mapped repository, by the commits fetched and not by where it lives on disk: a
        # clone, a worktree or the .git directory of the suite's repository carries the same history.
        # The answers are labels/ and stubs/: a suite at the root of its own repository hides only those.
        # So are those of every sibling suite, such as a holdout kept beside development.
        parent = suite.directory.parent
        suites = [own[1]] + ([] if own[1] == "." else sorted(
            (Path(own[1]).parent / sibling.name).as_posix() for sibling in parent.iterdir()
            if sibling != suite.directory and (sibling / "suite.json").is_file()))
        answers = [part if root == "." else f"{root}/{part}" for root in suites for part in ("labels", "stubs")]
        hidden = {name: answers for name in repositories}
    operator_state = state_dir().resolve()
    monthly = None
    if mode == "real":
        try:
            monthly = monthly_budget.installation_cap()
        except ValueError as err:
            raise BenchError(str(err)) from None
    try:
        provider = providers.provider() if mode == "real" else "cursor"
    except ValueError as err:
        raise BenchError(str(err)) from None
    allowance = Allowance(args.token_cap, operator_state, monthly, f"bench/{provider}")
    options = argparse.Namespace(mode=mode, model=args.model, max_input_tokens=args.max_input_tokens,
                                 history_signals=args.history_signals,
                                 pre_existing_advisories=args.pre_existing_advisories,
                                 native_scan_evidence=args.native_scan_evidence,
                                 repositories=repositories, hidden=hidden, secrets=secret_blobs(suite), cache_dir=args.cache_dir.resolve() if args.cache_dir else None)
    wanted = args.commands or list(COMMANDS)
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    names = [name for name, _ in args.external]
    if len(set(names)) != len(names):
        raise BenchError("each --external NAME may be given once")
    # Read before any replay: a malformed external file must not cost a real run's spend.
    external = [(name, external_runs(suite, name, directory, wanted, args.cases)) for name, directory in args.external]
    runs = []
    if args.cache_dir and mode == "stub":
        raise BenchError("--cache-dir is for --real runs: a stub run is free, and a reused cache would answer an "
                         "edited stub with its old answer")
    if args.cache_dir:
        # A reused cache answers only runs of the mode and provider that filled it: a stub answer must never
        # come back as a cache hit in a real run.
        owner, marker = f"{mode}:{provider}", args.cache_dir / "review-bench-mode"
        try:
            args.cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not marker.exists() and any(args.cache_dir.iterdir()):
                raise BenchError(f"{args.cache_dir} already holds answers no bench run marked: "
                                 "give --cache-dir a new or empty directory, never a review cache")
            if marker.exists() and marker.read_text().strip() != owner:
                raise BenchError(f"{args.cache_dir} holds answers of a {marker.read_text().strip()} run: "
                                 f"use another --cache-dir for a {owner} run")
            marker.write_text(owner + "\n")
        except OSError as err:
            raise BenchError(f"--cache-dir {args.cache_dir}: {err}") from None
    planned = [(ident, command) for ident in sorted(suite.cases) if not args.cases or ident in args.cases
               for command in COMMANDS if command in wanted and command in suite.cases[ident]["commands"]]
    interrupted = False
    with tempfile.TemporaryDirectory(prefix="review-bench-") as workdir:
        try:
            for ident, command in planned:
                try:
                    runs.append(run_case(suite.cases[ident], suite.labels[ident], suite.stubs.get(ident), command,
                                         options, workdir, allowance))
                except OSError as error:
                    # Its scratch directory could not even be made: this run fails, the others are kept.
                    record = dict(base_record(suite.cases[ident], command, options), outcome="failed",
                                  reason=f"could not prepare the replay: {error}"[:500])
                    runs.append(score(record, None, suite.labels[ident]))
        except KeyboardInterrupt:
            # The runs already made, and paid for, are kept; the results say the run was cut short.
            interrupted = True
    for name, rows in external:
        runs.extend(rows)
    return {"schema": RESULTS, "suite": {"path": str(suite.directory), **suite.roster()}, "mode": mode,
            "provider": provider, "model": args.model, "agent_version": buildinfo.version(),
            "rules": {"review": engine.VERSION, "rubric": engine.RUBRIC_ID[:16], "visual": visual.VERSION,
                      "security": security.VERSION},
            "options": {"commands": wanted, "cases": args.cases or None, "history_signals": args.history_signals,
                        "pre_existing_advisories": args.pre_existing_advisories,
                        "native_scan_evidence": args.native_scan_evidence, "token_cap": args.token_cap,
                        "monthly_allowance": monthly, "cache": "reused" if args.cache_dir else "fresh",
                        "max_input_tokens": args.max_input_tokens, "price": args.price,
                        # The settings a real review took from the operator, which change what it checks and sends.
                        # The withheld identifiers are said to be set, never written out.
                        "settings": ({name: ("(set)" if name == "REVIEW_WITHHELD_IDENTIFIERS" else os.environ[name])
                                      for name in PROVIDER_SETTINGS
                                      if name in os.environ and name not in ("REVIEW_LOGIN_DIR", "CURSOR_CONFIG_DIR")}
                                     if mode == "real" else {})},
            "estimated_input_tokens_sent": allowance.spent,
            "interrupted": interrupted, "planned_runs": len(planned),
            # A stub run's figures follow its canned answers: compare refuses runs with other ones.
            "stubs_digest": (hashlib.sha256(json.dumps(suite.stubs, sort_keys=True).encode()).hexdigest()
                             if mode == "stub" else None),
            "started": started, "finished": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "runs": runs, "scorecard": scorecard(runs, args.price)}


def flat(row, prefix=""):
    """A scorecard row with nested counts (outcomes, assertions, security agreement) as dotted keys."""
    values = {}
    for key, value in row.items():
        if isinstance(value, dict):
            values.update(flat(value, f"{prefix}{key}."))
        else:
            values[prefix + key] = value
    return values


def compare(baseline, candidate, allow_partial=False):
    """Metric changes per scorecard row, only between two runs of the same roster."""
    try:
        return compared(baseline, candidate, allow_partial)
    except (KeyError, TypeError, AttributeError) as err:
        raise BenchError(f"a results file is incomplete ({type(err).__name__}: {err})") from None


def partial(results):
    """Whether a run was cut short or made fewer replays than it planned."""
    made = sum(1 for run in results["runs"] if not run["command"].startswith("external:"))
    return bool(results.get("interrupted")) or made < results.get("planned_runs", made)


def compared(baseline, candidate, allow_partial=False):
    if baseline.get("schema") != RESULTS or candidate.get("schema") != RESULTS:
        raise BenchError(f"both files must be {RESULTS} results")
    cut = [partial(results) for results in (baseline, candidate)]
    if any(cut) and not allow_partial:
        raise BenchError("a results file is from an interrupted or incomplete run: rerun it, or pass --allow-partial "
                         "to compare it anyway")
    if baseline.get("stubs_digest") != candidate.get("stubs_digest"):
        raise BenchError("the two results answered from different stub answers: a stub run is compared only with "
                         "one that used the same stubs")
    if baseline["suite"]["digest"] != candidate["suite"]["digest"]:
        raise BenchError("the two results replayed different rosters (split, version, cases or labels): "
                         "rerun the baseline on the candidate's roster before comparing")
    replayed = [{(run["case"], run["command"]) for run in results["runs"]} for results in (baseline, candidate)]
    # A partial comparison, when asked for, takes a run that made only part of the other's selection.
    nested = allow_partial and (replayed[0] <= replayed[1] or replayed[1] <= replayed[0])
    if replayed[0] != replayed[1] and not nested:
        raise BenchError("the two results replayed different cases or commands: run both with the same --case "
                         "and --command selection before comparing")
    cards = [baseline["scorecard"], candidate["scorecard"]]
    if replayed[0] != replayed[1]:
        # Only the replays both made are compared, scored again: a smaller selection is not a change in quality.
        shared = replayed[0] & replayed[1]
        cards = [scorecard([run for run in results["runs"] if (run["case"], run["command"]) in shared],
                           tuple(results.get("options", {}).get("price") or ()) or None)
                 for results in (baseline, candidate)]
    rows = {}
    for name in sorted(set(cards[0]) | set(cards[1])):
        old, new = flat(cards[0].get(name, {})), flat(cards[1].get(name, {}))
        rows[name] = {key: {"baseline": old.get(key), "candidate": new.get(key)}
                      for key in sorted(set(old) | set(new)) if old.get(key) != new.get(key)}
    side = lambda results: {"mode": results["mode"], "agent_version": results["agent_version"],  # noqa: E731
                            "options": results.get("options")}
    return {"roster": baseline["suite"]["digest"], "partial": any(cut) or replayed[0] != replayed[1],
            "shared_runs": len(replayed[0] & replayed[1]), "baseline": side(baseline),
            "candidate": side(candidate), "changes": rows}


def write_out(directory, results):
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise BenchError(f"{directory} is not empty: choose a new directory for each run")
    (directory / "results.json").write_text(json.dumps(results, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    (directory / "scorecard.md").write_text(markdown(results), encoding="utf-8")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.action == "validate":
            suite = load_suite(args.suite)
            print(json.dumps({"valid": True, **suite.roster(), "stubs": sorted(suite.stubs)}, indent=1))
            return 0
        if args.action == "compare":
            print(json.dumps(compare(read(args.baseline), read(args.candidate), args.allow_partial), indent=1, sort_keys=True))
            return 0
        if args.out and args.out.exists() and (not args.out.is_dir() or any(args.out.iterdir())):
            raise BenchError(f"{args.out} is not an empty directory: choose a new directory for each run")
        results = run_suite(args)
        sys.stdout.write(markdown(results))
        if args.out:
            try:
                write_out(args.out, results)
            except (OSError, BenchError) as err:
                # The replay is done and may have been paid for: its results go to standard output instead.
                print(json.dumps(results, indent=1, sort_keys=True))
                raise BenchError(f"could not write {args.out} ({err}); the results are printed above") from None
        return 0
    except BenchError as err:
        print(f"review-bench: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
