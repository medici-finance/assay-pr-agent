# Assay on ReviewBench

Updated 2026-11-30 15:51 CST. Both tiers have grounded scores on **219 of 219 PRs**.

Assay regular and max use Codex GPT-6.2 Sol through the ChatGPT subscription. Both tiers see the same frozen pull requests and run with fresh caches. The separate, tool-free matching judge also uses Codex GPT-6.2 Sol.

| Tier | Reviews completed | PRs scored | Paired findings | Model calls on paired PRs | Median review time on paired PRs |
|---|---:|---:|---:|---:|---:|
| regular | 219/219 | 219/219 | 366 | 217 | 19.5 s |
| max | 219/219 | 219/219 | 961 | 637 | 70.0 s |

## Grounded scores

These figures pool findings across the same 219 paired PRs. Grounded recall counts the reference defects Assay identified. Grounded precision uses findings the judge matched to a human-reviewed reference. Unmatched findings are reported separately in each PR’s results.

| Severity | Tier | Grounded precision | Grounded recall | Grounded F1 | Golden findings detected |
|---|---|---:|---:|---:|---:|
| high | regular | 100.0% | 8.6% | 15.8% | 15/175 |
| high | max | 94.7% | 22.3% | 36.1% | 39/175 |
| all | regular | 80.3% | 6.1% | 11.3% | 156/2565 |
| all | max | 82.9% | 15.3% | 25.8% | 392/2565 |
| medium | regular | 89.5% | 8.5% | 15.5% | 74/872 |
| medium | max | 93.4% | 25.3% | 39.9% | 221/872 |
| low | regular | 69.0% | 4.4% | 8.3% | 67/1518 |
| low | max | 67.8% | 8.7% | 15.4% | 132/1518 |

## Reproducibility

ReviewBench revision `86b8fd6` covers 219 public PRs from 187 repositories. The Assay reviewer was frozen at `14d0db6`. Reviews ran locally against the published base and head using the PR title and description. Per-tier receipts record coverage, delivered tier, and provider-reported token usage. The two later commits on the benchmark PR changed the development harness, tests and documentation.

This private evaluation uses one pass per tier and a subscription-based Codex judge with ReviewBench’s published matcher prompt, same-file matching, and match-resolution code. The official leaderboard uses three rounds and its own judge. [ReviewBench methodology](https://github.com/review-bench/ReviewBench/blob/86b8fd643e7bbcf41d1cdddd54cc450a420075d1/docs/METHODOLOGY.md) · [Leaderboard](https://review-bench.ai/)
