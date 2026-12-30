"""Freeze the Martian roster: the benchmark's PRs with the revisions and metadata each review reads.

Writes manifest.json, golden.json, overlap.json and freeze.json into a prepared run directory.
manifest.json is all a review reads; golden.json links each case to its golden entry for the
export and the scorer. Reads the benchmark's golden comments and PR metadata only; no model call.
Also holds what the export and the scorer check a frozen run against, and the judges' folders.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import types
import uuid

from review_output import REVIEWERS, load_reviewer

# The benchmark revision every file of this rig was read from.
MARTIAN_COMMIT = "74de5aed39912665aa93dd4921141e5af1d6b4ca"
# What the benchmark publishes at that revision.
CASES, GOLDEN_COMMENTS = 50, 173
# The benchmark's own organizations hold copies of the benchmark PRs, not the originals.
BENCHMARK_ORGS = {"code-review-benchmark", "ai-code-review-evaluation"}
PULL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)/?")
NWO = re.compile(r"[\w.-]+/[\w.-]+")
SHA = re.compile(r"[0-9a-f]{40}")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The judges the benchmark publishes results for, by the model ID its gateway takes.
JUDGES = ("anthropic/claude-opus-4-5-20251101", "anthropic/claude-sonnet-4-5-20250929", "openai/gpt-5.2")
GOLDEN_COMMENTS_DIR = "offline/golden_comments"
# The benchmark's published data, which the export reads each case's golden entry from.
BENCHMARK_DATA = "offline/results/benchmark_data.json"
SCORE_PROFILES = "offline/analysis/score_profiles.py"
STEP_DEDUP = "offline/code_review_benchmark/step2_5_dedup_candidates.py"
STEP_JUDGE = "offline/code_review_benchmark/step3_judge_comments.py"
# The benchmark files a score depends on, hashed into the freeze.
SCORED_FILES = (GOLDEN_COMMENTS_DIR, BENCHMARK_DATA, SCORE_PROFILES, STEP_DEDUP, STEP_JUDGE)
FIELDS = ("pr_title", "original_url", "source_repo", "golden_comments", "golden_source_file", "az_comment")
# A run's files that the freeze holds a digest of and that the export and the scorer parse, each with
# the sentence it is refused by.
FROZEN_FILES = {"manifest.json": ("manifest_sha256", "the roster differs from the frozen manifest"),
                "golden.json": ("golden_sha256", "the golden links differ from the freeze"),
                "overlap.json": ("overlap_sha256", "the overlap check differs from the freeze")}
# The Claude Code model that judges a run's reviews on the operator's subscription, where none is named.
OWN_JUDGES = ("claude-sonnet-5-5",)


def digest(path):
    """SHA-256 of a file, or of a directory's files in order of their relative paths."""
    path = Path(path)
    if not path.is_dir():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    files = sorted(item for item in path.rglob("*") if item.is_file())
    return hashlib.sha256("\n".join(f"{item.relative_to(path)} {digest(item)}" for item in files).encode()).hexdigest()


def locate(entry):
    """The pull request a golden entry is keyed by, as (repository, number, source, original).

    That pull request is the benchmark's record of the case: the revisions its golden comments and
    its published reviews describe. It is an original pull request, or a copy in one of the
    benchmark's organizations. It is read as it stands: the original a copy was taken from may
    have been changed since, and is named in `original` when the entry does, for the overlap check.
    """
    match = PULL.fullmatch(entry.get("url") or "")
    if not match:
        raise ValueError(f"golden entry names no pull request: {entry.get('url')!r}")
    nwo = match[1].lower()
    origin = PULL.fullmatch(entry.get("original_url") or "")
    original = {"nwo": origin[1].lower(), "pr_number": int(origin[2])} if origin else None
    return nwo, int(match[2]), "benchmark-copy" if nwo.split("/")[0] in BENCHMARK_ORGS else "original-pr", original


def copies_of(published, url, record):
    """Every copy the benchmark made of a case for the tools it published, as their reviews name it:
    by repository and number, each with the tools whose reviews were made on it, in order of the date
    in the copy's name. A pull request in the record's own repository is not a copy of it."""
    copies = {}
    for review in published[url]["reviews"]:
        match = PULL.fullmatch(review.get("pr_url") or "")
        if match and match[1].lower() != record:
            copy = copies.setdefault(match[0], {"url": match[0], "nwo": match[1].lower(), "number": int(match[2]), "tools": []})
            copy["tools"].append(review["tool"])
    for copy in copies.values():
        copy["tools"] = sorted(set(copy["tools"]))
    return sorted(copies.values(), key=lambda copy: (copy["nwo"].split("/")[1].rsplit("__", 1)[-1] if "__" in copy["nwo"] else "",
                                                     copy["nwo"], copy["number"]))


def held(copies):
    """What GitHub holds now of each copy's base and head, in the order given, read in one request. A
    copy GitHub no longer holds is None: the benchmark made it and its reviews name it, but nothing can
    say which revisions they were made on. Any other failure stops, as one does for a record."""
    if not copies:
        return []
    fields = []
    for i, copy in enumerate(copies):
        owner, _, name = copy["nwo"].partition("/")
        fields.append(f'c{i}: repository(owner: "{owner}", name: "{name}") {{ pullRequest(number: {copy["number"]}) '
                      f'{{ baseRefOid headRefOid }} }}')
    # github.com by name, as `pull` asks it, wherever GH_HOST points.
    result = subprocess.run(["gh", "api", "--hostname", "github.com", "graphql", "-f", "query={" + " ".join(fields) + "}"],
                            capture_output=True, text=True, encoding="utf-8", timeout=120)
    try:
        answer = json.loads(result.stdout)
    except ValueError:
        raise SystemExit(f"GitHub did not answer for the benchmark's copies of a case: {result.stderr.strip()[:200]}") from None
    # `gh` exits 1 where the answer holds any error, and prints the answer all the same.
    errors = [(tuple(error.get("path") or []), error) for error in answer.get("errors") or []]
    names = {f"c{i}" for i in range(len(copies))}
    # A copy's repository or its pull request is gone: both are under the copy's own name in the answer.
    gone = {paths[0] for paths, error in errors if paths and paths[0] in names and error.get("type") == "NOT_FOUND"}
    others = [error for paths, error in errors if not (paths and paths[0] in gone)]
    if others:
        raise SystemExit(f"GitHub did not return the benchmark's copies of a case: {str(others[0].get('message', ''))[:200]}")
    found = []
    for i, copy in enumerate(copies):
        pull = ((answer.get("data") or {}).get(f"c{i}") or {}).get("pullRequest") or {}
        # Gone by its error, or by GitHub holding nothing under its name.
        if f"c{i}" in gone or not pull:
            found.append(None)
            continue
        base, head = pull.get("baseRefOid"), pull.get("headRefOid")
        if not (SHA.fullmatch(base or "") and SHA.fullmatch(head or "")):
            raise SystemExit(f"the copy {copy['nwo']}#{copy['number']} does not name full base and head commits")
        found.append({"base": base, "head": head})
    return found


def golden_cases(martian):
    """Every golden entry in the benchmark's file and list order."""
    cases = []
    folder = martian / "offline/golden_comments"
    for path in sorted(folder.glob("*.json")):
        for entry in json.loads(path.read_bytes()):
            nwo, number, source, original = locate(entry)
            cases.append({"nwo": nwo, "pr_number": number, "revision_source": source, "original": original,
                          "golden_url": entry["url"],
                          "source_file": path.name, "az_comment": entry.get("az_comment"), "title": entry.get("pr_title") or ""})
    return cases


def pull(nwo, number):
    """The base and head revisions and the metadata of one PR, as GitHub reports them now."""
    # github.com by name, where each review fetches from: with GH_HOST set to an Enterprise instance,
    # `gh api` would ask it, and read a same-named repository's pull request there.
    result = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{nwo}/pulls/{number}"], capture_output=True,
                            text=True, encoding="utf-8", timeout=60)
    if result.returncode:
        raise SystemExit(f"GitHub did not return {nwo}#{number}: {result.stderr.strip()[:200]}")
    data = json.loads(result.stdout)
    base, head = data["base"]["sha"], data["head"]["sha"]
    if not (SHA.fullmatch(base) and SHA.fullmatch(head)):
        raise SystemExit(f"{nwo}#{number} does not name full base and head commits")
    return {"base": base, "head": head, "title": data.get("title") or "", "body": data.get("body") or ""}


def roster_name(path):
    """A roster's file name, with its run directory in front when every run calls its roster manifest.json."""
    path = Path(path)
    return f"{path.parent.name}/{path.name}" if path.name == "manifest.json" else path.name


def _row_pr_id(row):
    """Extract normalized `(repository, pr_number)` from a development roster row, or None if unusable."""
    raw_repo = row.get("nwo")
    if raw_repo is None or raw_repo == "":
        raw_repo = row.get("repo")
    if not isinstance(raw_repo, str):
        return None
    repository = raw_repo.strip().lower().removeprefix("https://github.com/").rstrip("/").removesuffix(".git")
    if not NWO.fullmatch(repository):
        return None
    number = row.get("pr_number")
    if number is None:
        number = row.get("number")
    if type(number) is int:
        return (repository, number) if number >= 1 else None
    if isinstance(number, str) and number.isascii() and number.isdigit():
        parsed = int(number)
        return (repository, parsed) if parsed >= 1 else None
    return None


def _row_head(row):
    """Extract a normalized full hex head commit SHA (40-hex SHA-1 or 64-hex SHA-256) from a roster row, or None."""
    head = row.get("head")
    if isinstance(head, str) and COMMIT_SHA.fullmatch(head.lower()):
        return head.lower()
    return None


def parse_roster_cases(data, path):
    """Parse a development roster from raw bytes: a non-empty list, or an object holding one under
    `cases`, where every row names a repository and PR number or a full hex head commit."""
    value = json.loads(data)
    if not isinstance(value, (list, dict)) or (isinstance(value, dict) and not isinstance(value.get("cases"), list)):
        raise SystemExit(f"{path} holds neither a list of cases nor a `cases` list")
    rows = value if isinstance(value, list) else value["cases"]
    if not rows:
        raise SystemExit(f"{path} holds no cases")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SystemExit(f"{path} holds a case that is not an object")
        if _row_pr_id(row) is None and _row_head(row) is None:
            raise SystemExit(
                f"{path} case {index} names neither a repository and PR number (`nwo`/`repo` + `pr_number`/`number`) "
                f"nor a full hex `head` commit"
            )
    return rows


def roster_snapshot(path):
    """Read a development roster once and return `(rows, sha256)` parsed and hashed from the same bytes."""
    data = Path(path).read_bytes()
    return parse_roster_cases(data, path), hashlib.sha256(data).hexdigest()


def roster_cases(path):
    """The cases of a development roster: a list, or an object holding one under `cases`."""
    rows, _ = roster_snapshot(path)
    return rows


def overlap(case, row):
    """How a roster row names the same PR, or None when it names another.

    A case is its record's pull request, and the original pull request its record was copied from.
    Two pull requests are not the same PR for being opened against one base commit: under another
    repository and number, only a shared head counts.
    """
    pr_id = _row_pr_id(row)
    named = [(case["nwo"], case["pr_number"])] + ([(case["original"]["nwo"], case["original"]["pr_number"])] if case["original"] else [])
    if pr_id is not None and pr_id in named:
        return "repository and PR number"
    head = _row_head(row)
    if head is not None and head == case["head"]:
        return "commit"
    return None


def snapshot_directory(path):
    """Read all regular files under `path` once in sorted relative-path order and return
    `(sha256_digest, [(rel_path, raw_bytes), ...])`, or `(None, [])` when absent or not a directory."""
    path = Path(path)
    if not path.is_dir():
        return None, []
    entries, rows = [], []
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        raw = item.read_bytes()
        rel = item.relative_to(path)
        entries.append((rel, raw))
        rows.append(f"{rel} {hashlib.sha256(raw).hexdigest()}")
    return hashlib.sha256("\n".join(rows).encode()).hexdigest(), entries


def frozen_benchmark_bytes(martian, rel, freeze):
    """Read one benchmark file under `martian` once, verify its SHA-256 against
    `freeze['benchmark_sha256']`, and return those exact bytes so callers never re-read from disk."""
    benchmark_sha = freeze.get("benchmark_sha256") if isinstance(freeze, dict) else None
    expected = benchmark_sha.get(rel) if isinstance(benchmark_sha, dict) else None
    if not isinstance(expected, str) or not expected:
        raise ValueError(f"the benchmark file {rel} differs from the freeze")
    path = Path(martian) / rel
    try:
        if not path.is_file():
            raise ValueError(f"the benchmark file {rel} differs from the freeze")
        raw = path.read_bytes()
    except OSError:
        raise ValueError(f"the benchmark file {rel} differs from the freeze") from None
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"the benchmark file {rel} differs from the freeze")
    return raw


def frozen_benchmark_directory(martian, rel, freeze):
    """Read one benchmark directory under `martian` once, verify its digest against
    `freeze['benchmark_sha256']`, and return the verified `[(rel_path, raw_bytes), ...]` entries."""
    benchmark_sha = freeze.get("benchmark_sha256") if isinstance(freeze, dict) else None
    expected = benchmark_sha.get(rel) if isinstance(benchmark_sha, dict) else None
    if not isinstance(expected, str) or not expected:
        raise ValueError(f"the benchmark file {rel} differs from the freeze")
    try:
        actual, entries = snapshot_directory(Path(martian) / rel)
    except OSError:
        raise ValueError(f"the benchmark file {rel} differs from the freeze") from None
    if actual != expected:
        raise ValueError(f"the benchmark file {rel} differs from the freeze")
    return entries


def parse_golden_categories(entries, benchmark_data=None):
    """Build `{comment: category}` from verified `(rel_path, raw_bytes)` golden-comment entries,
    falling back to verified `benchmark_data` when `golden_comments` yields none."""
    lookup = {}
    for rel, raw in entries:
        if rel.parent == Path(".") and rel.suffix == ".json":
            data = json.loads(raw)
            for entry in data if isinstance(data, list) else []:
                if not isinstance(entry, dict):
                    continue
                for gc in entry.get("comments") or []:
                    if isinstance(gc, dict):
                        comment = gc.get("comment", "")
                        category = gc.get("category", "")
                        if comment and category:
                            lookup[comment] = category
    if not lookup and isinstance(benchmark_data, dict):
        for entry in benchmark_data.values():
            if not isinstance(entry, dict):
                continue
            for gc in entry.get("golden_comments") or []:
                if isinstance(gc, dict):
                    comment = gc.get("comment", "")
                    category = gc.get("category", "")
                    if comment and category:
                        lookup[comment] = category
    return lookup


def load_verified_module(module_name, source_path, source_bytes):
    """Execute already-verified Python `source_bytes` into a fresh module without re-reading disk."""
    module = types.ModuleType(module_name)
    module.__file__ = str(source_path)
    exec(compile(source_bytes, str(source_path), "exec"), module.__dict__)
    return module


def frozen_json(run, martian, name, freeze=None):
    """A file the freeze holds a digest of, parsed from the bytes that were checked against it: the
    manifest, the golden links, the overlap check or the benchmark's published data. When `freeze`
    is supplied, digests are verified against that already-loaded snapshot rather than re-reading
    `freeze.json`, so swapping `freeze.json` together with an input file cannot mix two freezes."""
    if freeze is None:
        freeze = json.loads((Path(run) / "freeze.json").read_text())
    if name == BENCHMARK_DATA:
        benchmark_sha = freeze.get("benchmark_sha256") if isinstance(freeze, dict) else None
        path, expected, refused = (Path(martian) / name,
                                   benchmark_sha.get(name) if isinstance(benchmark_sha, dict) else None,
                                   f"the benchmark file {name} differs from the freeze")
    else:
        key, refused = FROZEN_FILES[name]
        path, expected = Path(run) / name, freeze.get(key) if isinstance(freeze, dict) else None
    try:
        data = path.read_bytes()
    except OSError:
        raise ValueError(f"{name} cannot be read, where the freeze holds its digest") from None
    if not isinstance(expected, str) or not expected or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(refused)
    return json.loads(data)


def published_evaluations_file(judge_name):
    """Relative path under the pinned Martian checkout to a judge's published evaluations."""
    return f"offline/results/{judge_name}/evaluations.json"


def check_freeze(run, martian, manifest_bytes=None, freeze=None):
    """Refuse to review, score, or export against a benchmark, a roster or an overlap check other
    than the frozen one. When `manifest_bytes` or `freeze` is supplied, it is verified directly so
    the caller reads each file only once."""
    if freeze is None:
        freeze = json.loads((run / "freeze.json").read_text())
    manifest_sha = (hashlib.sha256(manifest_bytes).hexdigest()
                    if manifest_bytes is not None else digest(run / "manifest.json"))
    if manifest_sha != freeze["manifest_sha256"]:
        raise ValueError("the roster differs from the frozen manifest")
    if digest(run / "golden.json") != freeze["golden_sha256"]:
        raise ValueError("the golden links differ from the freeze")
    # One made for another run of the roster, as another run's copied in, would leave cases out of the
    # overlap-free score that the frozen roster overlaps, so it is refused as an unfrozen roster is.
    try:
        found = digest(run / "overlap.json")
    except OSError:
        found = None
    if found != freeze.get("overlap_sha256"):
        raise ValueError("the overlap check differs from the freeze")
    benchmark_sha = freeze["benchmark_sha256"]
    if not isinstance(benchmark_sha, dict):
        raise ValueError("the freeze holds no benchmark digests")
    for name, expected in benchmark_sha.items():
        path = martian / name
        try:
            actual = digest(path)
        except FileNotFoundError:
            actual = None
        if actual != expected:
            raise ValueError(f"the benchmark file {name} differs from the freeze")
    return freeze


REPORTS = "results.lock"
FREEZE_LOCK = "freeze.lock"
REPORT_GEN_RE = re.compile(r"^Report generation: `([0-9a-f]{64})`$", re.M)


RESERVED_JUDGE_NAMES = frozenset({".", "..", "benchmark_data.json"})


def valid_judge_id(model):
    """Whether `model` is a plain model ID whose normalized results folder is a safe, non-hidden
    directory name (never `.`, `..`, dot-prefixed, or reserved export filenames like `benchmark_data.json`)."""
    if not isinstance(model, str) or not re.fullmatch(r"[\w.\-\[\]/]+", model):
        return False
    name = model.replace("/", "_")
    return bool(name) and name.lower() not in RESERVED_JUDGE_NAMES and not name.startswith(".")


def judge_names(models):
    """Each judge's folder under the scoring results, named for its model ID. Reserved or hidden
    folder names (`.`, `..`, dot-prefixed) and non-plain model IDs are refused, and two IDs that
    differ only in a slash and an underscore would share a folder, so that is refused too."""
    bad = [model for model in models if not valid_judge_id(model)]
    if bad:
        raise SystemExit(f"invalid judge model ID (cannot name a hidden or reserved directory): {', '.join(map(repr, bad))}")
    names = [model.replace("/", "_") for model in models]
    folded = [name.casefold() for name in names]
    shared = {key for key in folded if folded.count(key) > 1}
    if shared:
        clash = " and ".join(model for model, key in zip(models, folded) if key in shared)
        raise SystemExit(f"judges share a results folder, so would share saved judgments: {clash}")
    return names


@contextlib.contextmanager
def publishing(run):
    """Hold the run's publication lock exclusively while a command publishes export or report files.
    Commands writing exports or scoring different judges share this lock so neither two exporters
    nor two report writers nor an exporter and a scorer interleave file replacements."""
    with (Path(run) / REPORTS).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def shared_publishing(run):
    """Hold the run's publication lock shared while a reader verifies or reads export and report
    files together. Always acquired after a judge's `scoring.lock` when both are held."""
    with (Path(run) / REPORTS).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        yield


@contextlib.contextmanager
def freezing(run):
    """Hold the run's freeze lock exclusively (non-blocking) so two concurrent `roster.py`
    invocations against the same prepared directory cannot both pass the existence check and
    overwrite one another."""
    with (Path(run) / FREEZE_LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                f"another command is already freezing {run}; wait for it to end or prepare another run directory."
            ) from None
        yield


def publish(path, text):
    """Write a file whole, as a process-private temporary file renamed over the last: a reader gets
    the one that stood or this one, never a file half written, and a failed write leaves no temp file."""
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.{os.getpid()}.", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def report_generation(record, md_text):
    """Deterministic SHA-256 generation ID shared by a report's JSON and Markdown pair."""
    payload = json.dumps(record, sort_keys=True) + "\n" + md_text
    return hashlib.sha256(payload.encode()).hexdigest()


def _ensure_symlink(path, target):
    """Ensure `path` is a symlink pointing to `target`, replacing atomically only when needed."""
    path = Path(path)
    if path.is_symlink() and os.readlink(path) == target:
        return
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        os.symlink(target, tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _is_canonical_pair(directory, stem):
    json_path, md_path = directory / f"{stem}.json", directory / f"{stem}.md"
    return (json_path.is_symlink() and os.readlink(json_path) == f".{stem}.current/{stem}.json"
            and md_path.is_symlink() and os.readlink(md_path) == f".{stem}.current/{stem}.md")


def _migrate_legacy_pair(directory, stem):
    """Convert existing non-canonical legacy report files into canonical symlinks pointing through
    `.<stem>.current` WITHOUT exposing any newer generation before both symlinks are in place.

    Any existing `<stem>.json` / `<stem>.md` bytes are snapshotted into a temporary migration
    generation first, `.<stem>.current` is pointed at that snapshot, and only then are the public
    paths converted to symlinks. If interrupted between converting JSON and converting Markdown,
    both public paths still resolve to the exact same old legacy generation."""
    directory = Path(directory)
    if _is_canonical_pair(directory, stem):
        return False
    json_path, md_path = directory / f"{stem}.json", directory / f"{stem}.md"
    json_exists = json_path.exists()
    md_exists = md_path.exists()
    if not (json_exists or md_exists):
        return False
    gens = directory / f".{stem}.generations"
    gens.mkdir(parents=True, exist_ok=True)
    legacy_stage = Path(tempfile.mkdtemp(prefix="legacy-", dir=gens))
    switched = False
    try:
        if json_exists:
            (legacy_stage / f"{stem}.json").write_bytes(json_path.read_bytes())
        if md_exists:
            (legacy_stage / f"{stem}.md").write_bytes(md_path.read_bytes())
        _ensure_symlink(directory / f".{stem}.current", f".{stem}.generations/{legacy_stage.name}")
        switched = True
        _ensure_symlink(json_path, f".{stem}.current/{stem}.json")
        _ensure_symlink(md_path, f".{stem}.current/{stem}.md")
    except BaseException:
        if not switched:
            shutil.rmtree(legacy_stage, ignore_errors=True)
        raise
    return True


def publish_pair(directory, stem, json_text, md_text, generation):
    """Publish a JSON + Markdown report pair atomically through a single generation symlink switch.
    Legacy regular files are first migrated in place to canonical symlinks pointing at a snapshot of
    the old pair, so an interruption between converting JSON and Markdown never mixes generations.
    On first publication, both public symlinks are installed before `.<stem>.current` is created so
    an interruption between them leaves neither file readable; then `.<stem>.current` is flipped in
    one atomic `os.replace`, exposing or switching both files simultaneously."""
    directory = Path(directory)
    _migrate_legacy_pair(directory, stem)
    gens = directory / f".{stem}.generations"
    gens.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f"{generation[:16]}-", dir=gens))
    current = directory / f".{stem}.current"
    tmp_link = None
    switched = False
    try:
        (stage / f"{stem}.json").write_text(json_text, encoding="utf-8")
        (stage / f"{stem}.md").write_text(md_text, encoding="utf-8")
        if not _is_canonical_pair(directory, stem) and current.is_symlink():
            current.unlink()
        _ensure_symlink(directory / f"{stem}.json", f".{stem}.current/{stem}.json")
        _ensure_symlink(directory / f"{stem}.md", f".{stem}.current/{stem}.md")
        tmp_link = directory / f".{stem}.current.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        os.symlink(f".{stem}.generations/{stage.name}", tmp_link)
        os.replace(tmp_link, current)
        tmp_link = None
        switched = True
    except BaseException:
        if tmp_link is not None:
            tmp_link.unlink(missing_ok=True)
        if not switched:
            shutil.rmtree(stage, ignore_errors=True)
        raise
    for old in gens.iterdir():
        if old.name != stage.name:
            shutil.rmtree(old, ignore_errors=True)


def link_report_pair(directory, stem, target_current):
    """Point `directory`'s `<stem>.{json,md}` symlinks through `.<stem>.current` -> `target_current`,
    so updates to `target_current` switch the linked pair atomically too. Legacy regular files are
    migrated to canonical symlinks pointing at a snapshot of the old pair before switching
    `.<stem>.current` to `target_current`. On first link, both public symlinks are installed before
    `.<stem>.current` is created so switching `.<stem>.current` exposes both files together."""
    directory = Path(directory)
    _migrate_legacy_pair(directory, stem)
    current = directory / f".{stem}.current"
    if not _is_canonical_pair(directory, stem) and current.is_symlink():
        current.unlink()
    _ensure_symlink(directory / f"{stem}.json", f".{stem}.current/{stem}.json")
    _ensure_symlink(directory / f"{stem}.md", f".{stem}.current/{stem}.md")
    _ensure_symlink(current, target_current)
    gens = directory / f".{stem}.generations"
    if gens.exists() and not str(target_current).startswith(f".{stem}.generations/"):
        shutil.rmtree(gens, ignore_errors=True)


def _is_canonical_export_pair(run):
    export_path = run / "export.json"
    data_path = run / "scoring/results/benchmark_data.json"
    return (
        export_path.is_symlink() and os.readlink(export_path) == ".export.current/export.json"
        and data_path.is_symlink() and os.readlink(data_path) == "../../.export.current/benchmark_data.json"
    )


def _migrate_legacy_export_pair(run):
    """Migrate an existing non-canonical export pair (`export.json` and
    `scoring/results/benchmark_data.json`) to canonical symlinks pointing at a snapshot of the old
    pair before switching to a new generation, so an interruption never leaves a torn export."""
    if _is_canonical_export_pair(run):
        return False
    export_path = run / "export.json"
    data_path = run / "scoring/results/benchmark_data.json"
    export_exists = export_path.exists()
    data_exists = data_path.exists()
    if not (export_exists or data_exists):
        return False
    gens = run / ".export.generations"
    gens.mkdir(parents=True, exist_ok=True)
    data_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_stage = Path(tempfile.mkdtemp(prefix="legacy-", dir=gens))
    switched = False
    try:
        if export_exists:
            (legacy_stage / "export.json").write_bytes(export_path.read_bytes())
        if data_exists:
            (legacy_stage / "benchmark_data.json").write_bytes(data_path.read_bytes())
        _ensure_symlink(run / ".export.current", f".export.generations/{legacy_stage.name}")
        switched = True
        _ensure_symlink(export_path, ".export.current/export.json")
        _ensure_symlink(data_path, "../../.export.current/benchmark_data.json")
    except BaseException:
        if not switched:
            shutil.rmtree(legacy_stage, ignore_errors=True)
        raise
    return True


def publish_export_pair(run, summary_text, data_text, generation):
    """Publish `export.json` and `scoring/results/benchmark_data.json` atomically through a single
    `.export.current` generation symlink switch.

    Legacy regular files are first migrated in place to canonical symlinks pointing at a snapshot
    of the old pair; on first export, both public symlinks are installed before `.export.current`
    is created so interruption leaves neither file readable rather than a partial export; then
    `.export.current` is flipped in one atomic `os.replace`, exposing or switching both files
    simultaneously while any earlier failure preserves the previous pair intact."""
    run = Path(run)
    export_path = run / "export.json"
    data_path = run / "scoring/results/benchmark_data.json"
    data_path.parent.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_export_pair(run)
    gens = run / ".export.generations"
    gens.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f"{generation[:16]}-", dir=gens))
    current = run / ".export.current"
    tmp_link = None
    switched = False
    try:
        (stage / "benchmark_data.json").write_text(data_text, encoding="utf-8")
        (stage / "export.json").write_text(summary_text, encoding="utf-8")
        if not _is_canonical_export_pair(run) and current.is_symlink():
            current.unlink()
        _ensure_symlink(export_path, ".export.current/export.json")
        _ensure_symlink(data_path, "../../.export.current/benchmark_data.json")
        tmp_link = run / f".export.current.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        os.symlink(f".export.generations/{stage.name}", tmp_link)
        os.replace(tmp_link, current)
        tmp_link = None
        switched = True
    except BaseException:
        if tmp_link is not None:
            tmp_link.unlink(missing_ok=True)
        if not switched:
            shutil.rmtree(stage, ignore_errors=True)
        raise
    for old in gens.iterdir():
        if old.name != stage.name:
            shutil.rmtree(old, ignore_errors=True)


def read_report_pair(json_path, md_path, *, retries=5):
    """Read and verify a report JSON + Markdown pair from a single generation.

    When both files are canonical symlinks through `.<stem>.current`, the `.current` symlink is
    resolved once and both files are read from that single generation directory; if a concurrent
    `publish_pair` switches `.current` and prunes the old generation between lookup and read, or
    switches during a non-symlink transition, the read retries up to `retries` times before failing.
    Returns `(record, md_text, generation)` (`generation` is None for legacy pairs without one)."""
    json_path, md_path = Path(json_path), Path(md_path)
    stem, directory = json_path.stem, json_path.parent
    want_json_link = f".{stem}.current/{json_path.name}"
    want_md_link = f".{stem}.current/{md_path.name}"
    last_error = None
    for attempt in range(max(1, retries)):
        try:
            json_link = os.readlink(json_path) if json_path.is_symlink() else None
            md_link = os.readlink(md_path) if md_path.is_symlink() else None
            if json_link == want_json_link and md_link == want_md_link:
                gen_dir = (directory / f".{stem}.current").resolve(strict=True)
                j_text = (gen_dir / json_path.name).read_text(encoding="utf-8")
                md_file = gen_dir / md_path.name
                md_exists = md_file.exists()
                m_text = md_file.read_text(encoding="utf-8") if md_exists else None
            else:
                j_text = json_path.read_text(encoding="utf-8")
                md_exists = md_path.exists()
                m_text = md_path.read_text(encoding="utf-8") if md_exists else None
        except FileNotFoundError as error:
            last_error = error
            if attempt + 1 < retries and (json_path.exists() or json_path.is_symlink()):
                continue
            raise
        record = json.loads(j_text)
        json_gen = record.get("report_generation")
        md_gen = None
        if md_exists:
            matches = REPORT_GEN_RE.findall(m_text)
            if len(matches) > 1:
                raise ValueError(f"{md_path.name} records multiple report generations")
            if len(matches) == 1:
                md_gen = matches[0]
        if json_gen is None and md_gen is None:
            return record, m_text, None
        if md_exists and json_gen == md_gen:
            return record, m_text, json_gen
        last_error = ValueError(f"{json_path.name} ({json_gen}) and {md_path.name} ({md_gen}) do not match one report generation")
        if attempt + 1 < retries:
            continue
        raise last_error
    raise last_error


def verify_report_pair(json_path, md_path, record=None, *, retries=5):
    """Verify that a report JSON + Markdown pair share one generation when either records one.
    Legacy pairs written before `report_generation` existed pass when neither records one; if either
    records a generation, both files must exist and match exactly. When `record` is omitted, both
    files are loaded together via `read_report_pair` so concurrent switches never tear the pair."""
    json_path, md_path = Path(json_path), Path(md_path)
    if record is None:
        _, _, generation = read_report_pair(json_path, md_path, retries=retries)
        return generation
    json_gen = record.get("report_generation")
    md_gen = None
    if md_path.exists():
        matches = REPORT_GEN_RE.findall(md_path.read_text(encoding="utf-8"))
        if len(matches) > 1:
            raise ValueError(f"{md_path.name} records multiple report generations")
        if len(matches) == 1:
            md_gen = matches[0]
    if json_gen is None and md_gen is None:
        return None
    if not md_path.exists() or json_gen != md_gen:
        raise ValueError(f"{json_path.name} ({json_gen}) and {md_path.name} ({md_gen}) do not match one report generation")
    return json_gen


_GIT_ENV_STRIP = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_REPLACE_REF_BASE",
    "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
)


def _valid_positive_int(value):
    return type(value) is int and value >= 1


def verify_receipt_prompt_limit(key, receipt, tier, frozen_limit):
    """Validate a receipt's prompt-limit provenance against the run's frozen `max_input_tokens`.

    Returns the receipt's effective base prompt limit (`int` or `None`) so callers exporting a run
    frozen without an explicit limit can also reject mixed or partial base limits across receipts.
    """
    if frozen_limit is not None and not _valid_positive_int(frozen_limit):
        raise ValueError(f"freeze records invalid max_input_tokens {frozen_limit!r}")
    benchmark = receipt["benchmark"]
    has_bench_limit = "prompt_limit" in benchmark
    bench_limit = benchmark["prompt_limit"] if has_bench_limit else None
    if has_bench_limit and bench_limit is not None and not _valid_positive_int(bench_limit):
        raise ValueError(f"review for {key} records invalid benchmark.prompt_limit {bench_limit!r}")
    if has_bench_limit and bench_limit != frozen_limit:
        raise ValueError(
            f"review for {key} ran within prompt limit {bench_limit!r}, not the frozen limit {frozen_limit!r}"
        )
    base_limit = receipt.get("base_input_tokens")
    if base_limit is not None and not _valid_positive_int(base_limit):
        raise ValueError(f"review for {key} records invalid base_input_tokens {base_limit!r}")
    if base_limit is None and tier == "regular":
        found = []
        for field in ("max_input_tokens", "prompt_limit"):
            value = receipt.get(field)
            if value is not None:
                if not _valid_positive_int(value):
                    raise ValueError(f"review for {key} records invalid {field} {value!r}")
                found.append((field, value))
        if len(found) == 2 and found[0][1] != found[1][1]:
            raise ValueError(
                f"review for {key} records conflicting {found[0][0]} {found[0][1]} and {found[1][0]} {found[1][1]}"
            )
        if found:
            base_limit = found[0][1]
    if frozen_limit is not None:
        if base_limit is not None and base_limit != frozen_limit:
            raise ValueError(
                f"review for {key} was configured with base prompt limit {base_limit}, not the frozen limit {frozen_limit}"
            )
        if not has_bench_limit and base_limit is None:
            raise ValueError(
                f"review for {key} records no prompt-limit provenance to verify against the frozen limit {frozen_limit}"
            )
    return base_limit


def _git_blob_oid(raw):
    """Git SHA-1 blob object ID for `raw` bytes."""
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def _check_no_symlink_components(base_resolved, rel, *, require_exists=True):
    """Refuse any symlink component along `rel` under `base_resolved`."""
    cur = base_resolved
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            raise SystemExit(f"the benchmark checkout path {rel} uses a symlink ({cur.relative_to(base_resolved)})")
        if not cur.exists():
            if require_exists:
                raise SystemExit(f"the benchmark checkout is missing {rel}")
            return cur
    return cur


def _martian_git(martian, *args):
    """Run Git against the pinned Martian checkout with replace objects disabled and raw byte output."""
    git_env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(martian), *args],
            env=git_env, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"could not inspect the Martian benchmark Git checkout at {martian}: {error}") from None
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise SystemExit(f"the Martian benchmark checkout at {martian} is not a valid Git checkout of {MARTIAN_COMMIT}: {detail}")
    return result.stdout


def verify_martian_tree(martian, judge_folders):
    """Verify that `martian` is a Git checkout of `MARTIAN_COMMIT` and that every frozen benchmark
    file and directory matches the pinned Git tree byte-for-byte on a single read.

    Returns `(golden_files, published_bytes, benchmark_sha256)` computed directly from those
    verified working-tree bytes so neither pre-freeze edits nor post-check swaps can be frozen
    under `MARTIAN_COMMIT`.
    """
    martian = Path(martian)
    resolved = martian.resolve()
    toplevel = _martian_git(martian, "rev-parse", "--show-toplevel").rstrip(b"\r\n")
    if Path(os.fsdecode(toplevel)).resolve() != resolved:
        raise SystemExit(f"the Martian benchmark directory {martian} is not its own Git checkout root")
    head = _martian_git(martian, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii", errors="replace").strip()
    if head != MARTIAN_COMMIT:
        raise SystemExit(f"the Martian benchmark checkout at {martian} is at {head}, not the pinned commit {MARTIAN_COMMIT}")
    eval_paths = [published_evaluations_file(j) for j in judge_folders]
    all_names = (*SCORED_FILES, *eval_paths)
    raw_tree = _martian_git(martian, "ls-tree", "-rz", MARTIAN_COMMIT, "--", *all_names)
    tree_blobs = {}
    for entry in raw_tree.split(b"\0"):
        if not entry:
            continue
        if b"\t" not in entry:
            raise SystemExit(f"unexpected Git tree entry in {martian} for {MARTIAN_COMMIT}")
        info, rel_bytes = entry.split(b"\t", 1)
        parts = info.split()
        if len(parts) != 3:
            raise SystemExit(f"unexpected Git tree metadata in {martian} for {MARTIAN_COMMIT}")
        mode, kind, oid = parts
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise SystemExit(
                f"unsupported benchmark tree entry for {rel_bytes.decode('utf-8', errors='replace')}: "
                f"{mode.decode('ascii', errors='replace')} {kind.decode('ascii', errors='replace')}"
            )
        tree_blobs[rel_bytes.decode("utf-8")] = oid.decode("ascii")

    # 1. Verify `offline/golden_comments` directory against the pinned Git tree in a single read.
    golden_prefix = GOLDEN_COMMENTS_DIR + "/"
    expected_golden = {rel: oid for rel, oid in tree_blobs.items() if rel.startswith(golden_prefix)}
    if not expected_golden:
        raise SystemExit(f"the pinned Martian commit {MARTIAN_COMMIT} holds no files under {GOLDEN_COMMENTS_DIR}")
    golden_dir = _check_no_symlink_components(resolved, GOLDEN_COMMENTS_DIR, require_exists=True)
    if not golden_dir.is_dir():
        raise SystemExit(f"the benchmark path {GOLDEN_COMMENTS_DIR} is not a directory")
    golden_files = []
    actual_golden = {}
    for item in sorted(golden_dir.rglob("*")):
        if item.is_symlink():
            raise SystemExit(f"the benchmark checkout under {GOLDEN_COMMENTS_DIR} contains symlink {item.relative_to(golden_dir)}")
        if item.is_dir():
            continue
        if not item.is_file():
            raise SystemExit(f"the benchmark checkout under {GOLDEN_COMMENTS_DIR} contains non-regular file {item.relative_to(golden_dir)}")
        raw = item.read_bytes()
        rel_posix = item.relative_to(resolved).as_posix()
        actual_golden[rel_posix] = _git_blob_oid(raw)
        golden_files.append((item.relative_to(golden_dir), raw))
    if actual_golden != expected_golden:
        raise SystemExit(f"the benchmark directory {GOLDEN_COMMENTS_DIR} differs from pinned commit {MARTIAN_COMMIT}")
    golden_dir_sha = hashlib.sha256(
        "\n".join(f"{rel.as_posix()} {hashlib.sha256(raw).hexdigest()}" for rel, raw in golden_files).encode()
    ).hexdigest()
    benchmark_sha256 = {GOLDEN_COMMENTS_DIR: golden_dir_sha}

    # 2. Verify every required single file in SCORED_FILES against the pinned Git tree in a single read.
    published_bytes = None
    for name in SCORED_FILES:
        if name == GOLDEN_COMMENTS_DIR:
            continue
        expected_oid = tree_blobs.get(name)
        if expected_oid is None:
            raise SystemExit(f"the pinned Martian commit {MARTIAN_COMMIT} is missing {name}")
        path = _check_no_symlink_components(resolved, name, require_exists=True)
        if not path.is_file():
            raise SystemExit(f"the benchmark path {name} is not a regular file")
        raw = path.read_bytes()
        if _git_blob_oid(raw) != expected_oid:
            raise SystemExit(f"the benchmark file {name} differs from pinned commit {MARTIAN_COMMIT}")
        benchmark_sha256[name] = hashlib.sha256(raw).hexdigest()
        if name == BENCHMARK_DATA:
            published_bytes = raw

    # 3. Verify every judge's published evaluations file (pinned if present in MARTIAN_COMMIT, absent otherwise).
    for name in eval_paths:
        expected_oid = tree_blobs.get(name)
        if expected_oid is None:
            path = _check_no_symlink_components(resolved, name, require_exists=False)
            if path.exists() or path.is_symlink():
                raise SystemExit(f"the benchmark checkout holds unexpected file {name} absent from pinned commit {MARTIAN_COMMIT}")
            benchmark_sha256[name] = None
        else:
            path = _check_no_symlink_components(resolved, name, require_exists=True)
            if not path.is_file():
                raise SystemExit(f"the benchmark path {name} is not a regular file")
            raw = path.read_bytes()
            if _git_blob_oid(raw) != expected_oid:
                raise SystemExit(f"the benchmark file {name} differs from pinned commit {MARTIAN_COMMIT}")
            benchmark_sha256[name] = hashlib.sha256(raw).hexdigest()

    return golden_files, published_bytes, benchmark_sha256


def _tier_has_reviews(run, tier):
    tier_dir = run / tier
    return (
        any((tier_dir / "receipts").glob("*.json"))
        or any((tier_dir / "findings").glob("*.json"))
        or any((tier_dir / "attempts").glob("*/*.json"))
    )


def _check_unfrozen(run):
    if (run / "freeze.json").exists():
        raise SystemExit(f"{run} holds a freeze already, and its roster is not frozen again in place: a judge or a roster named now "
                         "would be fixed after the reviews made under the freeze that stands. Prepare another run directory and "
                         "freeze the roster there.")
    reviewed = sorted({tier for tier in ("regular", "mid", "max") if _tier_has_reviews(run, tier)})
    if reviewed:
        raise SystemExit(f"{run} holds reviews on the {', '.join(reviewed)} tier and no freeze: its roster is not frozen here, "
                         "under reviews that were made under a freeze that stood. Prepare another run directory and freeze the "
                         "roster there.")
    if (run / "reviewer-bound.json").exists():
        raise SystemExit(f"{run} holds a reviewer tie (`reviewer-bound.json`) and no freeze: its roster is not frozen here, "
                         "under a run already claimed by a reviewer. Prepare another run directory and freeze the roster there.")


def build(run, martian, rosters, tier, judges, max_input_tokens=None, own_judges=None):
    # A run that holds a freeze, or a review made under one, is not frozen again, and nothing is read
    # for it: another judge or roster named now would be fixed after the reviews that were made under
    # the freeze that stood, and its scores would be reported as one fixed before them. Another run
    # directory is prepared instead, which makes no model call.
    run = Path(run)
    _check_unfrozen(run)
    with freezing(run):
        return _build_locked(run, martian, rosters, tier, judges, max_input_tokens=max_input_tokens, own_judges=own_judges)


def _build_locked(run, martian, rosters, tier, judges, max_input_tokens=None, own_judges=None):
    _check_unfrozen(run)
    own_judges = list(OWN_JUDGES) if own_judges is None else list(own_judges)
    judge_folders = judge_names(judges)
    endpoint_folders = {name.casefold(): model for name, model in zip(judge_folders, judges)}
    cross = [(endpoint_folders[name.casefold()], model) for name, model in zip(judge_names(own_judges), own_judges)
             if name.casefold() in endpoint_folders]
    if cross:
        pairs = ", ".join(f"{ep} and {sub}" for ep, sub in cross)
        raise SystemExit(f"endpoint and subscription judges share a results folder, so one would refuse the other's "
                         f"saved judgments: {pairs}")
    golden_files, published_bytes, benchmark_sha256 = verify_martian_tree(martian, judge_folders)
    cases, golden = [], 0
    for rel, raw in golden_files:
        if len(rel.parts) != 1 or rel.suffix != ".json":
            continue
        for entry in json.loads(raw):
            nwo, number, source, original = locate(entry)
            cases.append({"nwo": nwo, "pr_number": number, "revision_source": source, "original": original,
                          "golden_url": entry["url"],
                          "source_file": rel.name, "az_comment": entry.get("az_comment"), "title": entry.get("pr_title") or ""})
            golden += len(entry["comments"])
    if len(cases) != CASES or golden != GOLDEN_COMMENTS:
        raise SystemExit(f"expected {CASES} cases and {GOLDEN_COMMENTS} golden comments, found {len(cases)} and {golden}")
    published = json.loads(published_bytes)
    if {case["golden_url"] for case in cases} != set(published):
        raise SystemExit("the golden entries are not the benchmark data's keys")
    checked = 0
    copies = {"named": 0, "gone": 0, "as_record": 0, "another_head": 0, "another_base": 0}
    gone, another_base, another_head = {}, {}, []
    for index, case in enumerate(cases):
        record = pull(case["nwo"], case["pr_number"])
        # The benchmark's published reviews were made on copies of the record. Every copy is read, in one
        # request. A record is refused that does not hold the base and head of the earliest copy by its
        # name and of the latest: it has changed since, or never was the revisions they describe, and
        # neither is guessed at. A copy between them holds another head where the case changed while the
        # benchmark collected its tools' reviews, and the tools whose reviews name it reviewed that one; a
        # copy that holds the record's head on another base was diffed from another base. The record
        # cannot answer for either, so neither is refused: each is counted in the freeze, and a copy on
        # another head is named in it with its tools, for whoever compares with them to know.
        made = copies_of(published, case["golden_url"], case["nwo"])
        found = held(made)
        revisions_of = {copy["url"]: revisions for copy, revisions in zip(made, found)}
        copies["named"] += len(made)
        for copy, revisions in zip(made, found):
            if revisions is None:
                copies["gone"] += 1
                for tool in copy["tools"]:
                    gone[tool] = gone.get(tool, 0) + 1
            elif (revisions["base"], revisions["head"]) == (record["base"], record["head"]):
                copies["as_record"] += 1
            elif revisions["head"] != record["head"]:
                copies["another_head"] += 1
                another_head.append({"index": index, "case": f"{case['nwo']}#{case['pr_number']}", "copy": copy["url"],
                                     "base": revisions["base"], "head": revisions["head"], "tools": copy["tools"]})
            else:
                copies["another_base"] += 1
                for tool in copy["tools"]:
                    another_base[tool] = another_base.get(tool, 0) + 1
        for end in made[:1] + (made[-1:] if len(made) > 1 else []):
            revisions = revisions_of[end["url"]]
            if revisions is None:
                raise SystemExit(f"{case['nwo']}#{case['pr_number']}, the benchmark's record of a case: its copy {end['url']}, on which its "
                                 f"published reviews were made, is no longer on GitHub. The revisions those reviews describe cannot be read.")
            if (revisions["base"], revisions["head"]) != (record["base"], record["head"]):
                raise SystemExit(f"{case['nwo']}#{case['pr_number']}, the benchmark's record of a case, holds {record['head'][:8]} now, "
                                 f"and its published reviews were made on a copy holding {revisions['head'][:8]}: "
                                 f"{end['url']}. The revisions its golden comments describe cannot be told from these.")
        checked += any(revisions is not None for revisions in found)
        case.update(record, index=index, repo=f"https://github.com/{case['nwo']}")
    keys = [(case["nwo"], case["pr_number"], case["head"]) for case in cases]
    if len(set(keys)) != len(keys):
        raise SystemExit("two cases review the same PR revision")
    rosters_checked, overlapping = [], []
    for path in rosters:
        rows, roster_sha = roster_snapshot(path)
        name = roster_name(path)
        rosters_checked.append({"name": name, "sha256": roster_sha, "cases": len(rows)})
        for case in cases:
            for row in rows:
                how = overlap(case, row)
                if how:
                    overlapping.append({"index": case["index"], "nwo": case["nwo"], "pr_number": case["pr_number"],
                                        "head": case["head"], "roster": name, "how": how})
    touched = {row["index"] for row in overlapping}
    # The review side learns nothing of the golden side beyond the case's revisions and description.
    golden_side = [{"index": case["index"]} | {name: case.pop(name) for name in ("golden_url", "source_file", "az_comment")}
                   for case in cases]
    _check_unfrozen(run)
    manifest, golden_rows = json.dumps(cases, indent=1) + "\n", json.dumps(golden_side, indent=1) + "\n"
    publish(run / "manifest.json", manifest)
    overlap_checked = bool(rosters_checked)
    overlap_rows = json.dumps({
        "checked": overlap_checked, "rosters": rosters_checked, "overlapping": overlapping,
        "overlap_free": [case["index"] for case in cases if case["index"] not in touched] if overlap_checked else None},
        indent=1) + "\n"
    publish(run / "golden.json", golden_rows)
    publish(run / "overlap.json", overlap_rows)
    pin_bytes = (run / "assay-pin.json").read_bytes()
    pin = json.loads(pin_bytes)
    reviewer_cfg = load_reviewer(run)
    freeze = {
        "created_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assay_commit": pin["commit"], "assay_tag": pin["tag"],
        "assay_pin_sha256": hashlib.sha256(pin_bytes).hexdigest(),
        "reviewer": reviewer_cfg, "reviewer_label": REVIEWERS[reviewer_cfg["provider"]], "tier": tier,
        # The prompt limit each review runs within, where the run froze one: a tier's budget is a multiple of it.
        "max_input_tokens": max_input_tokens,
        "martian_commit": MARTIAN_COMMIT, "manifest_sha256": hashlib.sha256(manifest.encode()).hexdigest(),
        "golden_sha256": hashlib.sha256(golden_rows.encode()).hexdigest(),
        # The overlap-free score is taken over the cases the overlap check leaves, so it is frozen with the roster.
        "overlap_sha256": hashlib.sha256(overlap_rows.encode()).hexdigest(),
        "benchmark_sha256": benchmark_sha256,
        "cases": len(cases), "golden_comments": golden,
        "revision_sources": {source: sum(case["revision_source"] == source for case in cases)
                             for source in sorted({case["revision_source"] for case in cases})},
        "judges": list(judges),
        # The models that may judge the run's reviews on a subscription, fixed before the first review.
        "own_judges": own_judges,
        "profiles": ["strict", "core", "all"], "beta": 1.0,
        "records_checked_against_copies": checked, "rosters_checked": len(rosters_checked),
        "overlapping_cases": len(touched) if overlap_checked else None,
        # What the benchmark's published copies of the cases held when the roster was frozen.
        "copies": dict(copies, gone_by_tool=gone, another_base_by_tool=another_base, on_another_head=another_head)}
    publish(run / "freeze.json", json.dumps(freeze, indent=1) + "\n")
    return freeze


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--roster", action="append", default=[], type=Path,
                        help="A development roster to compare against; repeatable")
    parser.add_argument("--tier", choices=("regular", "mid", "max"), default="regular")
    parser.add_argument("--max-input-tokens", type=int, default=None, metavar="N",
                        help="The prompt limit each review runs within, in place of the one the pinned package reads")
    parser.add_argument("--judge", action="append", default=[], dest="judges", metavar="MODEL",
                        help="A judge model ID for the benchmark's gateway; repeatable")
    parser.add_argument("--own-judge", action="append", default=[], dest="own_judges", metavar="MODEL",
                        help="A Claude Code model to judge the run's reviews with on a subscription, frozen before the "
                             f"first review; repeatable. The default is {OWN_JUDGES[0]}")
    args = parser.parse_args()
    judges = args.judges or list(JUDGES)
    own_judges = args.own_judges or list(OWN_JUDGES)
    if any(not valid_judge_id(judge) for judge in judges + own_judges):
        parser.error("a judge is a plain model ID and cannot name a hidden or reserved directory")
    if args.max_input_tokens is not None and args.max_input_tokens < 1:
        parser.error("--max-input-tokens is a whole number of tokens, one at the least")
    freeze = build(args.run, args.run / "martian", args.roster, args.tier, judges, args.max_input_tokens, own_judges)
    within = f" within {freeze['max_input_tokens']} tokens" if freeze["max_input_tokens"] else ""
    print(f"{freeze['cases']} cases, {freeze['golden_comments']} golden comments, Martian {MARTIAN_COMMIT[:8]}, "
          f"reviewer {freeze['reviewer_label']} {freeze['reviewer']['model']} on the {freeze['tier']} tier{within}")
    print(f"revision sources: {freeze['revision_sources']}; {freeze['records_checked_against_copies']} records hold what the earliest "
          f"and the latest of their published copies hold")
    copies = freeze["copies"]
    print(f"published copies: {copies['named']} named, {copies['as_record']} as their record, {copies['gone']} gone from GitHub, "
          f"{copies['another_head']} on another head, {copies['another_base']} on another base")
    overlap_msg = f"{freeze['overlapping_cases']} cases overlap" if freeze["rosters_checked"] else "overlap not checked"
    print(f"own judge: {', '.join(freeze['own_judges'])}; {freeze['rosters_checked']} rosters checked; {overlap_msg}")


if __name__ == "__main__":
    sys.exit(main())
