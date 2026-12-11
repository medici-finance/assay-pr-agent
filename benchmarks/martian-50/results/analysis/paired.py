"""Paired checks across the runs: identical inputs, and whether recall differences are more than noise.

    python3 paired.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS as `label=directory`; the first is the one
the others are compared with. MARTIAN_JUDGE names the judge's folder. Each run's tier is read from
its `export.json`, and from MARTIAN_TIER where an older export records none. A run whose receipts
are fewer than its cases, or are of other cases than the first run's, is refused before anything is
reported: two runs read without their receipts would compare as alike. So is a run whose judge judged
other pull requests than the first run's, or judged other strict golden comments in their place: a
hit in a pull request one run never judged would count as the other run's alone.
Recall is tested by pull request (`by_pr.py`), since a pull request's golden comments share a review.
"""
import json
import os
from pathlib import Path, PurePosixPath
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


def judged(folder):
    """A run's judgments under the strict profile, as `limits.py` reads them: the pull requests its
    judge judged, with a skipped one left out, as no judgment was made of it; the golden comments it
    found in them; and those it missed. The two together are the golden comments it judged: a run
    that judges others in their place compares as another's equal."""
    tool = export_of(folder)["tool"]
    cats = categories(folder)
    strict = lambda item: cats.get(item["golden_comment"], item.get("category")) in STRICT
    pull_requests, hit, missed = set(), set(), set()
    for url, pr in json.loads((BASE / folder / f"scoring/results/{JUDGE}/evaluations.json").read_text()).items():
        row = pr[tool]
        if row.get("skipped"):
            continue
        pull_requests.add(url)
        hit |= {(url, t["golden_comment"]) for t in row["true_positives"] if strict(t)}
        missed |= {(url, f["golden_comment"]) for f in row["false_negatives"] if strict(f)}
    return pull_requests, hit, missed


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


def counted(runs, name):
    """How many of each kind a run judged, as its refusal names them."""
    pull_requests, hit, missed = runs[name]
    comments = len(hit | missed)
    return (f"judged {len(pull_requests)} pull request{'s' if len(pull_requests) != 1 else ''} and {comments} strict golden "
            f"comment{'s' if comments != 1 else ''}")


rec = {label: receipts(folder) for label, folder in RUNS}
labels = [label for label, _ in RUNS]
base = rec[labels[0]]
for label in labels[1:]:
    if set(rec[label]) != set(base):
        sys.exit(f"{label} holds receipts for other cases than {labels[0]}: {len(set(rec[label]) ^ set(base))} keys differ. "
                 "Nothing is compared.")
judgments = {label: judged(folder) for label, folder in RUNS}
for label in labels[1:]:
    pull_requests, hit, missed = judgments[label]
    if pull_requests != judgments[labels[0]][0] or hit | missed != judgments[labels[0]][1] | judgments[labels[0]][2]:
        sys.exit(f"{label}: its judge {counted(judgments, label)} where {labels[0]}'s {counted(judgments, labels[0])}. A hit in a "
                 "pull request one run never judged would count as the other's alone. Nothing is compared.")
    same_degraded = sum(rec[label][k].get("degraded") == base[k].get("degraded") for k in base)
    same_tokens = sum(rec[label][k].get("full_input_tokens") == base[k].get("full_input_tokens") for k in base)
    same_head = sum(rec[label][k].get("head") == base[k].get("head") for k in base)
    print(f"{label:<11} vs {labels[0]}: same head {same_head}/{len(base)}, same prompt size {same_tokens}/{len(base)}, "
          f"same files left out {same_degraded}/{len(base)}")

sets = {label: judgments[label][1] for label in labels}


print("\nStrict-profile recall, paired on the same golden comments. The p-value is an exact sign test on each pull")
print("request's net gain, taken as one observation: a pull request's comments share one review.")
for i, a in enumerate(labels):
    for b in labels[i + 1:]:
        up, down, p = by_pull_request(sets[a], sets[b])
        print(f"  {a} alone {len(sets[a] - sets[b]):>2}, {b} alone {len(sets[b] - sets[a]):>2}  -> by pull request: "
              f"{up} with a net gain, {down} with a net loss, p = {p:.3f}")

# Golden comments nobody found that name a file the reviews never showed. The golden comments judged
# are the first run's, which every run's were checked to be. A file is left out of a prompt by one
# run's review, which that run's own receipts say: each run's is read, and a golden comment is counted
# where every run left out the file it names, and where some run did and another showed it.
universe = judgments[labels[0]][1] | judgments[labels[0]][2]
never = universe - set().union(*sets.values())
left_out = {label: {key: set(row.get("degraded") or []) for key, row in rec[label].items()} for label in labels}
named = every = some = 0
examples = []
for (url, text) in sorted(never):
    nwo_pr = url.split("github.com/")[1]
    key_prefix = nwo_pr.replace("/pull/", "_").replace("/", "_")
    # A file's whole extension: `component.tsx` is not read as `component.ts`. The longest extensions
    # come first, and the extension must end where the file's name does.
    paths = set(re.findall(r"[\w./-]+\.(?:tsx|jsx|swift|scala|svelte|yaml|yml|java|json|php|vue|sql|sh|md|py|ts|js|go|rs|cs|kt|rb)(?!\w)",
                           text))
    if not paths:
        continue
    named += 1
    left = [label for label in labels
            if any(same_path(p, f)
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
