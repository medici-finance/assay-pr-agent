#!/usr/bin/env python3
"""Compare the Martian runs that share one manifest, one golden set and one judge.

    python3 compare.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS (default: the 2026-12-10 set), as the label
its table carries and the directory's name. The judge's folder is read from MARTIAN_JUDGE, and each
run's own judge's report is read from that folder first, falling back to the run's root only where the
judge's folder holds none; either copy's recorded judge model must match MARTIAN_JUDGE. Judgment
provenance is checked against the current export before anything is reported. Each
run's tier is read from its `export.json`, where an export records it, and else from MARTIAN_TIER;
the defaults are the values the 2026-12-10 runs used. Every run is expected to have been exported
and judged by our own judge (`own_judge.py`), and the runs of one comparison to share one manifest.
"""
import collections
import hashlib
import importlib.util
from itertools import combinations
import json
import os
import statistics
from collections import Counter
from pathlib import Path

BASE = Path(os.environ.get("MARTIAN_RUNS", "/private/tmp/assay-martian-20261209/martian/.benchmark-runs"))
RUNS = [tuple(argument.split("=", 1)) for argument in os.sys.argv[1:]] or [
    ("Sonnet 5.5", "martian-50"), ("Opus", "martian-50-opus"), ("Sol 6.2", "martian-50-sol")]
JUDGE = os.environ.get("MARTIAN_JUDGE", "claude-sonnet-5-5")
TIER = os.environ.get("MARTIAN_TIER", "regular")
LABELS = [label for label, _ in RUNS]


def scorer_of(run):
    spec = importlib.util.spec_from_file_location("sp", run / "martian/offline/analysis/score_profiles.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pct(a, b):
    return f"{a / b:.1%}" if b else "-"


def own_results(folder):
    """The selected judge's report, as `own_judge.py` writes it: preferred in the judge's folder under
    `scoring/results/<JUDGE>/`, falling back to the run's root only where that folder holds none.
    Either copy's recorded `judge.model` must normalize to MARTIAN_JUDGE, so another subscription
    judge's root report is never checked against this judge's evaluations."""
    own, root = BASE / folder / f"scoring/results/{JUDGE}/own-results.json", BASE / folder / "own-results.json"
    for path in (own, root):
        if not path.exists():
            continue
        report = json.loads(path.read_text())
        model = (report.get("judge") or {}).get("model")
        if not isinstance(model, str) or model.replace("/", "_") != JUDGE:
            raise SystemExit(f"{folder}: {path.relative_to(BASE / folder)} records judge {model!r}, not {JUDGE}; "
                             "rescore this judge with own_judge.py")
        return report
    raise SystemExit(f"{folder} has no own-results.json in the {JUDGE} folder under scoring/results or at its root; judge it "
                     "with own_judge.py")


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


def load(folder, own):
    run = BASE / folder
    export = json.loads((run / "export.json").read_text())
    tier = export.get("tier") or TIER
    tool = export["tool"]
    if own.get("tool") != tool:
        raise SystemExit(f"{folder}: own-results.json records tool {own.get('tool')!r}, not {tool!r}; rescore with own_judge.py")
    bd_path = run / "scoring/results/benchmark_data.json"
    if not bd_path.exists():
        raise SystemExit(f"{folder}: missing scoring/results/benchmark_data.json; run export.py before comparing")
    bd_bytes = bd_path.read_bytes()
    if export.get("data_sha256") != hashlib.sha256(bd_bytes).hexdigest():
        raise SystemExit(f"{folder}: scoring/results/benchmark_data.json does not match export.json's data_sha256; "
                         "run export.py again")
    bd = json.loads(bd_bytes)
    expected_cand = candidates_of(bd, tool)
    expected_digests = candidate_digests_of(expected_cand)
    judge_dir = run / f"scoring/results/{JUDGE}"
    evaluations = json.loads((judge_dir / "evaluations.json").read_text())
    states, receipts, revisions = {}, {}, {}
    for case in json.loads((run / "manifest.json").read_text()):
        key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
        url = f"https://github.com/{case['nwo']}/pull/{case['pr_number']}"
        if not case.get("base") or not case.get("head"):
            raise SystemExit(f"{folder}: manifest.json records no base or head revision for {url}")
        revisions[url] = (case["base"], case["head"])
        states[url] = export["cases_by_key"][key]["state"]
        receipts[url] = json.loads((run / tier / "receipts" / f"{key}.json").read_text())
    rows = {}
    for url, pr in evaluations.items():
        if tool not in pr:
            continue
        r = pr[tool]
        if r.get("skipped"):
            continue
        rows[url] = {"tp": {(url, t["golden_comment"]) for t in r["true_positives"]},
                     "fn": {(url, f["golden_comment"]) for f in r["false_negatives"]},
                     "fp": r["fp"], "candidates": r["total_candidates"], "errors": r.get("errors_count", 0)}
    # Validate judgment provenance against the current export: every exported case must be judged,
    # and the judged candidates must match the current export's candidates (via judged.json where
    # present, or via candidates.json for older runs written before judged.json existed).
    if set(bd) != set(states) or set(rows) != set(bd):
        raise SystemExit(f"{folder}: {JUDGE}'s evaluations cover {len(rows)} of {len(bd)} exported cases "
                         f"({len(states)} in manifest); judge the current export with own_judge.py")
    judged_path = judge_dir / "judged.json"
    cand_path = judge_dir / "candidates.json"
    if judged_path.exists():
        saved = json.loads(judged_path.read_text())
        stale = [u for u in bd if saved.get(u) != expected_digests[u]]
        if stale:
            raise SystemExit(f"{folder}: {JUDGE} judged {len(stale)} case(s) for another export than the current one; "
                             "judge it again with own_judge.py")
        if cand_path.exists() and json.loads(cand_path.read_text()) != expected_cand:
            raise SystemExit(f"{folder}: {JUDGE}'s candidates.json does not match the current export; "
                             "judge it again with own_judge.py")
    else:
        if not cand_path.exists() or json.loads(cand_path.read_text()) != expected_cand:
            raise SystemExit(f"{folder}: {JUDGE} has no judged.json and its candidates.json does not match the current export; "
                             "judge it again with own_judge.py")
    mismatched = [u for u in bd if rows[u]["candidates"] != len(expected_cand[u][tool])]
    if mismatched:
        raise SystemExit(f"{folder}: {JUDGE}'s evaluations count other candidates than the current export on "
                         f"{len(mismatched)} case(s); judge it again with own_judge.py")
    if own.get("cases") != len(rows) or own.get("unjudged", 0) != 0:
        raise SystemExit(f"{folder}: own-results.json reports {own.get('cases')} cases ({own.get('unjudged')} unjudged) "
                         f"where the current export has {len(rows)}; rescore with own_judge.py")
    scorer = scorer_of(run)
    # Every review of a case the run started, as its attempt record says it ended: a review refused
    # before a later one was published is among them, where the receipts hold only the published one.
    attempts = collections.Counter()
    for path in (run / tier / "attempts").glob("*/*.json"):
        state = json.loads(path.read_text()).get("state")
        attempts["published" if state in ("reviewed", "degraded") else "refused: " + str(state)] += 1
    return {"tool": tool, "rows": rows, "states": states, "receipts": receipts, "revisions": revisions, "scorer": scorer,
            "export": export, "attempts": attempts, "own": own,
            "categories": scorer._load_golden_categories(run / "martian/offline/results")}


data = {}
for label, folder in RUNS:
    own = own_results(folder)
    data[label] = load(folder, own)

PROFILES = data[LABELS[0]]["scorer"].PROFILE_CATEGORIES


def category(gid, d):
    return d["categories"].get(gid[1], "")


def in_profile(gid, profile, d):
    return category(gid, d) in PROFILES[profile]


def tally(label, profile, urls=None):
    d = data[label]
    tp = fn = fp = cand = 0
    for url, row in d["rows"].items():
        if urls is not None and url not in urls:
            continue
        tp += sum(in_profile(g, profile, d) for g in row["tp"])
        fn += sum(in_profile(g, profile, d) for g in row["fn"])
        fp += row["fp"]
        cand += row["candidates"]
    return tp, fn, fp, cand


def prf(tp, fn, fp):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


universe = {label: set().union(*(row["tp"] | row["fn"] for row in data[label]["rows"].values())) for label in LABELS}
assert all(universe[label] == universe[LABELS[0]] for label in LABELS), "the runs do not judge the same golden comments"
# The cases are the same in every run; which of them a run left files out of is its own, and is read
# per run below.
states = data[LABELS[0]]["states"]
revisions = data[LABELS[0]]["revisions"]
for label in LABELS:
    assert set(data[label]["states"]) == set(states), f"{label} reviews other cases"
    if data[label]["revisions"] != revisions:
        raise SystemExit(f"{label} froze different base or head revisions than {LABELS[0]}; only runs on the same frozen "
                         "revisions can be compared.")

def cut(label):
    """The cases whose prompt left files out of the change."""
    return sum(1 for r in data[label]["receipts"].values() if r.get("degraded"))


def unverified(label):
    """The cases, on a tier with a verification pass, whose findings were published without it."""
    return sum(1 for r in data[label]["receipts"].values() if (r.get("verification") or {}).get("state") == "unavailable")


def tier_of(label):
    e = data[label]["export"]
    if "tier" in e:
        limit = e.get("max_input_tokens")
        return f"{e['tier']}" + (f" at {limit:,}" if limit else "")
    return f"{TIER} at 6,000"


print("## A. Headline: same judge, same 50 cases, same 173 golden comments")
print(f"{'reviewer':<22} {'tier':<18} {'profile':<8} {'TP':>4} {'FP':>4} {'FN':>4} {'P':>7} {'R':>7} {'F1':>7} {'comments':>8}  check")
for label, folder in RUNS:
    own = data[label]["own"]
    for profile in ("strict", "core", "all"):
        tp, fn, fp, _ = tally(label, profile)
        p, r, f1 = prf(tp, fn, fp)
        o = own["profiles"][profile]
        same = (o["tp"], o["fp"], o["fn"]) == (tp, fp, fn)
        comments = own.get("export", {}).get("comments", data[label]["export"].get("comments", ""))
        print(f"{label:<22} {tier_of(label):<18} {profile:<8} {tp:>4} {fp:>4} {fn:>4} {p:>7.1%} {r:>7.1%} {f1:>7.1%} {str(comments):>8}  {'ok' if same else 'MISMATCH'}")

print("\n## B. By review state")
for profile in ("strict", "all"):
    print(f"\n[{profile}]")
    print(f"{'state':<10} {'cases':>5} {'reviewer':<22} {'golden':>6} {'TP':>4} {'FN':>4} {'recall':>7} {'FP':>4} {'precision':>9}")
    for state in ("degraded", "reviewed"):
        for label in LABELS:
            urls = {u for u, s in data[label]["states"].items() if s == state}
            tp, fn, fp, _ = tally(label, profile, urls)
            p, _, _ = prf(tp, fn, fp)
            print(f"{state:<10} {len(urls):>5} {label:<22} {tp + fn:>6} {tp:>4} {fn:>4} {pct(tp, tp + fn):>7} {fp:>4} {p:>9.1%}")
# A review is `degraded` when files were left out of its prompt, and on a tier with a verification pass also
# when that pass failed and its findings were published without it. The first lowers what the reviewer saw.
verified_here = any(unverified(label) for label in LABELS)
print("\n   What made a review `degraded`: files left out of its prompt"
      + ("; on a tier with a verification pass, findings published without it." if verified_here else "."))
for label in LABELS:
    line = f"   {label:<22} {cut(label)} with files left out"
    print(line + (f"; {unverified(label)} with findings published unverified" if verified_here else ""))

print("\n## C. Golden comments found, by category")
total = Counter(category(g, data[LABELS[0]]) for g in universe[LABELS[0]])
WIDTH = max(13, max(len(l) for l in LABELS) + 2)
print(f"{'category':<13} {'golden':>6} " + " ".join(f"{l:>{WIDTH}}" for l in LABELS))
for c in sorted(total, key=lambda c: (-total[c], c)):
    cells = []
    for label in LABELS:
        d = data[label]
        n = sum(category(g, d) == c for row in d["rows"].values() for g in row["tp"])
        cells.append(f"{n:>5} {pct(n, total[c]):>6}")
    print(f"{c or '(none)':<13} {total[c]:>6} " + " ".join(f"{x:>{WIDTH}}" for x in cells))

print("\n## D. Who finds which golden comments (strict profile)")
sets = {label: {g for row in data[label]["rows"].values() for g in row["tp"] if in_profile(g, "strict", data[label])} for label in LABELS}
missed = {g for row in data[LABELS[0]]["rows"].values() for g in row["fn"] if in_profile(g, "strict", data[LABELS[0]])}
inplay = set().union(*sets.values()) | missed
print(f"strict golden comments in play: {len(inplay)}")
for size in (range(len(LABELS), 0, -1) if len(LABELS) <= 4 else ()):
    for members in combinations(LABELS, size):
        want = set(members)
        n = sum(1 for g in inplay if {l for l in LABELS if g in sets[l]} == want)
        print(f"  {'+'.join(members):<40} {n:>3}")
union = set().union(*sets.values())
print(f"  {'found by none':<22} {len(inplay - union):>3}")
fps = {label: sum(row["fp"] for row in data[label]["rows"].values()) for label in LABELS}
print(f"  any of the {len(LABELS)} reviewers: {len(union)}/{len(inplay)} = {pct(len(union), len(inplay))} strict recall; "
      f"it would also carry their false positives added together ({' + '.join(str(fps[l]) for l in LABELS)})")

print("\n## E. Tokens and time per review (from the receipts)")
print("   Each CLI reports usage in its own shape: Claude splits input into plain, cache-write and cache-read; Codex reports input with a cached part.")
print(f"{'reviewer':<22} {'input':>11} {'cached':>11} {'output':>9} {'thinking':>9} {'calls':>6} {'elapsed':>9} {'median s':>9}")
for label in LABELS:
    rec = list(data[label]["receipts"].values())
    rows = []
    for r in rec:
        # A receipt of more than one pass sums its passes' token counts but keeps the nested ones, such as
        # thinking, of its last pass only; so the passes are read where the receipt holds them.
        passes = [x.get("model_usage") for x in r.get("passes") or [] if x.get("model_usage")]
        for u in passes or [r.get("model_usage") or {}]:
            if "cache_creation_input_tokens" in u or "cache_read_input_tokens" in u:
                total = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                cached = u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
                thinking = (u.get("output_tokens_details") or {}).get("thinking_tokens", 0)
            else:
                total, cached, thinking = u.get("input_tokens", 0), u.get("cached_input_tokens", 0), u.get("reasoning_output_tokens", 0)
            rows.append((total, cached, u.get("output_tokens", 0), thinking))
    inp, cached, out, thinking = (sum(x[i] for x in rows) for i in range(4))
    calls = sum(r.get("model_invocations", 0) for r in rec)
    secs = [(r.get("benchmark") or {}).get("elapsed_seconds") for r in rec]
    secs = [s for s in secs if s is not None]
    print(f"{label:<22} {inp:>11,} {cached:>11,} {out:>9,} {thinking:>9,} {calls:>6} {sum(secs):>8.0f}s {statistics.median(secs):>8.1f}s")

print("\n## F. Degradation")
print("   The prompt limit is the run's; a higher tier spends a budget that is a multiple of it.")
for label in LABELS:
    rec = list(data[label]["receipts"].values())
    dropped = [len(r.get("degraded") or []) for r in rec]
    skipped = sum((r.get("coverage") or {}).get("skipped", 0) for r in rec)
    changed = sum((r.get("coverage") or {}).get("changed", 0) for r in rec)
    limit = statistics.median(r.get("base_input_tokens") or r.get("max_input_tokens") or 6000 for r in rec)
    budget = statistics.median(r.get("max_input_tokens") or limit for r in rec)
    n = sum(1 for x in dropped if x)
    print(f"{label:<22} prompt limit {limit:,.0f} tokens (budget {budget:,.0f}); {n} case{'s' if n != 1 else ''} with files left out "
          f"({sum(dropped)} files); {skipped} of {changed} changed files never shown")

print("\n## G. Reviews started, and those refused before one was published")
print("   An attempt record is written for every review a run started. A refused one ends the run, which is resumed past the cases it published.")
print(f"{'reviewer':<22} {'attempts':>8}  how they ended")
for label in LABELS:
    attempts = data[label]["attempts"]
    print(f"{label:<22} {sum(attempts.values()):>8}  " + "; ".join(f"{n} {k}" for k, n in sorted(attempts.items(), key=lambda kv: -kv[1])))
