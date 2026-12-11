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
# Longest extensions come first and must end where the filename does, so `component.tsx` is not read
# as `component.ts` and `component.pyx` is not read as `component.py`.
FILE_PATH_RE = re.compile(
    r"[\w./-]+\.(?:svelte|swift|scala|yaml|java|json|scss|tsx|jsx|yml|php|vue|sql|css|es6|sh|md|py|ts|js|go|rs|cs|kt|rb)(?!\w)"
)
SCORING_LOCK = "scoring.lock"
RESULTS_LOCK = "results.lock"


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


def validate_judge_name(judge):
    """Refuse reserved, hidden or path-traversing MARTIAN_JUDGE folder names."""
    if not isinstance(judge, str) or not re.fullmatch(r"[\w.\-\[\]]+", judge) or judge in (".", "..") or judge.startswith("."):
        raise SystemExit(f"invalid MARTIAN_JUDGE folder name {judge!r}: cannot be hidden, reserved or contain path separators")
    return judge


def roster_of(run, folder):
    """Each case's frozen `(base, head)` revisions by pull request URL, from `manifest.json`."""
    roster = {}
    for case in json.loads((Path(run) / "manifest.json").read_text()):
        url = f"https://github.com/{case['nwo']}/pull/{case['pr_number']}"
        if not case.get("base") or not case.get("head"):
            raise SystemExit(f"{folder}: manifest.json records no base or head revision for {url}")
        roster[url] = (case["base"], case["head"])
    if not roster:
        raise SystemExit(f"{folder}: manifest.json holds no cases")
    return roster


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


def verify_judgments(run, folder, judge, export, evaluations, roster, *, require_claude=False):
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
    provenance = _judge_provenance(run, folder, judge, tool, require_claude=require_claude)
    judge_dir = run / f"scoring/results/{judge}"
    judged_urls = {url for url, pr in evaluations.items() if tool in pr and not pr[tool].get("skipped")}
    if judged_urls != set(bd):
        missing = len(set(bd) - judged_urls)
        extra = len(judged_urls - set(bd))
        raise SystemExit(f"{folder}: {judge}'s evaluations cover {len(judged_urls)} of {len(bd)} exported cases "
                         f"({len(roster)} in manifest; {missing} missing, {extra} unexpected); judge the current export with own_judge.py")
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
    return bd, provenance


def load_verified_judgments(run, folder, judge, roster, *, require_claude=False, load_own_report=False):
    """Read `export.json`, `benchmark_data.json`, `evaluations.json`, judge provenance files, and
    (optionally) `own-results.{json,md}` together under shared judge and publication locks
    (`scoring.lock` before `results.lock`, matching writers' lock order) so concurrent rejudging,
    exporting, or report switching cannot split the read across generations."""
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
        if load_own_report and own.get("tool") != export["tool"]:
            raise SystemExit(f"{folder}: own-results.json records tool {own.get('tool')!r}, not {export['tool']!r}; "
                             "rescore with own_judge.py")
        evaluations = json.loads((judge_dir / "evaluations.json").read_text())
        bd, provenance = verify_judgments(run, folder, judge, export, evaluations, roster, require_claude=require_claude)
        if load_own_report and (own.get("judge") or {}).get("model") != provenance[1]:
            raise SystemExit(f"{folder}: own-results.json records judge model {(own.get('judge') or {}).get('model')!r}, "
                             f"not {provenance[1]!r}; rescore with own_judge.py")
        return {"export": export, "evaluations": evaluations, "benchmark_data": bd, "provenance": provenance, "own": own}


def reviewer_of(run, folder, receipts):
    """Return the verified `(provider, model)` reviewer identity for a run, checking `freeze.json`,
    `reviewer.json`, and receipt metadata against one another whenever present."""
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
    rec_providers = {(r.get("benchmark") or {}).get("provider") for r in receipts.values()}
    rec_providers.discard(None)
    if len(rec_providers) > 1:
        raise SystemExit(f"{folder}: receipts record multiple reviewer providers: {sorted(rec_providers)}")
    if found:
        identity = found[0][1]
        if rec_models and next(iter(rec_models)) != identity[1]:
            raise SystemExit(f"{folder}: receipts record reviewer model {next(iter(rec_models))!r}, "
                             f"not {found[0][0]}'s {identity[1]!r}")
        return identity
    if rec_models:
        return (next(iter(rec_providers)) if rec_providers else None, next(iter(rec_models)))
    raise SystemExit(f"{folder}: no reviewer identity found in freeze.json, reviewer.json or receipts")


def format_reviewer(identity):
    provider, model = identity
    return f"{provider}/{model}" if provider else str(model)


def named_paths(text):
    """File paths named in a golden comment, matched by complete known extensions."""
    return set(FILE_PATH_RE.findall(text))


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
