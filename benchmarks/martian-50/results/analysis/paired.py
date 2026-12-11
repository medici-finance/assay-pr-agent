"""Paired checks across the runs: identical inputs, and whether recall differences are more than noise.

    python3 paired.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS as `label=directory`; the first is the one
the others are compared with. MARTIAN_JUDGE names the judge's folder. Each run's tier is read from
its `export.json`, and from MARTIAN_TIER where an older export records none. A run whose receipts
are fewer than its cases, or are of other cases than the first run's, is refused before anything is
reported: two runs read without their receipts would compare as alike.
Recall is tested by pull request (`by_pr.py`), since a pull request's golden comments share a review.
"""
import json
import os
from pathlib import Path
import re
import sys

from by_pr import by_pull_request

BASE = Path(os.environ.get("MARTIAN_RUNS", "/private/tmp/assay-martian-20261209/martian/.benchmark-runs"))
RUNS = [tuple(argument.split("=", 1)) for argument in os.sys.argv[1:]] or [
    ("Sonnet 5.5", "martian-50"), ("Opus", "martian-50-opus"), ("Sol 6.2", "martian-50-sol")]
JUDGE = os.environ.get("MARTIAN_JUDGE", "claude-sonnet-5-5")
TIER = os.environ.get("MARTIAN_TIER", "regular")
STRICT = {"bug", "security", "concurrency", "data", "api"}


def export_of(folder):
    return json.loads((BASE / folder / "export.json").read_text())


def receipts(folder):
    """A run's receipts by case key, from the tier its export names. A run whose receipts on that tier
    are fewer than its cases is refused: its empty or short set would compare as another's equal."""
    export = export_of(folder)
    tier = export.get("tier") or TIER
    found = {p.name: json.loads(p.read_text()) for p in sorted((BASE / folder / tier / "receipts").glob("*.json"))}
    if len(found) < export["cases"]:
        sys.exit(f"{folder}: {len(found)} receipts on the {tier} tier for {export['cases']} cases. The tier is read from the run's "
                 "export, and from MARTIAN_TIER where the export records none; nothing is compared of this run.")
    return found


def categories(folder):
    lookup = {}
    # The benchmark's own golden comments, as the run's reports read their categories.
    for f in (BASE / folder / "martian/offline/golden_comments").glob("*.json"):
        for entry in json.loads(f.read_text()):
            for gc in entry.get("comments", []):
                lookup[gc["comment"]] = gc.get("category", "")
    return lookup


def found(folder):
    tool = export_of(folder)["tool"]
    cats = categories(folder)
    hit = set()
    for url, pr in json.loads((BASE / folder / f"scoring/results/{JUDGE}/evaluations.json").read_text()).items():
        for t in pr[tool]["true_positives"]:
            if cats.get(t["golden_comment"], t.get("category")) in STRICT:
                hit.add((url, t["golden_comment"]))
    return hit


rec = {label: receipts(folder) for label, folder in RUNS}
labels = [label for label, _ in RUNS]
base = rec[labels[0]]
for label in labels[1:]:
    if set(rec[label]) != set(base):
        sys.exit(f"{label} holds receipts for other cases than {labels[0]}: {len(set(rec[label]) ^ set(base))} keys differ. "
                 "Nothing is compared.")
    same_degraded = sum(rec[label][k].get("degraded") == base[k].get("degraded") for k in base)
    same_tokens = sum(rec[label][k].get("full_input_tokens") == base[k].get("full_input_tokens") for k in base)
    same_head = sum(rec[label][k].get("head") == base[k].get("head") for k in base)
    print(f"{label:<11} vs {labels[0]}: same head {same_head}/{len(base)}, same prompt size {same_tokens}/{len(base)}, "
          f"same files left out {same_degraded}/{len(base)}")

sets = {label: found(folder) for label, folder in RUNS}


print("\nStrict-profile recall, paired on the same golden comments. The p-value is an exact sign test on each pull")
print("request's net gain, taken as one observation: a pull request's comments share one review.")
for i, a in enumerate(labels):
    for b in labels[i + 1:]:
        up, down, p = by_pull_request(sets[a], sets[b])
        print(f"  {a} alone {len(sets[a] - sets[b]):>2}, {b} alone {len(sets[b] - sets[a]):>2}  -> by pull request: "
              f"{up} with a net gain, {down} with a net loss, p = {p:.3f}")

# Golden comments nobody found that name a file the reviews never showed. A file is left out of a
# prompt by one run's review, which that run's own receipts say: each run's are read, and a golden
# comment is counted where every run left out the file it names, and where some run did and another
# showed it.
universe = None
for label in labels:
    tool = export_of(dict(RUNS)[label])["tool"]
    ev = json.loads((BASE / dict(RUNS)[label] / f"scoring/results/{JUDGE}/evaluations.json").read_text())
    cats = categories(dict(RUNS)[label])
    fn = {(u, f["golden_comment"]) for u, pr in ev.items() for f in pr[tool]["false_negatives"]
          if cats.get(f["golden_comment"], f.get("category")) in STRICT}
    universe = fn if universe is None else universe | fn
never = universe - set().union(*sets.values())
left_out = {label: {key: set(row.get("degraded") or []) for key, row in rec[label].items()} for label in labels}
named = every = some = 0
examples = []
for (url, text) in sorted(never):
    nwo_pr = url.split("github.com/")[1]
    key_prefix = nwo_pr.replace("/pull/", "_").replace("/", "_")
    paths = set(re.findall(r"[\w./-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|rb|php|cs|kt|swift|scala|yml|yaml|json|sql|sh|md|vue|svelte)", text))
    if not paths:
        continue
    named += 1
    left = [label for label in labels
            if any(p.endswith(f) or f.endswith(p)
                   for key, files in left_out[label].items() if key.startswith(key_prefix + "-") for f in files for p in paths)]
    if not left:
        continue
    some += 1
    every += len(left) == len(labels)
    if len(examples) < 4:
        examples.append((nwo_pr, text[:150].replace("\n", " "), left))
print(f"\nStrict golden comments found by none of the {len(labels)} runs: {len(never)}")
print(f"  of these, {named} name a file; {every} name a file that every run's review left out of the prompt, and {some} a file that "
      "some run's did (a lower bound: the golden set carries no paths)")
for nwo_pr, text, left in examples:
    print(f"    - {nwo_pr} (left out by {', '.join(left)}): {text}")
