#!/usr/bin/env python3
"""Compare the Martian runs that share one manifest, one golden set and one judge.

    python3 compare.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS (default: the 2026-12-10 set), as the label
its table carries and the directory's name. The judge's folder is read from MARTIAN_JUDGE and the
tier from MARTIAN_TIER, with the values the 2026-12-10 runs used as the defaults. Every run is
expected to have been exported and judged by our own judge (`own_judge.py`).
"""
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


def load(folder):
    run = BASE / folder
    export = json.loads((run / "export.json").read_text())
    tool = export["tool"]
    evaluations = json.loads((run / f"scoring/results/{JUDGE}/evaluations.json").read_text())
    states, receipts = {}, {}
    for case in json.loads((run / "manifest.json").read_text()):
        key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
        url = f"https://github.com/{case['nwo']}/pull/{case['pr_number']}"
        states[url] = export["cases_by_key"][key]["state"]
        receipts[url] = json.loads((run / TIER / "receipts" / f"{key}.json").read_text())
    rows = {}
    for url, pr in evaluations.items():
        r = pr[tool]
        if r.get("skipped"):
            continue
        rows[url] = {"tp": {(url, t["golden_comment"]) for t in r["true_positives"]},
                     "fn": {(url, t["golden_comment"]) for t in r["false_negatives"]},
                     "fp": r["fp"], "candidates": r["total_candidates"], "errors": r.get("errors_count", 0)}
    scorer = scorer_of(run)
    return {"tool": tool, "rows": rows, "states": states, "receipts": receipts, "scorer": scorer,
            "categories": scorer._load_golden_categories(run / "scoring/results")}


data = {}
for label, folder in RUNS:
    if not (BASE / folder / "own-results.json").exists():
        raise SystemExit(f"{folder} has no own-results.json yet")
    data[label] = load(folder)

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
states = data[LABELS[0]]["states"]
for label in LABELS:
    assert data[label]["states"] == states, f"{label} has different case states"

print("## A. Headline: same judge, same 50 cases, same 173 golden comments")
print(f"{'reviewer':<12} {'profile':<8} {'TP':>4} {'FP':>4} {'FN':>4} {'P':>7} {'R':>7} {'F1':>7}  check")
for label, folder in RUNS:
    own = json.loads((BASE / folder / "own-results.json").read_text())
    for profile in ("strict", "core", "all"):
        tp, fn, fp, _ = tally(label, profile)
        p, r, f1 = prf(tp, fn, fp)
        o = own["profiles"][profile]
        same = (o["tp"], o["fp"], o["fn"]) == (tp, fp, fn)
        print(f"{label:<12} {profile:<8} {tp:>4} {fp:>4} {fn:>4} {p:>7.1%} {r:>7.1%} {f1:>7.1%}  {'ok' if same else 'MISMATCH'}")

print("\n## B. By review state")
for profile in ("strict", "all"):
    print(f"\n[{profile}]")
    print(f"{'state':<10} {'cases':>5} {'reviewer':<12} {'golden':>6} {'TP':>4} {'FN':>4} {'recall':>7} {'FP':>4} {'precision':>9}")
    for state in ("degraded", "reviewed"):
        urls = {u for u, s in states.items() if s == state}
        for label in LABELS:
            tp, fn, fp, _ = tally(label, profile, urls)
            p, _, _ = prf(tp, fn, fp)
            print(f"{state:<10} {len(urls):>5} {label:<12} {tp + fn:>6} {tp:>4} {fn:>4} {pct(tp, tp + fn):>7} {fp:>4} {p:>9.1%}")

print("\n## C. Golden comments found, by category")
total = Counter(category(g, data[LABELS[0]]) for g in universe[LABELS[0]])
print(f"{'category':<13} {'golden':>6} " + " ".join(f"{l:>13}" for l in LABELS))
for c in sorted(total, key=lambda c: (-total[c], c)):
    cells = []
    for label in LABELS:
        d = data[label]
        n = sum(category(g, d) == c for row in d["rows"].values() for g in row["tp"])
        cells.append(f"{n:>5} {pct(n, total[c]):>6}")
    print(f"{c or '(none)':<13} {total[c]:>6} " + " ".join(f"{x:>13}" for x in cells))

print("\n## D. Who finds which golden comments (strict profile)")
sets = {label: {g for row in data[label]["rows"].values() for g in row["tp"] if in_profile(g, "strict", data[label])} for label in LABELS}
missed = {g for row in data[LABELS[0]]["rows"].values() for g in row["fn"] if in_profile(g, "strict", data[LABELS[0]])}
inplay = set().union(*sets.values()) | missed
print(f"strict golden comments in play: {len(inplay)}")
for size in range(len(LABELS), 0, -1):
    for members in combinations(LABELS, size):
        want = set(members)
        n = sum(1 for g in inplay if {l for l in LABELS if g in sets[l]} == want)
        print(f"  {'+'.join(members):<40} {n:>3}")
union = set().union(*sets.values())
print(f"  {'found by none':<22} {len(inplay - union):>3}")
fps = {label: sum(row["fp"] for row in data[label]["rows"].values()) for label in LABELS}
print(f"  any-of-three strict recall: {len(union)}/{len(inplay)} = {pct(len(union), len(inplay))}; "
      f"it would also carry their false positives added together ({' + '.join(str(fps[l]) for l in LABELS)})")

print("\n## E. Tokens and time per review (from the receipts)")
print("   Each CLI reports usage in its own shape: Claude splits input into plain, cache-write and cache-read; Codex reports input with a cached part.")
print(f"{'reviewer':<12} {'input':>11} {'cached':>11} {'output':>9} {'thinking':>9} {'calls':>6} {'elapsed':>9} {'median s':>9}")
for label in LABELS:
    rec = list(data[label]["receipts"].values())
    rows = []
    for r in rec:
        u = r.get("model_usage") or {}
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
    print(f"{label:<12} {inp:>11,} {cached:>11,} {out:>9,} {thinking:>9,} {calls:>6} {sum(secs):>8.0f}s {statistics.median(secs):>8.1f}s")

print("\n## F. Degradation")
for label in LABELS:
    rec = list(data[label]["receipts"].values())
    dropped = [len(r.get("degraded") or []) for r in rec]
    skipped = sum((r.get("coverage") or {}).get("skipped", 0) for r in rec)
    changed = sum((r.get("coverage") or {}).get("changed", 0) for r in rec)
    limit = statistics.median(r.get("max_input_tokens", 0) for r in rec)
    print(f"{label:<12} prompt limit {limit:.0f} tokens; {sum(1 for x in dropped if x)} cases with files left out "
          f"({sum(dropped)} files); {skipped} of {changed} changed files never shown")
