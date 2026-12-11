"""Paired checks across the runs: identical inputs, and whether recall differences are more than noise.

    python3 paired.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'

Each argument names a run directory under MARTIAN_RUNS as `label=directory` (distinct labels); the
first is the one the others are compared with. MARTIAN_JUDGE names the judge's folder. Each run's
tier is read from its `export.json`, and from MARTIAN_TIER where an older export records none. Every
run is checked against its frozen manifest and current export provenance before anything is reported:
fewer receipts than cases, differing frozen revisions, stale judgments, missing or skipped pull
requests, or differing strict golden comments are each refused.
Recall is tested by pull request (`by_pr.py`), since a pull request's golden comments share a review.
"""
import json
import os
from pathlib import Path
import sys

from by_pr import by_pull_request
from checks import (case_url, load_verified_judgments, named_paths, parse_labeled_args, same_path, validate_judge_name, verify_matching_benchmark, verify_matching_provenance)

BASE = Path(os.environ.get("MARTIAN_RUNS", "/private/tmp/assay-martian-20261209/martian/.benchmark-runs"))
RUNS = parse_labeled_args(
    os.sys.argv[1:],
    defaults=[("Sonnet 5.5", "martian-50"), ("Opus", "martian-50-opus"), ("Sol 6.2", "martian-50-sol")],
    kind="label",
)
JUDGE = validate_judge_name(os.environ.get("MARTIAN_JUDGE", "claude-sonnet-5-5"))
TIER = os.environ.get("MARTIAN_TIER", "regular")
STRICT = {"bug", "security", "concurrency", "data", "api"}


def receipts(folder, export, expected_keys):
    """A run's receipts by case key, from the tier its export names. A run whose receipts on that tier
    are fewer than its cases, or do not match the exact receipt filenames of its verified manifest, is
    refused: a missing case paired with a leftover receipt would otherwise silently look complete."""
    tier = export.get("tier") or TIER
    found = {p.name: json.loads(p.read_text()) for p in sorted((BASE / folder / tier / "receipts").glob("*.json"))}
    if len(found) < export["cases"]:
        sys.exit(f"{folder}: {len(found)} receipts on the {tier} tier for {export['cases']} cases. The tier is read from the run's "
                 "export, and from MARTIAN_TIER where the export records none; nothing is compared of this run.")
    expected = set(expected_keys)
    missing = sorted(expected - set(found))
    extra = sorted(set(found) - expected)
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing {len(missing)} manifest receipt(s): {', '.join(missing[:3])}")
        if extra:
            parts.append(f"unexpected {len(extra)} receipt(s): {', '.join(extra[:3])}")
        sys.exit(f"{folder}: receipts on the {tier} tier do not match its verified manifest ({'; '.join(parts)}). "
                 "Nothing is compared.")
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
    """A run's judgments under the strict profile after validating manifest, live reviews, frozen
    benchmark digests, provenance and full roster coverage under shared judge and publication locks."""
    run = BASE / folder
    snap = load_verified_judgments(run, folder, JUDGE, require_claude=False)
    export, evaluations, provenance = snap["export"], snap["evaluations"], snap["provenance"]
    revisions, manifest, benchmark, golden_urls = snap["revisions"], snap["manifest"], snap["benchmark"], snap["golden_urls"]
    url_to_key = {case_url(case, golden_urls): f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}.json"
                  for case in manifest}
    tool = export["tool"]
    cats = categories(folder)
    strict = lambda item: cats.get(item["golden_comment"], item.get("category")) in STRICT
    pull_requests, hit, missed = set(), set(), set()
    for url, pr in evaluations.items():
        if tool not in pr:
            continue
        row = pr[tool]
        if row.get("skipped"):
            continue
        pull_requests.add(url)
        hit |= {(url, t["golden_comment"]) for t in row["true_positives"] if strict(t)}
        missed |= {(url, f["golden_comment"]) for f in row["false_negatives"] if strict(f)}
    return pull_requests, hit, missed, provenance, revisions, benchmark, url_to_key, export


def counted(runs, name):
    """How many of each kind a run judged, as its refusal names them."""
    pull_requests, hit, missed, _, _, _, _, _ = runs[name]
    comments = len(hit | missed)
    return (f"judged {len(pull_requests)} pull request{'s' if len(pull_requests) != 1 else ''} and {comments} strict golden "
            f"comment{'s' if comments != 1 else ''}")


labels = [label for label, _ in RUNS]
judgments = {label: judged(folder) for label, folder in RUNS}
rec = {label: receipts(folder, judgments[label][7], judgments[label][6].values()) for label, folder in RUNS}
base = rec[labels[0]]
for label in labels[1:]:
    if set(rec[label]) != set(base):
        sys.exit(f"{label} holds receipts for other cases than {labels[0]}: {len(set(rec[label]) ^ set(base))} keys differ. "
                 "Nothing is compared.")
for label in labels[1:]:
    if judgments[label][4] != judgments[labels[0]][4]:
        sys.exit(f"{label} froze different base or head revisions than {labels[0]}; only runs on the same frozen "
                 "revisions can be compared.")
verify_matching_provenance([(label, judgments[label][3]) for label in labels])
for label in labels[1:]:
    pull_requests, hit, missed, _, _, _, _, _ = judgments[label]
    if pull_requests != judgments[labels[0]][0] or hit | missed != judgments[labels[0]][1] | judgments[labels[0]][2]:
        sys.exit(f"{label}: its judge {counted(judgments, label)} where {labels[0]}'s {counted(judgments, labels[0])}. A hit in a "
                 "pull request one run never judged would count as the other's alone. Nothing is compared.")
verify_matching_benchmark([(label, judgments[label][5]) for label in labels])
for label in labels[1:]:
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
    nwo_pr = url.split("github.com/")[1].rstrip("/")
    paths = named_paths(text)
    if not paths:
        continue
    named += 1
    omitted_by_label = {
        label: list(left_out[label][judgments[label][6][url]])
        for label in labels
    }
    left = [label for label in labels if any(same_path(p, f) for p in paths for f in omitted_by_label[label])]
    if not left:
        continue
    some += 1
    if any(all(any(same_path(p, f) for f in omitted_by_label[label]) for label in labels) for p in paths):
        every += 1
    if len(examples) < 4:
        examples.append((nwo_pr, text[:150].replace("\n", " "), left))
print(f"\nStrict golden comments found by none of the {len(labels)} runs: {len(never)}")
print(f"  of these, {named} name a file; {every} name a file that every run's review left out of the prompt, and {some} a file that "
      "some run's did (a lower bound: the golden set carries no paths)")
for nwo_pr, text, left in examples:
    print(f"    - {nwo_pr} (left out by {', '.join(left)}): {text}")
