"""Shared provenance, label, roster, report-pair and file-path checks for the Martian analysis scripts."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

REPORT_GEN_RE = re.compile(r"^Report generation: `([0-9a-f]{64})`$", re.M)
# Longest extensions come first and must end where the filename does, so `component.tsx` is not read
# as `component.ts` and `component.pyx` is not read as `component.py`.
FILE_PATH_RE = re.compile(
    r"[\w./-]+\.(?:svelte|swift|scala|yaml|java|json|scss|tsx|jsx|yml|php|vue|sql|css|es6|sh|md|py|ts|js|go|rs|cs|kt|rb)(?!\w)"
)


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


def verify_judgments(run, folder, judge, export, evaluations, roster):
    """Verify judgment provenance and full frozen-roster coverage against the current export:
    `benchmark_data.json` matches `export.json`'s `data_sha256`, every frozen case is exported and
    non-skipped in `evaluations.json`, `judged.json` (or `candidates.json` for older runs) matches
    the current export's candidate comments, `judge.json` (when present) matches `judge`, and each
    case's `total_candidates` matches the current export."""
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
    judge_dir = run / f"scoring/results/{judge}"
    judge_meta = judge_dir / "judge.json"
    if judge_meta.exists():
        recorded_model = json.loads(judge_meta.read_text()).get("model")
        if not isinstance(recorded_model, str) or recorded_model.replace("/", "_") != judge:
            raise SystemExit(f"{folder}: {judge}/judge.json records model {recorded_model!r}, not {judge}")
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
    return bd


def verify_report_pair(json_path, md_path, folder, report):
    """When a report JSON or its companion Markdown records a `report_generation`, require both
    files to exist and carry the exact same generation."""
    json_path, md_path = Path(json_path), Path(md_path)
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
