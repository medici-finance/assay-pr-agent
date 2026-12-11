"""Cluster bootstrap of the strict-profile F1 differences over the frozen roster's PRs.

    python3 bootstrap.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS as `label=directory`. MARTIAN_JUDGE names
the judge's folder. Categories are the benchmark's own, read from the pinned checkout. Every run is
checked against its frozen manifest so missing or skipped pull requests, or runs frozen on different
base or head revisions, are refused rather than reported as a full-roster interval.
"""
import json
import os
import random
import sys
from pathlib import Path

BASE = Path(os.environ.get("MARTIAN_RUNS", "/private/tmp/assay-martian-20261209/martian/.benchmark-runs"))
RUNS = [tuple(argument.split("=", 1)) for argument in os.sys.argv[1:]] or [
    ("Sonnet 5.5", "martian-50"), ("Opus", "martian-50-opus"), ("Sol 6.2", "martian-50-sol")]
JUDGE = os.environ.get("MARTIAN_JUDGE", "claude-sonnet-5-5")
LABELS = [l for l, _ in RUNS]
STRICT = {"bug", "security", "concurrency", "data", "api"}


def roster_of(folder):
    """Each case's frozen (base, head) revisions by pull request URL, from `manifest.json`."""
    run = BASE / folder
    roster = {}
    for case in json.loads((run / "manifest.json").read_text()):
        url = f"https://github.com/{case['nwo']}/pull/{case['pr_number']}"
        if not case.get("base") or not case.get("head"):
            sys.exit(f"{folder}: manifest.json records no base or head revision for {url}")
        roster[url] = (case["base"], case["head"])
    if not roster:
        sys.exit(f"{folder}: manifest.json holds no cases")
    return roster


def per_pr(folder, roster):
    """(strict TP, FP, strict FN) for each PR in `roster`, under the benchmark's own profile rule."""
    run = BASE / folder
    tool = json.loads((run / "export.json").read_text())["tool"]
    cats = {}
    for f in (run / "martian/offline/golden_comments").glob("*.json"):
        for entry in json.loads(f.read_text()):
            for gc in entry.get("comments", []):
                cats[gc["comment"]] = gc.get("category", "")
    out = {}
    for url, pr in json.loads((run / f"scoring/results/{JUDGE}/evaluations.json").read_text()).items():
        if tool not in pr:
            continue
        r = pr[tool]
        if r.get("skipped"):
            continue
        tp = sum(cats.get(t["golden_comment"], t.get("category")) in STRICT for t in r["true_positives"])
        fn = sum(cats.get(t["golden_comment"], t.get("category")) in STRICT for t in r["false_negatives"])
        out[url] = (tp, r["fp"], fn)
    if set(out) != set(roster):
        missing = len(set(roster) - set(out))
        extra = len(set(out) - set(roster))
        sys.exit(f"{folder}: {JUDGE} judged {len(out)} of {len(roster)} pull requests in the frozen roster "
                 f"({missing} missing, {extra} unexpected); judge every pull request before bootstrapping")
    return out


rosters = {label: roster_of(folder) for label, folder in RUNS}
base_roster = rosters[LABELS[0]]
for label in LABELS[1:]:
    if rosters[label] != base_roster:
        sys.exit(f"{label} froze different pull requests or revisions than {LABELS[0]}; only runs on the same frozen "
                 "roster can be bootstrapped together")
data = {label: per_pr(folder, rosters[label]) for label, folder in RUNS}
urls = sorted(base_roster)


def f1(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return 2 * p * r / (p + r) if p + r else 0.0


def score(label, sample):
    tp, fp, fn = (sum(data[label][u][i] for u in sample) for i in range(3))
    return f1(tp, fp, fn), tp / (tp + fn) if tp + fn else 0.0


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
    print(f"  {label:<11} F1 {point_f1:.1%} [{interval(f1s)[0]:.1%}, {interval(f1s)[1]:.1%}]   recall {point_r:.1%} [{interval(rs)[0]:.1%}, {interval(rs)[1]:.1%}]")
for i, a in enumerate(LABELS):
    for b in LABELS[i + 1:]:
        d = [score(a, s)[0] - score(b, s)[0] for s in samples]
        lo, hi = interval(d)
        point = score(a, urls)[0] - score(b, urls)[0]
        print(f"  F1 {a} minus {b}: {point:+.1%} [{lo:+.1%}, {hi:+.1%}] {'excludes zero' if lo > 0 or hi < 0 else 'includes zero'}")
        share = sum(x > 0 for x in d) / len(d)
        print(f"      share of resamples with {a} ahead: {share:.1%}")
