# Martian-50 through the Assay harness: the first runs (2026-12-10)

The same 50 pull requests reviewed nine times through the Assay v0.13.0 reviewer, then judged by a
Claude Code subscription instead of the benchmark's paid endpoint: three models at the package's
6,000-token prompt limit, and the same three at 40,000 tokens on the regular tier and on the mid tier.
Martian's own duplicate grouping, judging and `score_profiles` code ran unchanged, so only the model
call behind the judge differs; the numbers are not comparable to the benchmark's leaderboard, which
uses three paid judges.

All nine runs share one manifest, one golden set (173 comments), one Assay pin (`08bf1217`, v0.13.0),
one Martian commit (`74de5aed`) and one judge (`claude-sonnet-5-5`).

The manifest was frozen before the roster read every copy the benchmark made of a case, so the runs'
`freeze.json` files count none. Read from GitHub on 2026-12-11: the 2,397 copies the published reviews
name hold their record's base and head for 2,253. The 49 gone from GitHub are all `mra-max` copies of
2026-03-06, one to a case. Two hold another head on the record's base, the `claude-code` copies of
keycloak/keycloak#36880 and #37634 (cases 34 and 37), and 93 hold the record's head on another base, in
29 cases. The earliest and the latest copy of every case hold what its record holds.

| Reviewer | Comments | Strict P | Strict R | Strict F1 | All-profile F1 |
|---|---|---|---|---|---|
| Claude Sonnet 5.5 | 140 | 36.2% | 33.1% | 34.6% | 35.6% |
| Claude Opus | 114 | 46.0% | 33.1% | 38.5% | 40.1% |
| GPT-6.2 Sol (Codex CLI) | 116 | 33.7% | 25.2% | 28.8% | 29.6% |

- `comparison-6k.md` is the full comparison: the three profiles, degraded against reviewed cases,
  categories, which reviewer finds which golden comments, tokens and time, and the degradation.
- `6k-sonnet-5.5/`, `6k-opus/` and `6k-sol-6.2/` hold each run's `own-results.json`,
  `own-results.md` and `export.json`. The full artifacts — candidates, dedup groups, evaluations,
  benchmark data, receipts — stay in the run directories, which hold the venvs and checkouts. Each
  `export.json` was written again by `export.py` as it stands in this directory, which binds an export
  to its run (the tool, tier, prompt limit, Assay revision, and a digest of the reviews); the data each
  was made from is as it was judged, so no score in these pages moved: each record's `data_sha256` is
  the one it had. Each `own-results.json` and `own-results.md` was written again too, with the
  overlap-free scores beside the whole set's. These runs were prepared before a subscription judge
  was frozen in a run (`roster.py --own-judge`), so each gained `judge.frozen` false and a line saying
  that the command named the model; Sonnet 5.5 judges them as it did. Here the two sets are the same
  50 cases, since no development roster names one of these pull requests, and no score moved. The
  6,000-token judge folders record no judge, as they were written before a judge's provenance was, so
  their two files were written by the scoring function once it had checked the folder's candidates
  against the export's; `own_judge.py --rescore` refuses such a folder.
- `analysis/` holds the scripts that produced the comparison and the paired checks. `by_pr.py` holds
  the paired test by pull request that `limits.py` and `paired.py` call, and `checks.py` holds the
  shared label, judge-name, frozen-roster, judgment-provenance, report-generation and path-matching
  checks. `compare.py`, `paired.py`, `bootstrap.py`, `integrity.py` and `limits.py` are all under
  the rig's unit tests, each run on runs recorded under a temporary `MARTIAN_RUNS`:

  ```sh
  python3 analysis/compare.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'
  python3 analysis/paired.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'
  python3 analysis/bootstrap.py 'Sonnet 5.5=martian-50' 'Opus=martian-50-opus' 'Sol 6.2=martian-50-sol'
  python3 analysis/integrity.py "$runs/martian-50"
  ```

  `MARTIAN_RUNS` names the directory holding the runs (defaulting to `.benchmark-runs` at the checkout root), `MARTIAN_JUDGE` the judge's folder and
  `MARTIAN_TIER` the tier, where a run's `export.json` does not record it. Every script reads the
  tier from each run's `export.json` where it is recorded and from `MARTIAN_TIER` where it is not,
  and `paired.py` requires the exact receipt filenames of each run's verified manifest on that tier
  (refusing both short sets and missing-plus-leftover receipts) rather than compare it as another's equal, and one whose judge judged other pull requests than the first run's, or
  other strict golden comments in their place: a hit in a pull request one run never judged would
  count as the other's alone. `compare.py` prefers each run's own judge's report in the selected
  judge's folder, falling back to the run's root only where that folder holds none, verifies the
  report's recorded model against `MARTIAN_JUDGE` and its `report_generation` against its companion
  Markdown when recorded. All four comparison scripts (`compare.py`, `bootstrap.py`, `limits.py` and
  `paired.py`) reject duplicate labels and reserved `MARTIAN_JUDGE` folder names before loading runs,
  require complete exports (rejecting `--allow-incomplete` partial exports and leftover receipts without published candidates), matching frozen base and head revisions, matching shared benchmark inputs (allowing runs frozen with different unrelated endpoint `--judge` lists while still verifying each run's full own freeze), and full non-skipped error-free (`errors_count == 0`) roster coverage, and validate
  judgment provenance against each run's current export (`benchmark_data.json`, `judged.json` or
  `candidates.json`, and `total_candidates`); `paired.py` and `limits.py` share complete-path-token
  and complete-path-component matching for omitted files (so suffixed names like `src/config.ts.bak` never match `src/config.ts`), `compare.py` reads the effective token budget from unanimous receipts when an export leaves `max_input_tokens` unset, `limits.py` resolves and verifies each run's effective base prompt limit from `export.json` and its receipts before matching baselines and checks recorded Assay revisions before attributing differences to the prompt limit or tier alone, all four comparison scripts parse golden comment categories (and `compare.py` executes `score_profiles.py`) from the exact bytes verified during digest checking rather than re-reading disk, `compare.py` and `limits.py` render `n/a` when receipts omit timing fields, all receipt-reading scripts (`compare.py`, `limits.py`, `paired.py`, and `integrity.py`) load each case's authoritative receipt through its published candidate (`findings/<key>.json` -> `attempts/<key>/<receipt_attempt>.json` verified against `receipt_sha256`) under shared locks so stale `receipts/<key>.json` convenience copies are never trusted, and `integrity.py` requires `manifest.json` whenever `export.json` or `freeze.json` records provenance digests (reserving the manifest-free path for legacy provenance-free exports), reads receipts only for cases with a published review in the verified export (ignoring stale receipts left behind by `--allow-incomplete`), shares multipass pass-level usage summing with `compare.py` and `limits.py`, and checks `benchmark_data.json` against `export.json`'s `data_sha256` (allowing zero receipts only when `export.json` records `reviewed: 0`). The three 6,000-token run directories hold the
  exports made before an export recorded the tier, so `MARTIAN_TIER` names it for them; the six
  others record it. The defaults are these runs'.

## What the 6,000-token runs say

**The tier's limit is the largest term in the result.** The 6,000-token limit of the pinned
package left files out of 37 of the 50 prompts (239 of the 681 changed files were never shown).
Those 37 cases hold 112 of the 139 strict golden comments, and recall on them is 29.5% (Sonnet and
Opus) against 48.1% on the 13 cases shown whole. Sol reads 25.2% strict recall over all 50.

**Precision separates the two Claude models more than recall does.** Sonnet and Opus each find 46
strict true positives and miss 93 (sharing 35 hits and 82 misses, with 11 strict comments found
by each that the other misses); Opus writes 54 false positives to
Sonnet's 81, so its strict F1 is 3.9 points higher. A cluster bootstrap over the 50 pull requests
(10,000 resamples) puts Opus ahead of Sonnet by 3.9 points with an interval of [-2.9, +11.8], which
includes zero, and Opus ahead of Sol by 9.7 points with [+3.2, +15.9], which does not.

**Sol's misses are real.** Eleven golden comments that both Claude models found were checked by
hand: Sol's review of each case described the behaviour the base already had and the change the
head made, and did not name the defect the golden comment names.

**Any-of-three is not a reviewer.** Together the three find 62 of the 139 strict golden comments
(44.6%), and would carry their false positives added together: 81 + 54 + 69.

**Cost.** Sonnet read 511k input tokens (80k cache reads, 432k cache writes) and 65k output over
50 reviews, Opus 515k (83k cache reads, 432k cache writes) and 95k output, Sol 1.01M input (299k
cache reads, 30%) and 26k output. Median seconds per review: 13.3 (Sonnet), 22.0 (Opus), 16.7
(Sol).

## The 40,000-token runs

The same three reviewers ran again with the prompt limit at 40,000 tokens: once on the regular tier
(`40k-*`) and once on the mid tier, whose budget is twice the limit (`mid-40k-*`). Everything else is
as above.

| Reviewer | Tier, prompt limit | Comments | Strict P | Strict R | Strict F1 | All-profile F1 | Input tokens | Median s |
|---|---|---|---|---|---|---|---|---|
| Claude Sonnet 5.5 | regular, 6,000 | 140 | 36.2% | 33.1% | 34.6% | 35.6% | 511k | 13.3 |
| Claude Sonnet 5.5 | regular, 40,000 | 204 | 42.7% | 59.0% | 49.5% | 49.5% | 942k | 17.8 |
| Claude Sonnet 5.5 | mid, 40,000 | 136 | 47.5% | 41.7% | 44.4% | 43.6% | 2.64M | 27.5 |
| Claude Opus | regular, 6,000 | 114 | 46.0% | 33.1% | 38.5% | 40.1% | 515k | 22.0 |
| Claude Opus | regular, 40,000 | 169 | 53.4% | 56.1% | 54.7% | 55.3% | 945k | 29.3 |
| Claude Opus | mid, 40,000 | 139 | 56.8% | 54.0% | 55.4% | 53.5% | 2.63M | 39.4 |
| GPT-6.2 Sol (Codex CLI) | regular, 6,000 | 116 | 33.7% | 25.2% | 28.8% | 29.6% | 1.01M | 16.7 |
| GPT-6.2 Sol (Codex CLI) | regular, 40,000 | 190 | 32.0% | 39.6% | 35.4% | 36.6% | 1.27M | 27.1 |
| GPT-6.2 Sol (Codex CLI) | mid, 40,000 | 181 | 31.2% | 38.8% | 34.6% | 36.0% | 3.01M | 50.1 |

- `comparison-40k.md` is the full comparison in three parts: the regular tier at 40,000, the mid tier
  at 40,000, and what the limit changed against 6,000 beside what the tier changed against the
  regular tier at the same limit. A configuration is read against the regular-tier one before it with
  the same prompt limit, and else against the first; where the baseline is neither, the tier and the
  limit both differ and the comparison does not tell one change from the other, which the line under
  it says.
- `40k-sonnet-5.5/`, `40k-opus/` and `40k-sol-6.2/`, and `mid-40k-sonnet-5.5/`, `mid-40k-opus/` and
  `mid-40k-sol-6.2/`, hold each run's `own-results.json`, `own-results.md` and `export.json`.
  `own_judge.py` writes a judge's pair in the judge's folder, and the same pair at the run's root
  where the run froze at most one subscription judge. These nine froze none, and the pairs kept here
  are the root copies as each run was judged.
- `analysis/limits.py` makes the third part, and `compare.py` the first two with the same arguments
  as above naming the 40,000-token runs:

  ```sh
  python3 analysis/compare.py 'Sonnet 5.5=review-40k-sonnet' 'Opus=review-40k-opus' 'Sol 6.2=review-40k-sol'
  python3 analysis/compare.py 'Sonnet 5.5=mid-40k-sonnet' 'Opus=mid-40k-opus' 'Sol 6.2=mid-40k-sol'
  python3 analysis/limits.py '6,000 regular=martian-50,martian-50-opus,martian-50-sol' \
                            '40,000 regular=review-40k-sonnet,review-40k-opus,review-40k-sol' \
                            '40,000 mid=mid-40k-sonnet,mid-40k-opus,mid-40k-sol'
  ```

## What the 40,000-token runs say

**Lifting the limit lifts every reviewer, and the gain is where the files were missing.** On the
regular tier, 40,000 tokens against 6,000 raises strict F1 by 15.0 points for Sonnet [+7.8, +21.8],
16.2 for Opus [+7.1, +25.7] and 6.6 for Sol [-3.2, +16.7], and recall by 25.9, 23.0 and 14.4 points.
Of the golden comments each gains, 38 of Sonnet's 41, 34 of Opus's 35 and 28 of Sol's 29 are in the
37 cases that left files out at 6,000. On the 13 cases that both limits show whole, where each
reviewer's two reviews record the same estimate of their prompt over the same files, the totals
barely move: Sonnet 13 to 14 true positives, Opus 13 to 14, Sol 8 to 9. A receipt holds that estimate
and the case's coverage, and no hash of the prompt's text, so this control holds the size and the
coverage still, and not the wording. At 40,000 one case still leaves files out: 25 of the 681 files
are never shown on the regular tier against 239 at 6,000, and 4 on the mid tier.

**At 40,000 the reviewers separate.** At 6,000 only Opus against Sol excluded zero. At 40,000 Sonnet
is 14.2 points of strict F1 ahead of Sol [+7.1, +21.2] and Opus 19.4 [+13.6, +25.6]; Sonnet against
Opus is -5.2 [-11.5, +1.2], which still includes zero. Together the three find 97 of the 139 strict
golden comments (69.8%, against 62 at 6,000).

**The mid tier adds no F1 at the same limit, and reads near three times the tokens.** Against the
regular tier at 40,000, mid is +0.6 points for Opus [-4.1, +5.0] and -0.8 for Sol [-6.4, +4.9], both
within zero. For Sonnet it is -5.1 [-12.8, +2.8] on F1, and its recall is 17.3 points lower
[-27.0, -6.6]: it finds 9 golden comments the regular tier missed and loses 33 of its 82 (p = 0.007
by an exact paired sign-flip permutation test on each pull request's net gain: 5 pull requests with a net gain and 18 with a
net loss). Mid publishes fewer comments (136, 139 and 181 against 204, 169 and 190). Its review pass
brings fewer findings to verification (155, 144 and 188) than the regular tier publishes, and the
verification pass then drops 19 of Sonnet's, 5 of Opus's and 7 of Sol's. Of the 33 golden comments
Sonnet's mid run lost, 18 are in a review whose verification pass dropped a finding, 1 is in a review
held at the cap of six findings, and 14 in another.

**Cost.** At 40,000 the regular tier reads 942k input tokens for Sonnet (82k cache reads, 860k cache
writes), 945k for Opus (86k cache reads, 860k cache writes) and 1.27M for Sol (478k cache reads),
against 511k, 515k and 1.01M at 6,000. Mid reads 2.64M for Sonnet (247k cache reads, 2.39M cache
writes), 2.63M for Opus (166k cache reads, 2.46M cache writes) and 3.01M for Sol (1.08M cache reads):
48, 47 and 48 of its 50 reviews make two calls, a review and a verification, and the rest one. Median
seconds per review at 40,000: 17.8 (Sonnet), 29.3 (Opus) and 27.1 (Sol) on the regular tier; 27.5,
39.4 and 50.1 on mid.

**Refusals.** Three of Sonnet's mid review passes were refused with `Claude returned an invalid
review: ParserError`. A refused review ends the run, which was resumed past the cases it had
published, so that run records 53 attempts and 50 reviews. In two more cases Sonnet's verification
pass failed and the four findings of those reviews were published unverified; a review then reports
`degraded`, as one that left files out does.

**One judge.** All nine runs are judged by Sonnet 5.5, which is also one of the reviewed models. A
second judge would show whether that changes the order.
