# Assay on ReviewBench

Updated 2026-12-03 22:37 CST. Both tiers have grounded scores on **219 of 219 PRs**.

Assay regular and max use Codex GPT-6.2 Sol through the ChatGPT subscription. Both tiers see the same frozen pull requests and run with fresh caches. The separate, tool-free matching judge also uses Codex GPT-6.2 Sol.

| Tier | Reviews completed | PRs scored | Paired findings | Model calls on paired PRs | Median review time on paired PRs |
|---|---:|---:|---:|---:|---:|
| regular | 219/219 | 219/219 | 366 | 217 | 19.5 s |
| max | 219/219 | 219/219 | 961 | 637 | 70.0 s |

## Grounded scores

These figures pool findings across the same 219 paired PRs. Grounded recall counts the reference defects Assay identified. Grounded precision uses findings the judge matched to a human-reviewed reference, so an unmatched finding leaves its denominator. Strict precision counts every unmatched finding as a false positive: TP over all findings. It is defined over all findings, so the severity rows have none. Unmatched findings are reported per PR in each PR’s results.

| Severity | Tier | Grounded precision | Strict precision | Grounded recall | Grounded F1 | Golden findings detected |
|---|---|---:|---:|---:|---:|---:|
| high | regular | 100.0% | — | 8.6% | 15.8% | 15/175 |
| high | max | 94.7% | — | 22.3% | 36.1% | 39/175 |
| all | regular | 80.3% | 38.0% | 6.1% | 11.3% | 156/2565 |
| all | max | 82.9% | 36.9% | 15.3% | 25.8% | 392/2565 |
| medium | regular | 89.5% | — | 8.5% | 15.5% | 74/872 |
| medium | max | 93.4% | — | 25.3% | 39.9% | 221/872 |
| low | regular | 69.0% | — | 4.4% | 8.3% | 67/1518 |
| low | max | 67.8% | — | 8.7% | 15.4% | 132/1518 |

## What the pipeline did to the findings

Read from the per-PR receipts and summed per tier; the per-PR cells are in `assignments.csv`. A receipt without a field is counted as such, never as zero. Degraded files are reviewable files that the token limit or a failed pass left out of a review that ran; omitted files are outside the review’s coverage. Verification runs on the max tier only: `before` is the finding count ahead of the verification pass and `after` what it kept. Unverified findings stayed without a confirmation; where no verification pass ran, that is the review model’s own label, and the findings without a status are counted apart. Cap omissions are the findings the tier’s finding limit removed after verification; a receipt records them only when its limit removed something. On max, 1247 kept by verification less 286 omitted by the cap is the 961 findings scored, and every PR carries that count, so the 128 receipts without the field omitted none.

| Tier | Findings | TP | Unmatched | Grounded precision | Strict precision | Dropped | Omitted files | Degraded files | Verification before → after | Unverified findings | Cap omissions |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| regular | 366 | 139 | 193 | 80.3% | 38.0% | 2 (2 PRs without the field) | 3 | 4222 | — (219 PRs with no verification pass) | 36 (self-labelled; 330 unlabelled) | — |
| max | 961 | 355 | 533 | 82.9% | 36.9% | 11 | 3 | 2025 | 1295 → 1247 on 211 PRs (8 PRs with no verification pass) | 618 | 286 (128 PRs without the field) |

| Dropped by reason | regular | max |
|---|---:|---:|
| cited line outside the reviewed patch | 2 (2 PRs without the field) | 4 |
| quoted code does not match the cited lines | 0 (2 PRs without the field) | 7 |

A dropped row names its reason only; the receipts do not say whether a dropped finding would have matched a reference.

## Reproducibility

ReviewBench revision `86b8fd6` covers 219 public PRs from 187 repositories. The Assay reviewer was frozen at `14d0db6`. Reviews ran locally against the published base and head using the PR title and description. Per-tier receipts record coverage, delivered tier, and provider-reported token usage. The two later commits on the benchmark PR changed the development harness, tests and documentation.

This private evaluation uses one pass per tier and a subscription-based Codex judge with ReviewBench’s published matcher prompt, same-file matching, and match-resolution code. The official leaderboard uses three rounds and its own judge. [ReviewBench methodology](https://github.com/review-bench/ReviewBench/blob/86b8fd643e7bbcf41d1cdddd54cc450a420075d1/docs/METHODOLOGY.md) · [Leaderboard](https://review-bench.ai/)
