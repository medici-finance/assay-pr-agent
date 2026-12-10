# Martian-50 through the Assay harness: the first runs (2026-12-10)

The same 50 pull requests reviewed three times through the Assay v0.13.0 regular tier, then judged
by a Claude Code subscription instead of the benchmark's paid endpoint. Martian's own duplicate
grouping, judging and `score_profiles` code ran unchanged, so only the model call behind the judge
differs; the numbers are not comparable to the benchmark's leaderboard, which uses three paid
judges.

All three runs share one manifest, one golden set (173 comments), one Assay pin (`08bf1217`,
v0.13.0), one Martian commit (`74de5aed`) and one judge (`claude-sonnet-5-5`), and the same 37
cases were degraded, with files left out of the prompt, in each.

| Reviewer | Comments | Strict P | Strict R | Strict F1 | All-profile F1 |
|---|---|---|---|---|---|
| Claude Sonnet 5.5 | 140 | 36.2% | 33.1% | 34.6% | 35.6% |
| Claude Opus | 114 | 46.0% | 33.1% | 38.5% | 40.1% |
| GPT-6.2 Sol (Codex CLI) | 116 | 33.7% | 25.2% | 28.8% | 29.6% |

- `comparison-6k.md` is the full comparison: the three profiles, degraded against reviewed cases,
  categories, which reviewer finds which golden comments, tokens and time, and the degradation.
- `6k-sonnet-5.5/`, `6k-opus/` and `6k-sol-6.2/` hold each run's `own-results.json`,
  `own-results.md` and `export.json`. The full artifacts — candidates, dedup groups, evaluations,
  benchmark data, receipts — stay in the run directories, which hold the venvs and checkouts.
- `analysis/` holds the scripts that produced the comparison and the paired checks:

  ```sh
  python3 analysis/compare.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'
  python3 analysis/paired.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'
  python3 analysis/bootstrap.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'
  python3 analysis/integrity.py "$runs/martian-50"
  ```

  `MARTIAN_RUNS` names the directory holding the runs, `MARTIAN_JUDGE` the judge's folder and
  `MARTIAN_TIER` the tier; the defaults are these runs'.

## What the runs say

**The tier's limit is the largest term in the result.** The 6,000-token limit of the pinned
package left files out of 37 of the 50 prompts (239 of the 681 changed files were never shown).
Those 37 cases hold 112 of the 139 strict golden comments, and recall on them is 29.5% (Sonnet and
Opus) against 48.1% on the 13 cases shown whole. Sol reads 25.2% strict recall over all 50.

**Precision separates the two Claude models more than recall does.** Sonnet and Opus each find 46
strict true positives and miss the same 93 golden comments; Opus writes 54 false positives to
Sonnet's 81, so its strict F1 is 3.9 points higher. A cluster bootstrap over the 50 pull requests
(10,000 resamples) puts Opus ahead of Sonnet by 3.9 points with an interval of [-2.9, +11.8], which
includes zero, and Opus ahead of Sol by 9.7 points with [+3.2, +15.9], which does not.

**Sol's misses are real.** Eleven golden comments that both Claude models found were checked by
hand: Sol's review of each case described the behaviour the base already had and the change the
head made, and did not name the defect the golden comment names.

**Any-of-three is not a reviewer.** Together the three find 62 of the 139 strict golden comments
(44.6%), and would carry their false positives added together: 81 + 54 + 69.

**Cost.** Sonnet read 511k input tokens (nearly all cache reads) and 65k output over 50 reviews,
Opus 515k and 95k, Sol 1.01M input (30% cached) and 26k output. Median seconds per review: 13.3
(Sonnet), 22.0 (Opus), 16.7 (Sol).

## The 40k runs

The same three reviewers are being run again at a 40,000-token prompt limit, on the regular tier
and on the mid tier, whose budget is twice the limit. Their results will be added here under
`40k-*` and `mid-40k-*` with a second comparison.
