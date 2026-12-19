"""Shared provenance, locking, label, roster, report-pair, reviewer and file-path checks for the
Martian analysis scripts."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re

REPORT_GEN_RE = re.compile(r"^Report generation: `([0-9a-f]{64})`$", re.M)
# Match a complete path token before checking its extension, so `src/config.ts.bak`,
# `src/config.ts-old`, `src/config.ts/foo` and `component.pyx` are never truncated to `src/config.ts`
# or `component.py`, while sentence-ending punctuation like `src/config.ts.` still matches.
PATH_TOKEN_RE = re.compile(r"[\w./-]+")
FILE_PATH_RE = re.compile(
    r"(?:[\w./-]*/)?[\w.-]*\w[\w.-]*\.(?:svelte|swift|scala|yaml|java|json|scss|tsx|jsx|yml|php|vue|sql|css|es6|sh|md|py|ts|js|go|rs|cs|kt|rb)\Z"
)
SCORING_LOCK = "scoring.lock"
RESULTS_LOCK = "results.lock"
ATTEMPT_ID_RE = re.compile(r"^[a-f0-9]{32}$")
PUBLISHED_EVAL_RE = re.compile(r"^offline/results/[^/]+/evaluations\.json$")


def default_runs_dir():
    """Directory holding Martian runs: `MARTIAN_RUNS` when set, else `.benchmark-runs` at this checkout's root."""
    override = os.environ.get("MARTIAN_RUNS")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[4] / ".benchmark-runs"
PROVIDER_ALIASES = {
    "claude": "claude",
    "claude code": "claude",
    "codex": "codex",
    "codex cli": "codex",
}


@contextlib.contextmanager
def shared_lock(lock_path):
    """Hold a shared flock on `lock_path` so analysis reads serialize with writers (`own_judge.py`,
    `score.py`, `export.py`) without blocking concurrent readers. Falls back gracefully if the parent
    directory does not exist or is read-only."""
    lock_path = Path(lock_path)
    if not lock_path.parent.is_dir():
        yield
        return
    handle = None
    try:
        handle = lock_path.open("a")
    except OSError:
        if lock_path.exists():
            try:
                handle = lock_path.open("r")
            except OSError:
                handle = None
    if handle is None:
        yield
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_SH)
        yield
    finally:
        handle.close()


def parse_labeled_args(argv, defaults=None, kind="label"):
    """Parse `label=value` CLI arguments, rejecting malformed items and duplicate labels before
    loading runs so a repeated label never silently shadows an earlier run."""
    if not argv:
        if defaults is None:
            raise SystemExit(f"expected at least one {kind}=value argument")
        pairs = list(defaults)
    else:
        pairs = []
        for argument in argv:
            if "=" not in argument:
                raise SystemExit(f"invalid argument {argument!r}: expected {kind}=value")
            label, value = argument.split("=", 1)
            if not label or not value:
                raise SystemExit(f"invalid argument {argument!r}: both {kind} and value must be non-empty")
            pairs.append((label, value))
    seen = set()
    dups = []
    for label, _ in pairs:
        if label in seen and label not in dups:
            dups.append(label)
        seen.add(label)
    if dups:
        raise SystemExit(f"duplicate {kind}(s): {', '.join(map(repr, dups))}; each entry must have a distinct {kind}")
    return pairs


RESERVED_JUDGE_NAMES = frozenset({".", "..", "benchmark_data.json"})


def validate_judge_name(judge):
    """Refuse reserved, hidden or path-traversing MARTIAN_JUDGE folder names."""
    if (not isinstance(judge, str) or not re.fullmatch(r"[\w.\-\[\]]+", judge)
            or judge.lower() in RESERVED_JUDGE_NAMES or judge.startswith(".")):
        raise SystemExit(f"invalid MARTIAN_JUDGE folder name {judge!r}: cannot be hidden, reserved or contain path separators")
    return judge


def key_of(case):
    return f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"


def _path_digest(path):
    """SHA-256 of a file, or of a directory's files in sorted relative-path order (matching roster.digest)."""
    path = Path(path)
    if not path.is_dir():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    files = sorted(item for item in path.rglob("*") if item.is_file())
    return hashlib.sha256("\n".join(f"{item.relative_to(path)} {_path_digest(item)}" for item in files).encode()).hexdigest()


def reviews_digest_of(run, tier, manifest_cases):
    """Live SHA-256 over each manifest case's findings file on `tier` (matching export.reviews_digest)."""
    run = Path(run)
    rows = []
    for case in manifest_cases:
        key = key_of(case)
        path = run / tier / "findings" / (key + ".json")
        rows.append(f"{key} {hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else 'none'}")
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def _parse_verified_golden(run, folder, *, export=None, freeze=None):
    """Read `golden.json` bytes once when present, verify against `freeze.json` and `export.json`
    `golden_sha256` digests whenever recorded, and return `{index: golden_url}` (or None when absent)."""
    run = Path(run)
    golden_path = run / "golden.json"
    if not golden_path.exists():
        if (isinstance(freeze, dict) and freeze.get("golden_sha256") is not None) or (
                isinstance(export, dict) and export.get("golden_sha256") is not None):
            raise SystemExit(f"{folder}: golden.json is missing while golden_sha256 is recorded")
        return None
    golden_bytes = golden_path.read_bytes()
    golden_sha = hashlib.sha256(golden_bytes).hexdigest()
    if isinstance(freeze, dict) and freeze.get("golden_sha256") is not None:
        if freeze.get("golden_sha256") != golden_sha:
            raise SystemExit(f"{folder}: golden.json does not match freeze.json's golden_sha256")
    if isinstance(export, dict):
        exp_gsha = export.get("golden_sha256")
        if exp_gsha is not None and exp_gsha != golden_sha:
            raise SystemExit(f"{folder}: golden.json does not match export.json's golden_sha256; run export.py again")
        if isinstance(freeze, dict) and freeze.get("golden_sha256") is not None and exp_gsha != freeze.get("golden_sha256"):
            raise SystemExit(f"{folder}: export.json's golden_sha256 does not match freeze.json's; run export.py again")
    rows = json.loads(golden_bytes)
    return {row["index"]: row["golden_url"] for row in rows}


def case_url(case, golden_urls=None):
    """Export/judgment key URL for `case`: its frozen `golden_url` from `golden.json` when available
    (preserving mixed-case repository names and optional trailing slashes), else canonical GitHub URL."""
    if golden_urls is not None and "index" in case and case["index"] in golden_urls:
        return golden_urls[case["index"]]
    return f"https://github.com/{case['nwo']}/pull/{case['pr_number']}"


def _parse_verified_manifest(run, folder, *, export=None, freeze=None):
    """Read `manifest.json` (and `golden.json` when present) bytes once, verify against `freeze.json`
    and `export.json` digests whenever present, and return `(cases, roster, golden_urls)`."""
    run = Path(run)
    manifest_bytes = (run / "manifest.json").read_bytes()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if freeze is None and (run / "freeze.json").exists():
        freeze = json.loads((run / "freeze.json").read_text())
    if isinstance(freeze, dict):
        if freeze.get("manifest_sha256") != manifest_sha:
            raise SystemExit(f"{folder}: manifest.json does not match freeze.json's manifest_sha256")
    if isinstance(export, dict):
        exp_msha = export.get("manifest_sha256")
        if exp_msha is not None and exp_msha != manifest_sha:
            raise SystemExit(f"{folder}: manifest.json does not match export.json's manifest_sha256; run export.py again")
        if isinstance(freeze, dict) and freeze.get("manifest_sha256") is not None and exp_msha != freeze.get("manifest_sha256"):
            raise SystemExit(f"{folder}: export.json's manifest_sha256 does not match freeze.json's; run export.py again")
    golden_urls = _parse_verified_golden(run, folder, export=export, freeze=freeze)
    cases = json.loads(manifest_bytes)
    roster = {}
    for case in cases:
        url = case_url(case, golden_urls)
        if not case.get("base") or not case.get("head"):
            raise SystemExit(f"{folder}: manifest.json records no base or head revision for {url}")
        roster[url] = (case["base"], case["head"])
    if not roster:
        raise SystemExit(f"{folder}: manifest.json holds no cases")
    return cases, roster, golden_urls


def roster_of(run, folder):
    """Each case's verified frozen `(base, head)` revisions by pull request URL, from `manifest.json`
    (keyed by verified `golden.json` URLs when present) under shared `results.lock`."""
    run = Path(run)
    with shared_lock(run / RESULTS_LOCK):
        export = json.loads((run / "export.json").read_text()) if (run / "export.json").exists() else None
        freeze = json.loads((run / "freeze.json").read_text()) if (run / "freeze.json").exists() else None
        _, roster, _ = _parse_verified_manifest(run, folder, export=export, freeze=freeze)
        return roster


def verify_export_reviews(run, folder, export, manifest_cases, bd=None, golden_urls=None):
    """Recheck `export.json` against the run's live findings on disk so an export made before a run
    was resumed (e.g. a partial export later completed with a newly published review) is refused."""
    run = Path(run)
    tier = export.get("tier") or os.environ.get("MARTIAN_TIER", "regular")
    recorded_sha = export.get("reviews_sha256")
    if recorded_sha is not None:
        current_sha = reviews_digest_of(run, tier, manifest_cases)
        if current_sha != recorded_sha:
            raise SystemExit(f"{folder}: the run's reviews changed since export.json was written; "
                             "run export.py and judge the current export before analysing")
        return
    # Legacy exports written before `reviews_sha256` existed: when findings/ is present, confirm no
    # previously missing case was reviewed after export and no exported case's findings diverged.
    findings_dir = run / tier / "findings"
    if not findings_dir.is_dir():
        return
    cases_by_key = export.get("cases_by_key") if isinstance(export.get("cases_by_key"), dict) else {}
    without = set(export.get("without_review") or ())
    tool = export.get("tool")
    for case in manifest_cases:
        key = key_of(case)
        fpath = findings_dir / (key + ".json")
        row = cases_by_key.get(key)
        was_missing = key in without or (isinstance(row, dict) and row.get("state") is None)
        if was_missing:
            if fpath.exists():
                raise SystemExit(f"{folder}: {key} was reviewed after export.json was written; "
                                 "run export.py and judge the current export before analysing")
            continue
        if not fpath.exists():
            if isinstance(row, dict):
                raise SystemExit(f"{folder}: findings file for exported case {key} is missing; "
                                 "run export.py again before analysing")
            if isinstance(bd, dict) and tool is not None:
                entry = bd.get(case_url(case, golden_urls))
                if entry is not None and any(rev.get("review_comments") for rev in entry.get("reviews", []) if rev.get("tool") == tool):
                    raise SystemExit(f"{folder}: findings file for exported case {key} is missing; "
                                     "run export.py again before analysing")
            continue
        fdoc = json.loads(fpath.read_text())
        live_comments = [{"path": f.get("file"), "line": f.get("start_line"), "body": f.get("message")}
                         for f in (fdoc.get("findings") or [])]
        if isinstance(row, dict) and row.get("comments") is not None and len(live_comments) != row.get("comments"):
            raise SystemExit(f"{folder}: findings for {key} changed since export.json was written; "
                             "run export.py and judge the current export before analysing")
        if isinstance(bd, dict) and tool is not None:
            url = case_url(case, golden_urls)
            entry = bd.get(url)
            if entry is not None:
                exported_comments = [cm for rev in entry.get("reviews", []) if rev.get("tool") == tool
                                     for cm in rev.get("review_comments", [])]
                if live_comments != exported_comments:
                    raise SystemExit(f"{folder}: findings for {key} do not match benchmark_data.json; "
                                     "run export.py and judge the current export before analysing")


def _snapshot_directory(directory):
    """Read all regular files under `directory` once in sorted relative-path order and return
    `(sha256_digest, [(rel_path, raw_bytes), ...])`, or `(None, [])` when absent."""
    directory = Path(directory)
    if not directory.is_dir():
        return None, []
    entries = []
    rows = []
    for item in sorted(p for p in directory.rglob("*") if p.is_file()):
        raw = item.read_bytes()
        rel = item.relative_to(directory)
        entries.append((rel, raw))
        rows.append(f"{rel} {hashlib.sha256(raw).hexdigest()}")
    return hashlib.sha256("\n".join(rows).encode()).hexdigest(), entries


def _parse_golden_categories(entries):
    """Parse `{comment: category}` from already-read `(rel_path, raw_bytes)` golden_comments entries."""
    cats = {}
    for rel, raw in entries:
        if rel.parent == Path(".") and rel.suffix == ".json":
            data = json.loads(raw)
            for entry in data if isinstance(data, list) else []:
                for gc in entry.get("comments", []):
                    if isinstance(gc, dict) and "comment" in gc:
                        cats[gc["comment"]] = gc.get("category", "")
    return cats


def _verify_benchmark_snapshot(run, folder, export, freeze=None, judge=None):
    """Read `offline/golden_comments` and `offline/analysis/score_profiles.py` once, verify the
    run's full frozen/exported `benchmark_sha256` map against those exact bytes, and return
    `(fingerprint, categories, score_profiles_bytes)` so analysis scripts never re-read golden
    categories or `score_profiles.py` from disk after verification."""
    run = Path(run)
    freeze_bm = freeze.get("benchmark_sha256") if isinstance(freeze, dict) else None
    export_bm = export.get("benchmark_sha256") if isinstance(export, dict) else None
    if freeze_bm is not None and export_bm is not None and freeze_bm != export_bm:
        raise SystemExit(f"{folder}: export.json's benchmark_sha256 does not match freeze.json's; run export.py again")
    bm = freeze_bm if freeze_bm is not None else export_bm
    if bm is not None and not isinstance(bm, dict):
        raise SystemExit(f"{folder}: benchmark_sha256 must be a JSON object")
    golden_dir = run / "martian/offline/golden_comments"
    profiles_file = run / "martian/offline/analysis/score_profiles.py"
    golden_sha, golden_entries = _snapshot_directory(golden_dir)
    golden_bm_sha = golden_sha if golden_dir.is_dir() else (_path_digest(golden_dir) if golden_dir.exists() else None)
    try:
        profiles_bytes = profiles_file.read_bytes() if profiles_file.is_file() else None
    except FileNotFoundError:
        profiles_bytes = None
    profiles_sha = hashlib.sha256(profiles_bytes).hexdigest() if profiles_bytes is not None else None
    if isinstance(bm, dict):
        for rel, expected in bm.items():
            if rel == "offline/golden_comments":
                actual = golden_bm_sha
            elif rel == "offline/analysis/score_profiles.py":
                actual = profiles_sha
            else:
                target = run / "martian" / rel
                actual = _path_digest(target) if target.exists() else None
            if actual != expected:
                raise SystemExit(f"{folder}: martian/{rel} does not match the frozen benchmark_sha256; "
                                 "restore the pinned benchmark checkout before analysing")
        judge_eval = f"offline/results/{judge}/evaluations.json" if judge else None
        shared_bm = {rel: digest for rel, digest in bm.items()
                     if not PUBLISHED_EVAL_RE.fullmatch(rel) or rel == judge_eval}
    else:
        shared_bm = bm
    fingerprint = {
        "benchmark_sha256": shared_bm,
        "golden_comments_sha256": golden_sha,
        "score_profiles_sha256": profiles_sha,
    }
    return fingerprint, _parse_golden_categories(golden_entries), profiles_bytes


def verify_benchmark_digests(run, folder, export, freeze=None, judge=None):
    """Verify the run's benchmark checkout against its full frozen/exported `benchmark_sha256` map and
    return a shared benchmark fingerprint (`benchmark_sha256`, `golden_comments_sha256`,
    `score_profiles_sha256`) for cross-run drift verification. Unrelated endpoint-judge published
    evaluations pins (`offline/results/<other>/evaluations.json`) are still verified against this
    run's own freeze above, and omitted from the cross-run map so runs frozen with different
    endpoint `--judge` lists remain comparable on the same shared benchmark and selected judge."""
    fingerprint, _, _ = _verify_benchmark_snapshot(run, folder, export, freeze=freeze, judge=judge)
    return fingerprint


def verify_matching_benchmark(entries):
    """Refuse comparisons across runs whose frozen benchmark digests, golden comment categories, or
    profile definitions differ. `entries` is a sequence of `(label, benchmark_fingerprint)` pairs."""
    if not entries:
        return
    base_label, base = entries[0]
    for label, fp in entries[1:]:
        if fp["benchmark_sha256"] != base["benchmark_sha256"]:
            raise SystemExit(f"{label} uses a different frozen benchmark_sha256 than {base_label}; "
                             "only runs on the same frozen benchmark can be compared")
        if fp["golden_comments_sha256"] != base["golden_comments_sha256"]:
            raise SystemExit(f"{label} uses different golden comments or categories than {base_label}; "
                             "only runs on the same frozen benchmark can be compared")
        if fp["score_profiles_sha256"] != base["score_profiles_sha256"]:
            raise SystemExit(f"{label} uses a different score_profiles.py than {base_label}; "
                             "only runs on the same frozen benchmark can be compared")


def candidates_of(data, tool):
    """The per-case candidate comments the scorer puts to the judge for `tool`."""
    return {url: {tool: [{"text": comment["body"], "path": comment["path"], "line": comment["line"], "source": "direct"}
                         for review in entry["reviews"] if review["tool"] == tool
                         for comment in review["review_comments"]]}
            for url, entry in data.items()}


def candidate_digests_of(expected_candidates):
    """Per-case SHA-256 digests of the candidate comments, matching `score.candidate_digests`."""
    return {url: hashlib.sha256(json.dumps(comments, sort_keys=True).encode()).hexdigest()
            for url, comments in expected_candidates.items()}


def read_report_pair(json_path, md_path, folder, *, retries=5):
    """Read a report JSON + Markdown pair from a single generation, retrying if a concurrent
    `publish_pair` switches `.current` and prunes the previous generation mid-read.

    When both files are canonical symlinks through `.<stem>.current`, `.current` is resolved once
    and both files are read from that one generation directory. Legacy pairs without a recorded
    `report_generation` pass; mismatched, missing-companion or duplicate-generation pairs exit."""
    json_path, md_path = Path(json_path), Path(md_path)
    stem, directory = json_path.stem, json_path.parent
    want_json_link = f".{stem}.current/{json_path.name}"
    want_md_link = f".{stem}.current/{md_path.name}"
    last_msg = None
    for attempt in range(max(1, retries)):
        try:
            json_link = os.readlink(json_path) if json_path.is_symlink() else None
            md_link = os.readlink(md_path) if md_path.is_symlink() else None
            if json_link == want_json_link and md_link == want_md_link:
                gen_dir = (directory / f".{stem}.current").resolve(strict=True)
                j_text = (gen_dir / json_path.name).read_text()
                md_file = gen_dir / md_path.name
                md_exists = md_file.exists()
                m_text = md_file.read_text() if md_exists else None
            else:
                j_text = json_path.read_text()
                md_exists = md_path.exists()
                m_text = md_path.read_text() if md_exists else None
        except FileNotFoundError:
            if attempt + 1 < retries and (json_path.exists() or json_path.is_symlink()):
                continue
            raise
        record = json.loads(j_text)
        json_gen = record.get("report_generation")
        md_gen = None
        if md_exists:
            matches = REPORT_GEN_RE.findall(m_text)
            if len(matches) > 1:
                raise SystemExit(f"{folder}: {md_path.name} records multiple report generations; rescore with own_judge.py")
            if len(matches) == 1:
                md_gen = matches[0]
        if json_gen is None and md_gen is None:
            return record, m_text
        if md_exists and json_gen == md_gen:
            return record, m_text
        last_msg = (f"{folder}: {json_path.name} and {md_path.name} do not match one report generation "
                    f"({json_gen!r} vs {md_gen!r}); rescore with own_judge.py")
        if attempt + 1 < retries:
            continue
        raise SystemExit(last_msg)
    raise SystemExit(last_msg or f"{folder}: could not read {json_path.name} consistently")


def verify_report_pair(json_path, md_path, folder, report=None, *, retries=5):
    """When a report JSON or its companion Markdown records a `report_generation`, require both
    files to exist and carry the exact same generation. When `report` is omitted, both files are
    loaded together via `read_report_pair`."""
    json_path, md_path = Path(json_path), Path(md_path)
    if report is None:
        read_report_pair(json_path, md_path, folder, retries=retries)
        return
    json_gen = report.get("report_generation")
    md_gen = None
    if md_path.exists():
        matches = REPORT_GEN_RE.findall(md_path.read_text())
        if len(matches) > 1:
            raise SystemExit(f"{folder}: {md_path.name} records multiple report generations; rescore with own_judge.py")
        if len(matches) == 1:
            md_gen = matches[0]
    if json_gen is None and md_gen is None:
        return
    if not md_path.exists() or json_gen != md_gen:
        raise SystemExit(f"{folder}: {json_path.name} and {md_path.name} do not match one report generation "
                         f"({json_gen!r} vs {md_gen!r}); rescore with own_judge.py")


def _judge_provenance(run, folder, judge, tool, *, require_claude=False):
    """Identify the judge's `(kind, model, endpoint)` provenance from `judge.json`, or with explicit
    legacy-folder fallback from matching `own-results.json` / `results.json` when `judge.json` was
    not written by an older run. Refuses unrecognized, missing, ambiguous, or wrong-provider folders."""
    judge_dir = run / f"scoring/results/{judge}"
    judge_meta = judge_dir / "judge.json"
    if judge_meta.exists():
        meta = json.loads(judge_meta.read_text())
        if not isinstance(meta, dict):
            raise SystemExit(f"{folder}: {judge}/judge.json is not a JSON object")
        recorded_model = meta.get("model")
        if not isinstance(recorded_model, str) or recorded_model.replace("/", "_") != judge:
            raise SystemExit(f"{folder}: {judge}/judge.json records model {recorded_model!r}, not {judge}")
        provider = meta.get("provider")
        base_url = meta.get("base_url")
        if provider == "claude" and base_url is None:
            provenance = ("claude", recorded_model, None)
        elif provider is None and isinstance(base_url, str) and base_url.strip():
            provenance = ("endpoint", recorded_model, base_url.strip().rstrip("/"))
        else:
            raise SystemExit(f"{folder}: {judge}/judge.json records unrecognized judge provenance {meta!r}")
    else:
        own_prov = None
        for path in (judge_dir / "own-results.json", run / "own-results.json"):
            if not path.exists():
                continue
            rep, _ = read_report_pair(path, path.with_suffix(".md"), folder)
            if rep.get("tool") == tool:
                j = rep.get("judge") or {}
                if (j.get("provider") == "claude" and isinstance(j.get("model"), str)
                        and j["model"].replace("/", "_") == judge):
                    own_prov = ("claude", j["model"], None)
            break
        res_prov = None
        res_path = run / "results.json"
        if res_path.exists():
            rep, _ = read_report_pair(res_path, res_path.with_suffix(".md"), folder)
            if rep.get("tool") == tool:
                entry = (rep.get("judges") or {}).get(judge) or {}
                if entry.get("scored"):
                    rmodel, rendpoint = entry.get("model"), entry.get("endpoint")
                    if (isinstance(rmodel, str) and rmodel.replace("/", "_") == judge
                            and isinstance(rendpoint, str) and rendpoint.strip()):
                        res_prov = ("endpoint", rmodel, rendpoint.strip().rstrip("/"))
        if own_prov and res_prov:
            raise SystemExit(f"{folder}: legacy judge folder {judge} has both own-results.json and results.json "
                             "without judge.json; judge provenance is ambiguous")
        provenance = own_prov or res_prov
        if provenance is None:
            raise SystemExit(f"{folder}: {judge} has no judge.json and no matching own-results.json or results.json "
                             "provenance; rescore or rejudge this folder")
    if require_claude and provenance[0] != "claude":
        raise SystemExit(f"{folder}: {judge} was judged through endpoint {provenance[2]!r}, not Claude Code "
                         "(own_judge.py); select a Claude Code judge folder in MARTIAN_JUDGE")
    return provenance


def format_provenance(provenance):
    kind, model, endpoint = provenance
    if kind == "claude":
        return f"Claude Code ({model})"
    return f"endpoint {endpoint} ({model})"


def verify_matching_provenance(entries):
    """Refuse comparisons that pool judgments from different judge providers, models, or endpoints.
    `entries` is a sequence of `(label, provenance)` pairs."""
    if not entries:
        return
    base_label, base_prov = entries[0]
    for label, prov in entries[1:]:
        if prov != base_prov:
            raise SystemExit(f"{label} uses judge {format_provenance(prov)} where {base_label} uses "
                             f"{format_provenance(base_prov)}; judgments from different providers or endpoints "
                             "cannot be pooled in one comparison")


def _has_judge_errors(row):
    """True when an evaluation row records judge errors (`errors_count` non-zero or non-integer)."""
    errors = row.get("errors_count", 0)
    if errors is None:
        return False
    return type(errors) is not int or errors != 0


def verify_judgments(run, folder, judge, export, evaluations, roster, *, require_claude=False, manifest_cases=None, freeze=None, golden_urls=None, include_benchmark_data=False):
    """Verify judgment provenance and full non-skipped roster coverage against the current export:
    - `benchmark_data.json` matches `export.json`'s `data_sha256` and covers `roster`
    - judge provider/endpoint provenance matches `judge` (and Claude Code when `require_claude=True`)
    - non-skipped evaluated URLs equal the full frozen roster
    - `judged.json` digests (or `candidates.json` for legacy runs) and per-case `total_candidates`
      match the current export."""
    run = Path(run)
    tool = export["tool"]
    bd_path = run / "scoring/results/benchmark_data.json"
    if not bd_path.exists():
        raise SystemExit(f"{folder}: missing scoring/results/benchmark_data.json; run export.py before analysing")
    bd_bytes = bd_path.read_bytes()
    if export.get("data_sha256") != hashlib.sha256(bd_bytes).hexdigest():
        raise SystemExit(f"{folder}: scoring/results/benchmark_data.json does not match export.json's data_sha256; "
                         "run export.py again")
    bd = json.loads(bd_bytes)
    if set(bd) != set(roster):
        raise SystemExit(f"{folder}: benchmark_data.json covers {len(bd)} cases where manifest.json froze {len(roster)}; "
                         "run export.py again")
    if manifest_cases is None:
        manifest_cases, verified_roster, golden_urls = _parse_verified_manifest(run, folder, export=export, freeze=freeze)
        if verified_roster != roster:
            raise SystemExit(f"{folder}: manifest.json changed while verifying judgments")
    verify_export_reviews(run, folder, export, manifest_cases, bd=bd, golden_urls=golden_urls)
    without = export.get("without_review")
    if without:
        count = len(without) if isinstance(without, (list, tuple, set)) else 1
        raise SystemExit(f"{folder}: export.json is incomplete ({count} case(s) without a published review); "
                         "finish reviewing and run export.py before analysing")
    reviewed = export.get("reviewed")
    if reviewed is not None and (type(reviewed) is not int or reviewed != len(manifest_cases)):
        raise SystemExit(f"{folder}: export.json is incomplete ({reviewed!r} of {len(manifest_cases)} cases reviewed); "
                         "finish reviewing and run export.py before analysing")
    cases_by_key = export.get("cases_by_key")
    if cases_by_key is not None and not isinstance(cases_by_key, dict):
        raise SystemExit(f"{folder}: export.json cases_by_key must be a JSON object")
    if isinstance(cases_by_key, dict):
        unreviewed = [key_of(c) for c in manifest_cases
                      if not isinstance(cases_by_key.get(key_of(c)), dict)
                      or cases_by_key[key_of(c)].get("state") is None]
        if unreviewed:
            raise SystemExit(f"{folder}: export.json has {len(unreviewed)} case(s) without a published review; "
                             "finish reviewing and run export.py before analysing")
    benchmark, categories, profiles_bytes = _verify_benchmark_snapshot(run, folder, export, freeze=freeze, judge=judge)
    provenance = _judge_provenance(run, folder, judge, tool, require_claude=require_claude)
    judge_dir = run / f"scoring/results/{judge}"
    judged_urls = {url for url, pr in evaluations.items() if tool in pr and not pr[tool].get("skipped")}
    if judged_urls != set(bd):
        missing = len(set(bd) - judged_urls)
        extra = len(judged_urls - set(bd))
        raise SystemExit(f"{folder}: {judge}'s evaluations cover {len(judged_urls)} of {len(bd)} exported cases "
                         f"({len(roster)} in manifest; {missing} missing, {extra} unexpected); judge the current export with own_judge.py")
    with_errors = [url for url in sorted(bd) if _has_judge_errors(evaluations[url][tool])]
    if with_errors:
        raise SystemExit(f"{folder}: {judge}'s evaluations record judge errors on {len(with_errors)} case(s); "
                         "judge them again with own_judge.py")
    expected_cand = candidates_of(bd, tool)
    expected_digests = candidate_digests_of(expected_cand)
    judged_path = judge_dir / "judged.json"
    cand_path = judge_dir / "candidates.json"
    if judged_path.exists():
        saved = json.loads(judged_path.read_text())
        stale = [u for u in bd if saved.get(u) != expected_digests[u]]
        if stale:
            raise SystemExit(f"{folder}: {judge} judged {len(stale)} case(s) for another export than the current one; "
                             "judge it again with own_judge.py")
        if cand_path.exists() and json.loads(cand_path.read_text()) != expected_cand:
            raise SystemExit(f"{folder}: {judge}'s candidates.json does not match the current export; "
                             "judge it again with own_judge.py")
    else:
        if not cand_path.exists() or json.loads(cand_path.read_text()) != expected_cand:
            raise SystemExit(f"{folder}: {judge} has no judged.json and its candidates.json does not match the current export; "
                             "judge it again with own_judge.py")
    mismatched = [u for u in bd if evaluations[u][tool].get("total_candidates") != len(expected_cand[u][tool])]
    if mismatched:
        raise SystemExit(f"{folder}: {judge}'s evaluations count other candidates than the current export on "
                         f"{len(mismatched)} case(s); judge it again with own_judge.py")
    return (bd, provenance, benchmark, categories, profiles_bytes) if include_benchmark_data else (bd, provenance, benchmark)


def load_verified_judgments(run, folder, judge, roster=None, *, require_claude=False, load_own_report=False,
                            load_receipts=False, default_tier=None):
    """Read `manifest.json`, `freeze.json`, `export.json`, `benchmark_data.json`, live findings,
    frozen benchmark files, `evaluations.json`, judge provenance files, and (optionally)
    `own-results.{json,md}` together under shared judge and publication locks (`scoring.lock` before
    `results.lock`, matching writers' lock order) so concurrent rejudging, exporting, or report
    switching cannot split the read across generations."""
    run = Path(run)
    judge_dir = run / f"scoring/results/{judge}"
    with shared_lock(judge_dir / SCORING_LOCK), shared_lock(run / RESULTS_LOCK):
        own = None
        if load_own_report:
            for path in (judge_dir / "own-results.json", run / "own-results.json"):
                if not path.exists():
                    continue
                own, _ = read_report_pair(path, path.with_suffix(".md"), folder)
                j = own.get("judge") or {}
                model = j.get("model")
                if not isinstance(model, str) or model.replace("/", "_") != judge:
                    raise SystemExit(f"{folder}: {path.relative_to(run)} records judge {model!r}, not {judge}; "
                                     "rescore this judge with own_judge.py")
                if j.get("provider") != "claude":
                    raise SystemExit(f"{folder}: {path.relative_to(run)} records judge provider {j.get('provider')!r}, "
                                     "not 'claude'; rescore this judge with own_judge.py")
                break
            if own is None:
                raise SystemExit(f"{folder} has no own-results.json in the {judge} folder under scoring/results or at its root; "
                                 "judge it with own_judge.py")
        export = json.loads((run / "export.json").read_text())
        freeze = json.loads((run / "freeze.json").read_text()) if (run / "freeze.json").exists() else None
        manifest_cases, verified_roster, golden_urls = _parse_verified_manifest(run, folder, export=export, freeze=freeze)
        if roster is not None and verified_roster != roster:
            raise SystemExit(f"{folder}: manifest.json changed while loading judgments")
        if load_own_report and own.get("tool") != export["tool"]:
            raise SystemExit(f"{folder}: own-results.json records tool {own.get('tool')!r}, not {export['tool']!r}; "
                             "rescore with own_judge.py")
        eval_bytes = (judge_dir / "evaluations.json").read_bytes()
        eval_sha = hashlib.sha256(eval_bytes).hexdigest()
        evaluations = json.loads(eval_bytes)
        bd, provenance, benchmark, categories, profiles_bytes = verify_judgments(
            run, folder, judge, export, evaluations, verified_roster,
            require_claude=require_claude, manifest_cases=manifest_cases, freeze=freeze, golden_urls=golden_urls,
            include_benchmark_data=True,
        )
        if load_own_report:
            if (own.get("judge") or {}).get("model") != provenance[1]:
                raise SystemExit(f"{folder}: own-results.json records judge model {(own.get('judge') or {}).get('model')!r}, "
                                 f"not {provenance[1]!r}; rescore with own_judge.py")
            if own.get("with_judge_errors"):
                own_errors = own["with_judge_errors"]
                count = len(own_errors) if isinstance(own_errors, (list, tuple, set)) else 1
                raise SystemExit(f"{folder}: own-results.json records judge errors on {count} case(s); "
                                 "judge them again and rescore with own_judge.py")
            own_eval_sha = own.get("evaluations_sha256")
            if not isinstance(own_eval_sha, str) or not own_eval_sha or own_eval_sha != eval_sha:
                raise SystemExit(f"{folder}: own-results.json evaluations_sha256 ({own_eval_sha!r}) does not match "
                                 f"evaluations.json ({eval_sha!r}); rescore with own_judge.py")
            own_digests = own.get("export_digests")
            exp_data_sha = export.get("data_sha256")
            exp_reviews_sha = export.get("reviews_sha256")
            if (not isinstance(own_digests, dict)
                    or not isinstance(own_digests.get("data_sha256"), str) or not own_digests["data_sha256"]
                    or own_digests["data_sha256"] != exp_data_sha):
                raise SystemExit(f"{folder}: own-results.json export_digests.data_sha256 does not match export.json; "
                                 "rescore with own_judge.py")
            own_reviews_sha = own_digests.get("reviews_sha256")
            if exp_reviews_sha is not None:
                if not isinstance(own_reviews_sha, str) or not own_reviews_sha or own_reviews_sha != exp_reviews_sha:
                    raise SystemExit(f"{folder}: own-results.json export_digests.reviews_sha256 does not match export.json; "
                                     "rescore with own_judge.py")
            elif own_reviews_sha is not None:
                raise SystemExit(f"{folder}: own-results.json records export_digests.reviews_sha256 {own_reviews_sha!r} "
                                 "where export.json records none; rescore with own_judge.py")
        receipts = None
        if load_receipts == "paired":
            tier = export.get("tier") or default_tier or os.environ.get("MARTIAN_TIER", "regular")
            expected = {f"{key_of(case)}.json" for case in manifest_cases}
            found, missing = {}, []
            for filename in sorted(expected):
                stem = filename[:-5]
                rec = load_case_receipt(run, folder, tier, stem, missing_ok=True, export=export)
                if rec is None:
                    missing.append(filename)
                else:
                    found[filename] = rec
            receipts_dir = run / tier / "receipts"
            extra = sorted({p.name for p in receipts_dir.glob("*.json")} - expected) if receipts_dir.is_dir() else []
            receipts = {"found": found, "missing": missing, "extra": extra}
        elif load_receipts:
            tier = export.get("tier") or default_tier or os.environ.get("MARTIAN_TIER", "regular")
            receipts = {key_of(case): load_case_receipt(run, folder, tier, key_of(case), export=export) for case in manifest_cases}
        return {
            "export": export, "evaluations": evaluations, "benchmark_data": bd,
            "provenance": provenance, "own": own, "revisions": verified_roster,
            "manifest": manifest_cases, "benchmark": benchmark, "golden_urls": golden_urls,
            "receipts": receipts, "categories": categories, "score_profiles_source": profiles_bytes,
        }


def normalize_provider(value):
    """Map receipt display names (`Claude Code`, `Codex CLI`) and provider IDs (`claude`, `codex`)
    to one canonical provider identifier."""
    if not isinstance(value, str) or not value.strip():
        return None
    key = value.strip().lower()
    return PROVIDER_ALIASES.get(key, key)


def reviewer_of(run, folder, receipts):
    """Return the verified `(provider, model)` reviewer identity for a run, checking `freeze.json`,
    `reviewer.json`, and receipt metadata (both model and provider) against one another whenever present."""
    run = Path(run)
    found = []
    for name in ("freeze.json", "reviewer.json"):
        path = run / name
        if not path.exists():
            continue
        raw = json.loads(path.read_text())
        rev = raw.get("reviewer") if name == "freeze.json" else raw
        if isinstance(rev, dict) and isinstance(rev.get("provider"), str) and isinstance(rev.get("model"), str):
            found.append((name, (rev["provider"], rev["model"])))
    if len(found) == 2 and found[0][1] != found[1][1]:
        raise SystemExit(f"{folder}: {found[0][0]} names reviewer {found[0][1]!r} where "
                         f"{found[1][0]} names {found[1][1]!r}")
    rec_models = {(r.get("benchmark") or {}).get("model") for r in receipts.values()}
    rec_models.discard(None)
    if len(rec_models) > 1:
        raise SystemExit(f"{folder}: receipts record multiple reviewer models: {sorted(rec_models)}")
    rec_providers = {}
    for r in receipts.values():
        raw_p = (r.get("benchmark") or {}).get("provider")
        norm_p = normalize_provider(raw_p)
        if norm_p is not None and norm_p not in rec_providers:
            rec_providers[norm_p] = raw_p
    if len(rec_providers) > 1:
        raise SystemExit(f"{folder}: receipts record multiple reviewer providers: {sorted(rec_providers.values())}")
    if found:
        identity = found[0][1]
        if rec_models and next(iter(rec_models)) != identity[1]:
            raise SystemExit(f"{folder}: receipts record reviewer model {next(iter(rec_models))!r}, "
                             f"not {found[0][0]}'s {identity[1]!r}")
        if rec_providers:
            norm_rec, raw_rec = next(iter(rec_providers.items()))
            if norm_rec != normalize_provider(identity[0]):
                raise SystemExit(f"{folder}: receipts record reviewer provider {raw_rec!r}, "
                                 f"not {found[0][0]}'s {identity[0]!r}")
        return identity
    if rec_models:
        return (next(iter(rec_providers)) if rec_providers else None, next(iter(rec_models)))
    raise SystemExit(f"{folder}: no reviewer identity found in freeze.json, reviewer.json or receipts")


def format_reviewer(identity):
    provider, model = identity
    return f"{provider}/{model}" if provider else str(model)


def named_paths(text):
    """File paths named in a golden comment, matched as complete path tokens with known extensions."""
    found = set()
    for token in PATH_TOKEN_RE.findall(text):
        candidate = token.rstrip(".")
        if FILE_PATH_RE.fullmatch(candidate):
            found.add(candidate)
    return found



def load_case_receipt(run, folder, tier, key, missing_ok=False, export=None):
    """Load a case's authoritative receipt through its published candidate in `findings/<key>.json`
    just as `export.py` verifies it: when the candidate names `receipt_attempt`, read and verify
    `attempts/<key>/<receipt_attempt>.json` against `receipt_sha256` instead of trusting a possibly
    stale convenience copy at `receipts/<key>.json`. Refuses cases marked unpublished in `export`,
    and refuses falling back to a leftover `receipts/<key>.json` when the run publishes candidates
    (`findings/` directory or `export["reviews_sha256"]`). For legacy candidates without
    `receipt_attempt` (or legacy fixtures without `findings/`), reads `receipts/<key>.json` and
    verifies `receipt_sha256` when recorded."""
    run = Path(run)
    if isinstance(export, dict):
        without = export.get("without_review")
        cases_by_key = export.get("cases_by_key")
        row = cases_by_key.get(key) if isinstance(cases_by_key, dict) else None
        if ((isinstance(without, (list, tuple, set)) and key in without)
                or (isinstance(row, dict) and row.get("state") is None)):
            raise SystemExit(f"{folder}: {key} has no published review in export.json; refusing to read a leftover receipt")
    findings_dir = run / tier / "findings"
    findings_path = findings_dir / f"{key}.json"
    if findings_path.exists():
        try:
            candidate = json.loads(findings_path.read_bytes())
        except (OSError, json.JSONDecodeError) as error:
            raise SystemExit(f"{folder}: cannot read published candidate {tier}/findings/{key}.json ({error})") from None
        if not isinstance(candidate, dict):
            raise SystemExit(f"{folder}: published candidate {tier}/findings/{key}.json is not a JSON object")
        if "receipt_attempt" in candidate:
            attempt = candidate.get("receipt_attempt")
            if not isinstance(attempt, str) or not ATTEMPT_ID_RE.fullmatch(attempt):
                raise SystemExit(f"{folder}: {tier}/findings/{key}.json records invalid receipt_attempt {attempt!r}")
            att_path = run / tier / "attempts" / key / f"{attempt}.json"
            try:
                raw = att_path.read_bytes()
            except FileNotFoundError:
                raise SystemExit(f"{folder}: missing attempt receipt {tier}/attempts/{key}/{attempt}.json "
                                 f"referenced by {tier}/findings/{key}.json") from None
            except OSError as error:
                raise SystemExit(f"{folder}: cannot read attempt receipt {tier}/attempts/{key}/{attempt}.json ({error})") from None
            recorded_sha = candidate.get("receipt_sha256")
            if not isinstance(recorded_sha, str) or hashlib.sha256(raw).hexdigest() != recorded_sha:
                raise SystemExit(f"{folder}: attempt receipt {tier}/attempts/{key}/{attempt}.json "
                                 f"does not match {tier}/findings/{key}.json's receipt_sha256")
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError as error:
                raise SystemExit(f"{folder}: cannot parse attempt receipt {tier}/attempts/{key}/{attempt}.json ({error})") from None
            if not isinstance(rec, dict):
                raise SystemExit(f"{folder}: attempt receipt {tier}/attempts/{key}/{attempt}.json is not a JSON object")
            return rec
        rec_path = run / tier / "receipts" / f"{key}.json"
        try:
            raw = rec_path.read_bytes()
        except FileNotFoundError:
            if missing_ok:
                return None
            raise SystemExit(f"{folder}: missing receipt {key}.json on the {tier} tier for a published review") from None
        except OSError as error:
            raise SystemExit(f"{folder}: cannot read receipt {tier}/receipts/{key}.json ({error})") from None
        if "receipt_sha256" in candidate:
            recorded_sha = candidate.get("receipt_sha256")
            if not isinstance(recorded_sha, str) or hashlib.sha256(raw).hexdigest() != recorded_sha:
                raise SystemExit(f"{folder}: receipt {key}.json on the {tier} tier "
                                 f"does not match {tier}/findings/{key}.json's receipt_sha256")
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError as error:
            raise SystemExit(f"{folder}: cannot parse receipt {tier}/receipts/{key}.json ({error})") from None
        if not isinstance(rec, dict):
            raise SystemExit(f"{folder}: receipt {tier}/receipts/{key}.json is not a JSON object")
        return rec
    if findings_dir.is_dir() or (isinstance(export, dict) and export.get("reviews_sha256") is not None):
        raise SystemExit(f"{folder}: missing published candidate {tier}/findings/{key}.json; "
                         f"refusing to fall back to {tier}/receipts/{key}.json")
    rec_path = run / tier / "receipts" / f"{key}.json"
    try:
        raw = rec_path.read_bytes()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise SystemExit(f"{folder}: missing receipt {key}.json on the {tier} tier for a published review") from None
    except OSError as error:
        raise SystemExit(f"{folder}: cannot read receipt {tier}/receipts/{key}.json ({error})") from None
    try:
        rec = json.loads(raw)
    except json.JSONDecodeError as error:
        raise SystemExit(f"{folder}: cannot parse receipt {tier}/receipts/{key}.json ({error})") from None
    if not isinstance(rec, dict):
        raise SystemExit(f"{folder}: receipt {tier}/receipts/{key}.json is not a JSON object")
    return rec

def receipt_usage(receipt, *, include_cache_write=False):
    """Return `(input, cached, output, reasoning)` tokens for one receipt (or
    `(input, cached, cache_write, output, reasoning)` when `include_cache_write=True`).

    Total `input` includes plain input, Claude cache writes and cache reads; `cached` counts
    cache reads only (`cache_read_input_tokens` for Claude, `cached_input_tokens` for Codex),
    keeping Claude `cache_creation_input_tokens` writes separate from cache reads.
    A multipass receipt sums top-level token counts into aggregate `model_usage` but keeps nested
    fields such as Claude `thinking_tokens` from its last pass only; read each pass when available."""
    passes = [p.get("model_usage") for p in receipt.get("passes") or [] if isinstance(p, dict) and p.get("model_usage")]
    inp = cached = cache_write = out = reasoning = 0
    for u in passes or [receipt.get("model_usage") or {}]:
        if "cache_creation_input_tokens" in u or "cache_read_input_tokens" in u:
            created = u.get("cache_creation_input_tokens") or 0
            read = u.get("cache_read_input_tokens") or 0
            inp += (u.get("input_tokens") or 0) + created + read
            cached += read
            cache_write += created
            reasoning += (u.get("output_tokens_details") or {}).get("thinking_tokens") or 0
        else:
            inp += u.get("input_tokens") or 0
            cached += u.get("cached_input_tokens") or 0
            reasoning += u.get("reasoning_output_tokens") or 0
        out += u.get("output_tokens") or 0
    if include_cache_write:
        return inp, cached, cache_write, out, reasoning
    return inp, cached, out, reasoning


def same_path(a, b):
    """Whether two paths match on complete path components: `config.ts` matches `src/config.ts`,
    and not `src/myconfig.ts`."""
    x, y = PurePosixPath(a).parts, PurePosixPath(b).parts
    x = x[1:] if x and x[0] == "/" else x
    y = y[1:] if y and y[0] == "/" else y
    if not x or not y:
        return False
    short, long = (x, y) if len(x) <= len(y) else (y, x)
    return long[-len(short):] == short


_INVALID_LIMIT = object()


def _receipt_limit(rec, tier, folder, *, strict=True):
    """Internal helper returning `_INVALID_LIMIT` on invalid/conflicting fields when `strict=False`."""
    val = rec.get("base_input_tokens")
    if val is not None and (type(val) is not int or val <= 0):
        if strict:
            raise SystemExit(f"{folder}: receipt records invalid base_input_tokens {val!r}")
        return _INVALID_LIMIT
    bench = rec.get("benchmark")
    bench_limit = bench.get("prompt_limit") if isinstance(bench, dict) else None
    if bench_limit is not None and (type(bench_limit) is not int or bench_limit <= 0):
        if strict:
            raise SystemExit(f"{folder}: receipt records invalid prompt_limit {bench_limit!r}")
        return _INVALID_LIMIT
    if val is not None and bench_limit is not None and val != bench_limit:
        if strict:
            raise SystemExit(f"{folder}: receipt records conflicting base_input_tokens {val} and prompt_limit {bench_limit}")
        return _INVALID_LIMIT
    if val is not None:
        return val
    if bench_limit is not None:
        return bench_limit
    if tier == "regular":
        found = []
        for field in ("max_input_tokens", "prompt_limit"):
            v = rec.get(field)
            if v is not None:
                if type(v) is not int or v <= 0:
                    if strict:
                        raise SystemExit(f"{folder}: receipt records invalid {field} {v!r}")
                    return _INVALID_LIMIT
                found.append((field, v))
        if len(found) == 2 and found[0][1] != found[1][1]:
            if strict:
                raise SystemExit(f"{folder}: receipt records conflicting {found[0][0]} {found[0][1]} and {found[1][0]} {found[1][1]}")
            return _INVALID_LIMIT
        if found:
            return found[0][1]
    return None


def receipt_limit(rec, tier, folder, *, strict=True):
    """Effective base prompt limit recorded on a receipt, or None if unrecorded.
    Reads `base_input_tokens` and `benchmark.prompt_limit` first on every tier, and falls back to
    top-level `max_input_tokens`/`prompt_limit` only on `regular` (where budget equals base limit;
    on `mid`/`max`, top-level `max_input_tokens` records the multiplied tier budget)."""
    val = _receipt_limit(rec, tier, folder, strict=strict)
    return None if val is _INVALID_LIMIT else val


def effective_limit(export, receipts, folder, tier, *, strict=True):
    """Resolve and verify a run's effective base prompt limit from `export.json` and its receipts.
    With `strict=True` (default, used by `limits.py`), invalid or conflicting limits exit; with
    `strict=False` (used by `compare.py` for tier labeling), invalid, ambiguous, or conflicting
    limits return None rather than fabricating a single limit."""
    exported = export.get("max_input_tokens")
    if exported is not None and (type(exported) is not int or exported <= 0):
        if strict:
            raise SystemExit(f"{folder}: export.json records invalid max_input_tokens {exported!r}")
        return None
    rec_limits = [_receipt_limit(r, tier, folder, strict=strict) for r in receipts.values()]
    if any(v is _INVALID_LIMIT for v in rec_limits):
        return None
    recorded = {v for v in rec_limits if v is not None}
    if len(recorded) > 1:
        if strict:
            raise SystemExit(f"{folder}: receipts record conflicting prompt limits {sorted(recorded)}")
        return None
    if recorded and any(v is None for v in rec_limits):
        if strict:
            raise SystemExit(f"{folder}: some receipts record prompt limit {next(iter(recorded))} while others record none")
        return None
    rec_limit = next(iter(recorded)) if recorded else None
    if exported is not None and rec_limit is not None and exported != rec_limit:
        if strict:
            raise SystemExit(f"{folder}: export.json records prompt limit {exported}, but receipts record {rec_limit}")
        return None
    return exported if exported is not None else rec_limit
