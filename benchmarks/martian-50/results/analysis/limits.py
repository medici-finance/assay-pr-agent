#!/usr/bin/env python3
"""What a larger prompt changed, and what a higher tier changed: each reviewer at every limit and tier.

    python3 limits.py '6,000 regular=martian-50,martian-50-opus,martian-50-sol' \
                      '40,000 regular=review-40k-sonnet,review-40k-opus,review-40k-sol' \
                      '40,000 mid=mid-40k-sonnet,mid-40k-opus,mid-40k-sol'

Each argument names a configuration and, in the order Sonnet 5.5, Opus, Sol 6.2, its run directories
under MARTIAN_RUNS. Every run is expected to share one manifest, one golden set and one judge
(`own_judge.py`, the folder MARTIAN_JUDGE names). A run's tier is read from its `export.json` (or MARTIAN_TIER where an older export omits it),
and its effective base prompt limit is resolved and verified from `export.json` and its receipts.

A configuration is read against its baseline: among the configurations named before it, the one on the
regular tier that froze the same prompt limit, and otherwise the first. The first configuration is the
baseline of the regular-tier configurations, so each shows what its limit changed against the lowest;
a higher tier shows what it changed against the regular tier at its own limit, where the prompts
differ by the tier alone. Where the baseline is neither, as when no regular-tier run at a higher
tier's limit is named, the tier and the prompt limit both differ, and the comparison does not tell
one change from the other: the line under that comparison names the tier and the limit of each.
Section D's control is a match of estimated prompt size and coverage, which is all a receipt records
of a prompt, and says which Assay revisions the runs compared were reviewed under.
The intervals are cluster bootstraps over the 50 pull requests, and the p-values exact paired sign-flip permutation tests on
each pull request's net gain (`by_pr.py`).
"""

import collections
import json
import os
import random
import statistics
import sys

from by_pr import by_pull_request
from checks import (case_url, default_runs_dir, format_reviewer, load_verified_judgments, named_paths, parse_labeled_args, receipt_usage, reviewer_of, same_path, validate_judge_name, verify_matching_benchmark, verify_matching_provenance)

BASE = default_runs_dir()
JUDGE = validate_judge_name(os.environ.get("MARTIAN_JUDGE", "claude-sonnet-5-5"))
TIER = os.environ.get("MARTIAN_TIER", "regular")
REVIEWERS = ["Sonnet 5.5", "Opus", "Sol 6.2"]
EXPECTED_REVIEWERS = [
    ("claude", "claude-sonnet-5-5"),
    ("claude", "opus"),
    ("codex", "gpt-6.2-sol"),
]
STRICT = {"bug", "security", "concurrency", "data", "api"}
CONFIGS = parse_labeled_args(os.sys.argv[1:], kind="configuration")


def _receipt_limit(rec, tier, folder):
    """Effective base prompt limit recorded on a receipt, or None if unrecorded."""
    val = rec.get("base_input_tokens")
    if val is not None and (type(val) is not int or val <= 0):
        sys.exit(f"{folder}: receipt records invalid base_input_tokens {val!r}")
    bench = rec.get("benchmark")
    bench_limit = bench.get("prompt_limit") if isinstance(bench, dict) else None
    if bench_limit is not None and (type(bench_limit) is not int or bench_limit <= 0):
        sys.exit(f"{folder}: receipt records invalid prompt_limit {bench_limit!r}")
    if val is not None and bench_limit is not None and val != bench_limit:
        sys.exit(f"{folder}: receipt records conflicting base_input_tokens {val} and prompt_limit {bench_limit}")
    if val is not None:
        return val
    if bench_limit is not None:
        return bench_limit
    if tier == "regular":
        found = []
        for field in ("max_input_tokens", "prompt_limit"):
            v = rec.get(field)
            if v is not None:
                if type(v) is not int or v <= 0:
                    sys.exit(f"{folder}: receipt records invalid {field} {v!r}")
                found.append((field, v))
        if len(found) == 2 and found[0][1] != found[1][1]:
            sys.exit(f"{folder}: receipt records conflicting {found[0][0]} {found[0][1]} and {found[1][0]} {found[1][1]}")
        if found:
            return found[0][1]
    return None


def effective_limit(export, receipts, folder, tier):
    """Resolve and verify a run's effective base prompt limit from `export.json` and its receipts."""
    exported = export.get("max_input_tokens")
    if exported is not None and (type(exported) is not int or exported <= 0):
        sys.exit(f"{folder}: export.json records invalid max_input_tokens {exported!r}")
    rec_limits = [_receipt_limit(r, tier, folder) for r in receipts.values()]
    recorded = {v for v in rec_limits if v is not None}
    if len(recorded) > 1:
        sys.exit(f"{folder}: receipts record conflicting prompt limits {sorted(recorded)}")
    if recorded and any(v is None for v in rec_limits):
        sys.exit(f"{folder}: some receipts record prompt limit {next(iter(recorded))} while others record none")
    rec_limit = next(iter(recorded)) if recorded else None
    if exported is not None and rec_limit is not None and exported != rec_limit:
        sys.exit(f"{folder}: export.json records prompt limit {exported}, but receipts record {rec_limit}")
    return exported if exported is not None else rec_limit


def load(folder):
    run = BASE / folder
    snap = load_verified_judgments(run, folder, JUDGE, require_claude=True, load_receipts=True, default_tier=TIER)
    export, evaluations, provenance = snap["export"], snap["evaluations"], snap["provenance"]
    frozen_revs, manifest, benchmark, golden_urls = snap["revisions"], snap["manifest"], snap["benchmark"], snap["golden_urls"]
    tier = export.get("tier") or TIER
    tool = export["tool"]
    cats = snap["categories"]
    strict = lambda item: cats.get(item["golden_comment"], item.get("category")) in STRICT
    prs = {}
    for url, pr in evaluations.items():
        if tool not in pr:
            continue
        r = pr[tool]
        if r.get("skipped"):
            continue
        prs[url] = {"tp": {(url, t["golden_comment"]) for t in r["true_positives"] if strict(t)},
                    "fn": {(url, f["golden_comment"]) for f in r["false_negatives"] if strict(f)},
                    "fp": r["fp"], "candidates": r["total_candidates"]}
    receipts, keys = snap["receipts"], {}
    for case in manifest:
        url = case_url(case, golden_urls)
        key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
        keys[url] = key
    attempts = collections.Counter()
    for path in (run / tier / "attempts").glob("*/*.json"):
        state = json.loads(path.read_text()).get("state")
        attempts["published" if state in ("reviewed", "degraded") else "refused"] += 1
    # The Assay revisions the run's reviews ran under, as its export and each receipt record them.
    revisions = {(receipt.get("benchmark") or {}).get("assay_commit") for receipt in receipts.values()}
    revisions.discard(None)
    if export.get("assay_commit"):
        revisions.add(export["assay_commit"])
    reviewer = reviewer_of(run, folder, receipts)
    return {"export": export, "tier": tier, "limit": effective_limit(export, receipts, folder, tier), "prs": prs, "receipts": receipts,
            "keys": keys, "attempts": attempts, "folder": folder, "assay": revisions, "revisions": frozen_revs,
            "provenance": provenance, "reviewer": reviewer, "benchmark": benchmark}

data = [[load(folder) for folder in folders.split(",")] for _, folders in CONFIGS]
for (name, _), row in zip(CONFIGS, data):
    if len(row) != len(REVIEWERS):
        sys.exit(f"{name}: name {len(REVIEWERS)} run directories for each configuration (got {len(row)})")
verify_matching_provenance([(f"{name} ({label})", run["provenance"])
                            for (name, _), row in zip(CONFIGS, data) for label, run in zip(REVIEWERS, row)])
for (name, _), row in zip(CONFIGS, data):
    identities = [run["reviewer"] for run in row]
    if len(set(identities)) != len(identities):
        sys.exit(f"{name}: configuration lists the same reviewer more than once: "
                 f"{', '.join(format_reviewer(i) for i in identities)}")
base_reviewers = [run["reviewer"] for run in data[0]]
for (name, _), row in zip(CONFIGS[1:], data[1:]):
    for label, run, expected in zip(REVIEWERS, row, base_reviewers):
        if run["reviewer"] != expected:
            sys.exit(f"{name} ({label}): {run['folder']} was reviewed by {format_reviewer(run['reviewer'])}, "
                     f"not {CONFIGS[0][0]}'s {format_reviewer(expected)}; check the directory order")
for label, run, expected in zip(REVIEWERS, data[0], EXPECTED_REVIEWERS):
    provider, model = run["reviewer"]
    if model != expected[1] or (provider is not None and provider != expected[0]):
        sys.exit(f"{CONFIGS[0][0]} ({label}): {run['folder']} was reviewed by {format_reviewer(run['reviewer'])}, "
                 f"not expected {format_reviewer(expected)}; check the directory order")
urls = sorted(data[0][0]["prs"])
# The golden comments the first run judges, each a pull request and a comment: a run that judges as many
# others in their place judges other golden comments.
GOLDEN = set().union(*(p["tp"] | p["fn"] for p in data[0][0]["prs"].values()))
REVISIONS = data[0][0]["revisions"]
for row in data:
    for run in row:
        if run["revisions"] != REVISIONS:
            diff = sorted(u for u in set(run["revisions"]) | set(REVISIONS) if run["revisions"].get(u) != REVISIONS.get(u))
            sys.exit(f"{run['folder']} froze different base or head revisions than {data[0][0]['folder']} "
                     f"on {len(diff)} case{'s' if len(diff) != 1 else ''}; only runs on the same frozen revisions can be compared.")
        if sorted(run["prs"]) != urls:
            sys.exit(f"{run['folder']} judges other pull requests than {data[0][0]['folder']}")
        universe = set().union(*(p["tp"] | p["fn"] for p in run["prs"].values()))
        if universe != GOLDEN:
            sys.exit(f"{run['folder']} judges other golden comments than {data[0][0]['folder']}")
verify_matching_benchmark([(f"{name} ({label})", run["benchmark"]) for (name, _), row in zip(CONFIGS, data) for label, run in zip(REVIEWERS, row)])


# What each configuration froze: its limit and tier, which its three runs share.
FROZE = []
for (name, _), row in zip(CONFIGS, data):
    froze = {(run["limit"], run["tier"]) for run in row}
    if len(froze) != 1:
        sys.exit(f"the runs named for {name} froze different limits or tiers")
    FROZE.append(froze.pop())


def baseline(index):
    """The configuration `index` is read against: an earlier regular-tier one with the same limit, else the first."""
    for earlier in range(index):
        if FROZE[earlier] == (FROZE[index][0], "regular"):
            return earlier
    return 0


def sized(limit):
    """A prompt limit as printed: `40,000 tokens`, or the pinned package's own limit where none was frozen."""
    return f"{limit:,} tokens" if limit else "the package's own limit"


def named(run):
    """A run's tier and prompt limit, as its configuration froze them."""
    return f"the {run['tier']} tier at {sized(run['limit'])}"


def against(index):
    """The line under a comparison where its baseline is not the regular tier at the configuration's own
    prompt limit under the same recorded Assay revision, and None where it is: then the tier alone
    differs, and the headings say so. The line names the tier and the limit of each and which of them
    differ — and whenever the recorded Assay revisions differ or are not recorded for every run, says so
    alongside the score deltas rather than attributing the change to the prompt limit or tier alone."""
    bi = baseline(index)
    (limit, tier), (base_limit, base_tier) = FROZE[index], FROZE[bi]
    runs = data[bi] + data[index]
    revs = sorted(set().union(*(run["assay"] for run in runs)))
    same_assay = len(revs) == 1 and all(run["assay"] for run in runs)
    if same_assay:
        if (base_limit, base_tier) == (limit, "regular"):
            return None
        if tier == base_tier == "regular":
            return f"   Both are the regular tier, at {sized(base_limit)} and at {sized(limit)}: the prompt limit alone differs."
        differs = [what for what, changed in (("the tier", tier != base_tier), ("the prompt limit", limit != base_limit)) if changed]
        line = f"   The baseline is {named(data[bi][0])} and this configuration is {named(data[index][0])}: "
        if not differs:
            return line + "the two are of one tier and one prompt limit."
        line += " and ".join(differs) + (" both differ" if len(differs) == 2 else " alone differs")
        if len(differs) == 2:
            return line + (", and are not told apart here. A regular-tier run at this configuration's limit, named among the "
                           "configurations, is its baseline instead.")
        return line + "."
    differs = [what for what, changed in (("the tier", tier != base_tier), ("the prompt limit", limit != base_limit)) if changed]
    if len(revs) > 1:
        differs.append("the Assay revision")
        if len(differs) == 1:
            lead = f"   The baseline is {named(data[bi][0])} and this configuration is {named(data[index][0])}: the Assay revision alone differs."
        else:
            joined = ", ".join(differs[:-1]) + " and " + differs[-1]
            if tier == base_tier == "regular" and limit != base_limit:
                lead = f"   Both are the regular tier, at {sized(base_limit)} and at {sized(limit)}, but {joined} differ, and are not told apart here."
            else:
                lead = f"   The baseline is {named(data[bi][0])} and this configuration is {named(data[index][0])}: {joined} differ, and are not told apart here."
                if tier != base_tier and limit != base_limit:
                    lead += " A regular-tier run at this configuration's limit, named among the configurations, is its baseline instead."
    else:
        if tier == base_tier == "regular" and limit != base_limit:
            lead = (f"   Both are the regular tier, at {sized(base_limit)} and at {sized(limit)}, but not every run records its "
                    "Assay revision, so a reviewer change is not ruled out here.")
        else:
            what = (" and ".join(differs) + (" both differ" if len(differs) == 2 else " differs")
                    if differs else "the two are of one tier and one prompt limit")
            lead = (f"   The baseline is {named(data[bi][0])} and this configuration is {named(data[index][0])}: {what}, and "
                    "not every run records its Assay revision, so a reviewer change is not ruled out here.")
            if len(differs) == 2:
                lead += " A regular-tier run at this configuration's limit, named among the configurations, is its baseline instead."
    return lead + "\n" + pinned(runs, control=False)


def pinned(runs, *, control=True):
    """The line saying which Assay revisions the runs of a comparison were reviewed under, as their
    exports and receipts record them. A prompt's wording can change between two revisions where its
    size and coverage do not, so where the runs share none, the alike cases do not hold the prompt
    still; where no run records one, that is said too."""
    revisions = sorted(set().union(*(run["assay"] for run in runs)))
    if not revisions:
        return "   Assay revision: no run compared records one."
    folders = [(revision, [run["folder"] for run in runs if revision in run["assay"]]) for revision in revisions]
    if len(revisions) == 1 and all(run["assay"] for run in runs):
        return f"   Assay revision: every run compared was reviewed under {revisions[0][:8]}."
    line = "   Assay revisions: the runs were reviewed under " + "; ".join(f"{revision[:8]} ({', '.join(names)})" for revision, names in folders)
    nowhere = [run["folder"] for run in runs if not run["assay"]]
    if nowhere:
        line += "; none is recorded for " + ", ".join(nowhere)
    if len(revisions) > 1:
        if control:
            line += ". A prompt's wording can differ between two revisions where its size and coverage match, so the alike cases below do not hold the prompt still"
        else:
            line += ". A reviewer change between revisions can also account for differences between these configurations"
    return line + "."


def totals(run, sample=None):
    tp = sum(len(run["prs"][u]["tp"]) for u in (sample or urls))
    fn = sum(len(run["prs"][u]["fn"]) for u in (sample or urls))
    fp = sum(run["prs"][u]["fp"] for u in (sample or urls))
    return tp, fp, fn


def prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


def f1_of(run, sample):
    return prf(*totals(run, sample))[2]


random.seed(20261210)
SAMPLES = [[random.choice(urls) for _ in urls] for _ in range(10000)]


def interval(values):
    values = sorted(values)
    return values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]


def by_pr(a, b):
    """The pull requests with a net gain and with a net loss, and the exact paired sign-flip permutation test on them, over the
    golden comments each of the two finds that the other does not."""
    return by_pull_request(found(a), found(b))


def found(run):
    return set().union(*(run["prs"][u]["tp"] for u in urls))


def left_out(run, url):
    return run["receipts"][run["keys"][url]].get("degraded") or []


def unverified(run):
    """The cases whose findings were published without the tier's verification pass."""
    return sum(1 for r in run["receipts"].values() if (r.get("verification") or {}).get("state") == "unavailable")


def names_a_left_out_file(text, run, url):
    """Whether a golden comment's text names a file the review left out of its prompt, matching
    complete extensions and path components as `paired.py` does."""
    paths = named_paths(text)
    return any(same_path(p, l) for p in paths for l in left_out(run, url))


def sent(receipt):
    """What a receipt records of the prompt its review was sent, besides the change: its estimate of the
    prompt's size, and the files of the case, by count, that went in and that were left out for any reason."""
    coverage = receipt.get("coverage") or {}
    return (receipt.get("estimated_input_tokens"), coverage.get("changed"), coverage.get("text"), coverage.get("reviewed"),
            coverage.get("skipped"), coverage.get("failed"), coverage.get("excluded"), coverage.get("no_text"),
            coverage.get("unavailable"), tuple(sorted(receipt.get("omitted") or [])))


def alike(base, run, url):
    """Whether two reviews of a case are alike as far as their receipts record: of one tier, neither
    leaving a file out, and each recording the same estimate of its prompt, which neither lacks, over
    the same files.

    That is a match of estimated size and coverage, and not of the prompt: a receipt holds no hash of
    its text, so two prompts of one size can differ in wording. A tier's other prompt can be of the
    same size, and two receipts that record none have the same none.
    """
    first, second = base["receipts"][base["keys"][url]], run["receipts"][run["keys"][url]]
    return (base["tier"] == run["tier"] and first.get("estimated_input_tokens") is not None
            and not left_out(base, url) and not left_out(run, url) and sent(first) == sent(second))


print(f"Judge: Claude Code `{JUDGE}` through our own judge. Strict profile: {len(set().union(*(p['tp'] | p['fn'] for p in data[0][0]['prs'].values())))} golden comments over {len(urls)} pull requests.")

print("\n## A. Strict profile, by configuration")
print(f"{'configuration':<18} {'reviewer':<11} {'comments':>8} {'TP':>4} {'FP':>4} {'FN':>4} {'P':>7} {'R':>7} {'F1':>7} {'left out':>9} {'files':>6}")
for (name, _), row in zip(CONFIGS, data):
    for label, run in zip(REVIEWERS, row):
        tp, fp, fn = totals(run)
        p, r, f1 = prf(tp, fp, fn)
        cases = sum(1 for u in urls if left_out(run, u))
        files = sum(len(left_out(run, u)) for u in urls)
        print(f"{name:<18} {label:<11} {run['export']['comments']:>8} {tp:>4} {fp:>4} {fn:>4} {p:>7.1%} {r:>7.1%} {f1:>7.1%} {cases:>9} {files:>6}")

print("\n## B. Each configuration against its baseline, reviewer by reviewer (strict profile)")
print(f"   A configuration's baseline is the regular-tier one before it with the same prompt limit, and else {CONFIGS[0][0]}.")
print("   `gained` and `lost` count golden comments. `p by PR` is an exact paired sign-flip permutation test on each pull request's net gain, which is")
print("   taken as one observation, since a pull request's comments share one review; `PRs +/-` are the pull requests with a")
print("   net gain and with a net loss. Where a baseline is not the regular tier at the configuration's own limit, the line")
print("   under the comparison names the tier and the prompt limit of each.")
for index, ((name, _), row) in enumerate(list(zip(CONFIGS, data))[1:], 1):
    bi = baseline(index)
    print(f"\n{name} against {CONFIGS[bi][0]}:")
    if line := against(index):
        print(line)
    print(f"{'reviewer':<11} {'F1':>22} {'recall':>22}  {'gained':>6} {'lost':>5}  {'p by PR':>7}  {'PRs +/-':>7}")
    for label, run, base in zip(REVIEWERS, row, data[bi]):
        d = [f1_of(run, s) - f1_of(base, s) for s in SAMPLES]
        lo, hi = interval(d)
        rd = [prf(*totals(run, s))[1] - prf(*totals(base, s))[1] for s in SAMPLES]
        rlo, rhi = interval(rd)
        gained, lost = len(found(run) - found(base)), len(found(base) - found(run))
        up, down, p = by_pr(run, base)
        point = f1_of(run, urls) - f1_of(base, urls)
        rpoint = prf(*totals(run))[1] - prf(*totals(base))[1]
        print(f"{label:<11} {point:>+7.1%} [{lo:>+6.1%}, {hi:>+6.1%}] {rpoint:>+6.1%} [{rlo:>+6.1%}, {rhi:>+6.1%}] "
              f"{gained:>3} gained {lost:>3} lost {p:>7.4f}  {up:>3}/{down:<3} {'excludes zero' if lo > 0 or hi < 0 else 'includes zero'}")

    print("\n   The golden comments gained and lost, and where:")
    print(f"   {'reviewer':<11} {'gained':>6} {'in left-out cases':>18} {'alike in size and coverage':>26} {'name a left-out file':>20} {'lost':>4} {'found again':>11}")
    for label, run, base in zip(REVIEWERS, row, data[bi]):
        left_out_cases = {u for u in urls if left_out(base, u)}
        gained, lost = found(run) - found(base), found(base) - found(run)
        hidden = sum(names_a_left_out_file(text, base, url) for url, text in gained)
        in_left_out = sum(url in left_out_cases for url, _ in gained)
        unchanged = sum(alike(base, run, url) for url, _ in gained)
        print(f"   {label:<11} {len(gained):>6} {in_left_out:>18} {unchanged:>26} {hidden:>20} {len(lost):>4} "
              f"{len(found(base) & found(run)):>6} of {len(found(base))}")

print("\n## C. Reviewers against each other, within a configuration (strict F1, cluster bootstrap)")
for (name, _), row in zip(CONFIGS, data):
    print(f"\n{name}:")
    for i, a in enumerate(REVIEWERS):
        for b in REVIEWERS[i + 1:]:
            d = [f1_of(row[i], s) - f1_of(row[j], s) for s in SAMPLES for j in [REVIEWERS.index(b)]]
            lo, hi = interval(d)
            point = f1_of(row[i], urls) - f1_of(row[REVIEWERS.index(b)], urls)
            print(f"   {a} minus {b}: {point:>+6.1%} [{lo:>+6.1%}, {hi:>+6.1%}] {'excludes zero' if lo > 0 or hi < 0 else 'includes zero'}")
    union = set().union(*(found(run) for run in row))
    inplay = len(set().union(*(run["prs"][u]["tp"] | run["prs"][u]["fn"] for run in row for u in urls)))
    fps = [totals(run)[1] for run in row]
    print(f"   any of the three: {len(union)}/{inplay} = {len(union) / inplay:.1%}, carrying {' + '.join(map(str, fps))} false positives")


def usage(r):
    inp, cache_read, cache_write, out, _ = receipt_usage(r, include_cache_write=True)
    return inp, cache_read, cache_write, out


print("\n## D. Control: the cases whose two reviews are alike in estimated prompt size and coverage")
print("   Both reviews are of one tier; neither left a file out of the case; each records an estimate of its prompt,")
print("   the same one, over the same files. A receipt records that estimate and the counts of the case's files, and")
print("   no hash of the prompt's text: two prompts of one size can differ in wording. These cases hold the estimated")
print("   size and the coverage still, and not the prompt. Whatever differs on them is read as the reviewer's and the")
print("   judge's run-to-run variation, which the other gains are read against.")
for index, ((name, _), row) in enumerate(list(zip(CONFIGS, data))):
    if index == 0:
        continue
    bi = baseline(index)
    print(f"\n{name} against {CONFIGS[bi][0]}:")
    print(pinned(row + data[bi]))
    if not any(alike(base, run, u) for run, base in zip(row, data[bi]) for u in urls):
        print("   none: no case has two reviews alike in size and coverage in these runs")
        continue
    print(f"{'reviewer':<11} {'alike':>11} {'golden':>7} {'baseline TP/FP/FN':>18} {'later TP/FP/FN':>18} {'gained':>6} {'lost':>4}")
    for label, run, base in zip(REVIEWERS, row, data[bi]):
        same = [u for u in urls if alike(base, run, u)]
        if not same:
            print(f"{label:<11} {'none':>11}")
            continue
        first, later = totals(base, same), totals(run, same)
        gained = sum(len(run["prs"][u]["tp"] - base["prs"][u]["tp"]) for u in same)
        lost = sum(len(base["prs"][u]["tp"] - run["prs"][u]["tp"]) for u in same)
        print(f"{label:<11} {len(same):>11} {later[0] + later[2]:>7} {str(first):>18} {str(later):>18} {gained:>6} {lost:>4}")

print("\n## E. Tokens and time per review, from the receipts")
print(f"{'configuration':<18} {'reviewer':<11} {'input':>10} {'cache read':>10} {'cache write':>11} {'output':>8} {'calls':>6} {'median s':>8} {'p90 s':>6} {'total h':>7} {'attempts':>9} {'refused':>8}")
for (name, _), row in zip(CONFIGS, data):
    for label, run in zip(REVIEWERS, row):
        rec = list(run["receipts"].values())
        used = [usage(r) for r in rec]
        inp, cache_read, cache_write, out = (sum(x[i] for x in used) for i in range(4))
        calls = sum(r.get("model_invocations", 0) for r in rec)
        secs = sorted(s for r in rec for s in [(r.get("benchmark") or {}).get("elapsed_seconds")]
                      if isinstance(s, (int, float)) and not isinstance(s, bool))
        if secs:
            med_s = f"{statistics.median(secs):>8.1f}"
            p90_s = f"{secs[max(0, int(0.9 * len(secs)) - 1)]:>6.0f}"
            tot_h = f"{sum(secs) / 3600:>7.2f}"
        else:
            med_s, p90_s, tot_h = f"{'n/a':>8}", f"{'n/a':>6}", f"{'n/a':>7}"
        print(f"{name:<18} {label:<11} {inp:>10,} {cache_read:>10,} {cache_write:>11,} {out:>8,} {calls:>6} {med_s} {p90_s} "
              f"{tot_h} {sum(run['attempts'].values()):>9} {run['attempts'].get('refused', 0):>8}")

print("\n## F. The mid tier's own steps, beside its baseline (receipts)")
print("   The mid tier asks for surrounding code and call sites beside the change, caps a review at six findings, and verifies")
print("   them with a second pass; what that pass drops is not published. The regular tier sends the change alone and caps at twelve.")
print("   Each mid-tier configuration is read against the baseline section B reads it against, and the line under the")
print("   comparison names the tier and the prompt limit of that baseline.")
for index, ((name, _), row) in enumerate(zip(CONFIGS, data)):
    # The first configuration is its own baseline, and is not read against itself, as in B and D.
    if index == 0 or not any(run["tier"] == "mid" for run in row):
        continue
    bi = baseline(index)
    print(f"\n{name} against {CONFIGS[bi][0]}:")
    print(against(index) or f"   The baseline is {named(data[bi][0])}: the tier alone differs.")
    print(f"{'reviewer':<11} {'tier':<9} {'findings before':>15} {'after':>6} {'dropped':>8} {'reviews cut':>12} {'published':>10} {'at cap':>7} {'cap':>4} "
          f"{'published unverified':>21} {'description':>12} {'surrounding':>12} {'call sites':>11}")
    for label, mid, base in zip(REVIEWERS, row, data[bi]):
        for tier, run in (("mid", mid), (base["tier"], base)):
            rec = list(run["receipts"].values())
            before = sum((r.get("verification") or {}).get("before", len(r.get("findings") or [])) for r in rec)
            after = sum((r.get("verification") or {}).get("after", len(r.get("findings") or [])) for r in rec)
            cut = sum(1 for r in rec if (r.get("verification") or {}).get("after", 0) < (r.get("verification") or {}).get("before", 0))
            kept = sum(len(r.get("findings") or []) for r in rec)
            cap = rec[0].get("max_findings")
            def ctx(kind):
                return sum(1 for r in rec if any(c.get("name") == kind and c.get("state") in ("included", "truncated") for c in r.get("context") or []))
            context = (f"{ctx('change description'):>12} {ctx('surrounding code'):>12} {ctx('call sites'):>11}" if tier == "mid"
                       else f"{'-':>12} {'-':>12} {'-':>11}")
            print(f"{label:<11} {tier:<9} {before:>15} {after:>6} {before - after:>8} {cut:>12} {kept:>10} "
                  f"{sum(len(r.get('findings') or []) >= cap for r in rec):>7} {cap:>4} {unverified(run):>21} {context}")
    print(f"\n   The strict golden comments the baseline ({CONFIGS[bi][0]}) found and the mid tier lost, by what the mid review of")
    print("   that case did. A cut review had a finding dropped by its verification pass; what that pass dropped is not kept.")
    for label, mid, base in zip(REVIEWERS, row, data[bi]):
        where = collections.Counter()
        for url, _ in found(base) - found(mid):
            r = mid["receipts"][mid["keys"][url]]
            v = r.get("verification") or {}
            cut = v.get("after", 0) < v.get("before", 0)
            at_cap = len(r.get("findings") or []) >= r.get("max_findings", 0)
            where["cut by verification" if cut else "at the cap" if at_cap else "neither"] += 1
        lost = len(found(base) - found(mid))
        print(f"   {label:<11} {lost:>3} lost: {where['cut by verification']:>3} in a review the verification pass cut, "
              f"{where['at the cap']:>3} in a review at the cap of six, {where['neither']:>3} in another; "
              f"{len(found(mid) - found(base)):>3} gained")
