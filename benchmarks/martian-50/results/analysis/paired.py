"""Paired checks across the runs: identical inputs, and whether recall differences are more than noise.

    python3 paired.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS as `label=directory`; the first is the one
the others are compared with. MARTIAN_JUDGE and MARTIAN_TIER name the judge's folder and the tier.
Recall is tested by pull request (`by_pr.py`), since a pull request's golden comments share a review.
"""
import json
import os
from pathlib import Path

from by_pr import by_pull_request

BASE = Path(os.environ.get("MARTIAN_RUNS", "/private/tmp/assay-martian-20261209/martian/.benchmark-runs"))
RUNS = [tuple(argument.split("=", 1)) for argument in os.sys.argv[1:]] or [
    ("Sonnet 5.5", "martian-50"), ("Opus", "martian-50-opus"), ("Sol 6.2", "martian-50-sol")]
JUDGE = os.environ.get("MARTIAN_JUDGE", "claude-sonnet-5-5")
TIER = os.environ.get("MARTIAN_TIER", "regular")
STRICT = {"bug", "security", "concurrency", "data", "api"}


def receipts(folder):
    return {p.name: json.loads(p.read_text()) for p in sorted((BASE / folder / TIER / "receipts").glob("*.json"))}


def categories(folder):
    lookup = {}
    # The benchmark's own golden comments, as the run's reports read their categories.
    for f in (BASE / folder / "martian/offline/golden_comments").glob("*.json"):
        for entry in json.loads(f.read_text()):
            for gc in entry.get("comments", []):
                lookup[gc["comment"]] = gc.get("category", "")
    return lookup


def found(folder):
    tool = json.loads((BASE / folder / "export.json").read_text())["tool"]
    cats = categories(folder)
    hit = set()
    for url, pr in json.loads((BASE / folder / f"scoring/results/{JUDGE}/evaluations.json").read_text()).items():
        for t in pr[tool]["true_positives"]:
            if cats.get(t["golden_comment"], t.get("category")) in STRICT:
                hit.add((url, t["golden_comment"]))
    return hit


rec = {label: receipts(folder) for label, folder in RUNS}
base = rec[LABELS[0]] if (LABELS := [label for label, _ in RUNS]) else rec[RUNS[0][0]]
for label, _ in RUNS[1:]:
    same_degraded = sum(rec[label][k].get("degraded") == base[k].get("degraded") for k in base)
    same_tokens = sum(rec[label][k].get("full_input_tokens") == base[k].get("full_input_tokens") for k in base)
    same_head = sum(rec[label][k].get("head") == base[k].get("head") for k in base)
    print(f"{label:<11} vs Sonnet: same head {same_head}/50, same prompt size {same_tokens}/50, same files left out {same_degraded}/50")

sets = {label: found(folder) for label, folder in RUNS}


print("\nStrict-profile recall, paired on the same golden comments. The p-value is an exact sign test on each pull")
print("request's net gain, taken as one observation: a pull request's comments share one review.")
labels = [label for label, _ in RUNS]
for i, a in enumerate(labels):
    for b in labels[i + 1:]:
        up, down, p = by_pull_request(sets[a], sets[b])
        print(f"  {a} alone {len(sets[a] - sets[b]):>2}, {b} alone {len(sets[b] - sets[a]):>2}  -> by pull request: "
              f"{up} with a net gain, {down} with a net loss, p = {p:.3f}")

# Golden comments nobody found that name a file the review never showed.
never = None
universe = None
for label in labels:
    tool = json.loads((BASE / dict(RUNS)[label] / "export.json").read_text())["tool"]
    ev = json.loads((BASE / dict(RUNS)[label] / f"scoring/results/{JUDGE}/evaluations.json").read_text())
    cats = categories(dict(RUNS)[label])
    fn = {(u, f["golden_comment"]) for u, pr in ev.items() for f in pr[tool]["false_negatives"]
          if cats.get(f["golden_comment"], f.get("category")) in STRICT}
    universe = fn if universe is None else universe | fn
never = universe - set().union(*sets.values())
import re
named = hidden = 0
examples = []
for (url, text) in sorted(never):
    nwo_pr = url.split("github.com/")[1]
    key_prefix = nwo_pr.replace("/pull/", "_").replace("/", "_")
    rec_key = next((k for k in base if k.startswith(key_prefix + "-")), None)
    left_out = (base[rec_key].get("degraded") or []) if rec_key else []
    paths = set(re.findall(r"[\w./-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|rb|php|cs|kt|swift|scala|yml|yaml|json|sql|sh|md|vue|svelte)", text))
    if paths:
        named += 1
        if any(any(p.endswith(l) or l.endswith(p) for p in paths) for l in left_out):
            hidden += 1
            if len(examples) < 4:
                examples.append((nwo_pr, text[:150].replace("\n", " ")))
print(f"\nStrict golden comments found by none of the three: {len(never)}")
print(f"  of these, {named} name a file; {hidden} name a file that review left out of the prompt (a lower bound: the golden set carries no paths)")
for nwo_pr, text in examples:
    print(f"    - {nwo_pr}: {text}")
