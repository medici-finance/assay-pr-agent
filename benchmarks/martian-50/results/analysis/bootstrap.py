"""Cluster bootstrap of the strict-profile F1 differences over the frozen roster's PRs.

    python3 bootstrap.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS as `label=directory` (distinct labels).
MARTIAN_JUDGE names the judge's folder. Categories are the benchmark's own, read from the pinned
checkout. Every run is checked against its frozen manifest and current export provenance so missing
or skipped pull requests, stale judgments, or runs frozen on different base or head revisions are
refused rather than reported as a full-roster interval.
"""
import json
import os
import random
import sys
from pathlib import Path

from checks import load_verified_judgments, parse_labeled_args, validate_judge_name, verify_matching_benchmark, verify_matching_provenance

BASE = Path(os.environ.get("MARTIAN_RUNS", "/private/tmp/assay-martian-20261209/martian/.benchmark-runs"))
RUNS = parse_labeled_args(
    os.sys.argv[1:],
    defaults=[("Sonnet 5.5", "martian-50"), ("Opus", "martian-50-opus"), ("Sol 6.2", "martian-50-sol")],
    kind="label",
)
JUDGE = validate_judge_name(os.environ.get("MARTIAN_JUDGE", "claude-sonnet-5-5"))
LABELS = [l for l, _ in RUNS]
STRICT = {"bug", "security", "concurrency", "data", "api"}


def per_pr(folder):
    """(strict TP, FP, strict FN) for each PR, after validating manifest, live reviews, frozen
    benchmark digests and judgment provenance under shared judge and publication locks."""
    run = BASE / folder
    snap = load_verified_judgments(run, folder, JUDGE, require_claude=False)
    export, evaluations, provenance = snap["export"], snap["evaluations"], snap["provenance"]
    revisions, benchmark = snap["revisions"], snap["benchmark"]
    tool = export["tool"]
    cats = {}
    for f in (run / "martian/offline/golden_comments").glob("*.json"):
        for entry in json.loads(f.read_text()):
            for gc in entry.get("comments", []):
                cats[gc["comment"]] = gc.get("category", "")
    out, strict_golden = {}, set()
    for url, pr in evaluations.items():
        if tool not in pr:
            continue
        r = pr[tool]
        if r.get("skipped"):
            continue
        tps = [(url, t["golden_comment"]) for t in r["true_positives"]
               if cats.get(t["golden_comment"], t.get("category")) in STRICT]
        fns = [(url, f["golden_comment"]) for f in r["false_negatives"]
               if cats.get(f["golden_comment"], f.get("category")) in STRICT]
        strict_golden.update(tps)
        strict_golden.update(fns)
        out[url] = (len(tps), r["fp"], len(fns))
    return out, strict_golden, provenance, revisions, benchmark


loaded = {label: per_pr(folder) for label, folder in RUNS}
base_roster = loaded[LABELS[0]][3]
for label in LABELS[1:]:
    if loaded[label][3] != base_roster:
        sys.exit(f"{label} froze different pull requests or revisions than {LABELS[0]}; only runs on the same frozen "
                 "roster can be bootstrapped together")
verify_matching_provenance([(label, loaded[label][2]) for label in LABELS])
data = {label: row[0] for label, row in loaded.items()}
base_golden = loaded[LABELS[0]][1]
for label in LABELS[1:]:
    if loaded[label][1] != base_golden:
        sys.exit(f"{label} judged different strict golden comments than {LABELS[0]}; only runs on the same golden "
                 "comments can be bootstrapped together")
verify_matching_benchmark([(label, loaded[label][4]) for label in LABELS])
urls = sorted(base_roster)


def f1(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return (2 * p * r / (p + r) if p + r else 0.0), r


def score(label, sample):
    tp = fp = fn = 0
    for u in sample:
        a, b, c = data[label][u]
        tp += a
        fp += b
        fn += c
    return f1(tp, fp, fn)


def interval(values, lo=0.025, hi=0.975):
    values = sorted(values)
    return values[int(lo * len(values))], values[int(hi * len(values)) - 1]


random.seed(20261210)
samples = [[random.choice(urls) for _ in urls] for _ in range(10000)]
print(f"Strict profile, 95% cluster-bootstrap intervals over the {len(urls)} PRs (10,000 resamples):")
for label in LABELS:
    point_f1, point_r = score(label, urls)
    f1s = [score(label, s)[0] for s in samples]
    rs = [score(label, s)[1] for s in samples]
    print(f"  {label:<12}  F1 {point_f1:5.1%} [{interval(f1s)[0]:5.1%}, {interval(f1s)[1]:5.1%}]   "
          f"R {point_r:5.1%} [{interval(rs)[0]:5.1%}, {interval(rs)[1]:5.1%}]")

print("\nPairwise F1 differences (percentage points, 95% CI; excludes zero -> *):")
for i, a in enumerate(LABELS):
    for b in LABELS[i + 1:]:
        diff = (score(a, urls)[0] - score(b, urls)[0]) * 100
        diffs = [(score(a, s)[0] - score(b, s)[0]) * 100 for s in samples]
        lo, hi = interval(diffs)
        mark = " *" if lo > 0 or hi < 0 else ""
        print(f"  {a:<11} - {b:<11}  {diff:+5.1f}  [{lo:+5.1f}, {hi:+5.1f}]{mark}")
